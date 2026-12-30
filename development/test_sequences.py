"""Development-only stateful regression tests using the actual local transaction APIs."""

from __future__ import annotations

import sys
import tempfile
import unittest
from unittest.mock import patch

from hypothesis import settings, strategies as st
from hypothesis.configuration import set_hypothesis_home_dir
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from state_commit import apply_or_recover, commit_intent, prepare, resolve_check
from state_render import render
from test_state_render import write_intent
from test_validate_runtime import Fixture
from turn_context import build_context
from v4_core import ValidationError


PARTICIPANTS = ("pc-01", "pc-03")
HEROES = ("pc-01", "pc-02", "pc-03")
OUTCOMES = ("success", "failure", "abandon")


class CampaignSequence(RuleBasedStateMachine):
    """Compare commits, retries and interrupted writes with an independent small model."""

    def __init__(self):
        super().__init__()
        self.fixture = Fixture("playable", party=3, included=(1, 3))
        self.root = self.fixture.root
        self.revision = 5
        self.hp = dict.fromkeys(HEROES, 12)
        self.receipts = {}
        self.award = None
        self.paused = False
        self.stage = "playable"

    @property
    def tx(self):
        return f"{self.revision + 1:08d}"

    def canonical_bytes(self):
        names = ["SAVE.md", "CAMPAIGN.md", "adventures/0001.md", *(f"characters/{actor}.md" for actor in HEROES)]
        return {name: (self.root / name).read_bytes() for name in names}

    def apply(self, *, interrupted=False, **intent):
        tx = self.tx
        folder = self.root / "transactions" / tx
        write_intent(self.fixture, tx, **intent)
        if interrupted:
            render(self.root, tx)
            prepare(self.root, folder)
            # Reproduce a crash after SAVE has been replaced but before the character sheets.
            (self.root / "SAVE.md").write_bytes((folder / "new" / "SAVE.md").read_bytes())
            with unittest.TestCase().assertRaisesRegex(ValidationError, "Unfinished transaction"):
                build_context(self.root, "bootstrap")
            result = apply_or_recover(self.root, folder, recovery=True)
            assert result["scope"] == "full"
        else:
            result = commit_intent(self.root, tx)
            assert not result["replayed"]
        self.revision += 1
        assert result["status"] == "PASS"
        assert result["save_revision"] == self.revision
        self.receipts[tx] = self.revision

    @initialize(actor=st.sampled_from(PARTICIPANTS), face=st.integers(1, 20),
                outcome=st.sampled_from(OUTCOMES))
    def opening_check(self, actor, face, outcome):
        self.outcome = outcome
        self.check_snapshot()
        params = (self.root, self.tx, "roll-1", "1d20+2", "normal", 13)
        with patch("dice.secrets.randbelow", return_value=face - 1):
            rolled = resolve_check(*params, actor=actor)
        assert rolled["rolls"] == [face] and rolled["total"] == face + 2
        with patch("state_commit.dice_roll", side_effect=AssertionError("unexpected extra roll")):
            assert resolve_check(*params, actor=actor) == rolled
            self.apply(interrupted=True, mutations=[{"op": "hp-delta", "actor": actor, "value": -1}])
            assert resolve_check(*params, actor=actor) == rolled
        self.hp[actor] -= 1
        self.stage = "playing"

    @precondition(lambda self: not self.paused and not self.award)
    @rule(actor=st.sampled_from(PARTICIPANTS), amount=st.sampled_from([-3, -1, 1, 2]), recover=st.booleans())
    def change_hit_points(self, actor, amount, recover):
        self.apply(interrupted=recover, mutations=[{"op": "hp-delta", "actor": actor, "value": amount}])
        self.hp[actor] = max(0, min(12, self.hp[actor] + amount))

    @precondition(lambda self: not self.award)
    @rule()
    def toggle_pause(self):
        action = "campaign-resume" if self.paused else "campaign-pause"
        self.apply(mutations=[{"op": action}])
        self.paused = not self.paused
        if self.paused:
            before = self.canonical_bytes()
            with unittest.TestCase().assertRaisesRegex(ValidationError, "paused"):
                resolve_check(self.root, self.tx, "roll-1", "1d20", "normal", 12, actor="pc-01")
            assert before == self.canonical_bytes()
            assert not (self.root / "transactions" / self.tx).exists()

    @precondition(lambda self: not self.paused and not self.award)
    @rule(recover=st.booleans())
    def close_adventure(self, recover):
        self.apply(interrupted=recover, mechanic={
            "type": "adventure-close", "adventure_id": "0001", "result": self.outcome,
        })
        self.award = self.outcome
        self.stage = "between-adventures"

    @rule(first=st.booleans())
    def replay(self, first):
        tx = next(iter(self.receipts)) if first else next(reversed(self.receipts))
        before = self.canonical_bytes()
        result = commit_intent(self.root, tx)
        assert result["replayed"] and result["save_revision"] == self.receipts[tx]
        assert result["current_save_revision"] == self.revision
        assert before == self.canonical_bytes()

    @invariant()
    def check_snapshot(self):
        context = build_context(self.root, "bootstrap")
        assert context["save_revision"] == self.revision and context["configuration_revision"] == 2
        assert context["workflow_stage"] == self.stage
        assert context["campaign_status"] == ("paused" if self.paused else "active")
        public = context["data"]["player_visible"]
        docs = self.canonical_bytes()
        save = docs["SAVE.md"].decode()
        assert save.count("- Adventure: 0001 |") == int(bool(self.award))
        if self.award:
            assert "adventure" not in public
            assert f"- Adventure: 0001 | result: {self.award} | reward: granted" in save
            assert "- Active adventure: none\n" in save
        else:
            assert tuple(public["adventure"]["participants"]) == PARTICIPANTS
        for actor, hp in self.hp.items():
            sheet = docs[f"characters/{actor}.md"].decode()
            entitled = self.award is not None and actor in PARTICIPANTS
            gold = 10 if entitled and self.award == "success" else 0
            assert f"- HP (current / max): {hp} / 12\n" in sheet
            assert f"- GP: {20 + gold}\n" in sheet
            assert sheet.count("- Award: adventure=0001;") == int(entitled)
            assert sheet.count("kind=adventure-reward;") == int(entitled)
            if entitled:
                assert f"- Award: adventure=0001; result={self.award}; gp={gold};" in sheet

    def teardown(self):
        try:
            # Every generated path must reach a close, even if the choices ended on a pause.
            if sys.exc_info()[0] is None and self.receipts:
                if self.paused:
                    self.toggle_pause()
                    self.check_snapshot()
                if not self.award:
                    self.close_adventure(recover=False)
                    self.check_snapshot()
                self.replay(first=False)
                self.check_snapshot()
        finally:
            self.fixture.close()


class TestCampaignSequence(CampaignSequence.TestCase):
    settings = settings(
        max_examples=4, stateful_step_count=5, derandomize=True, deadline=None,
        database=None, report_multiple_bugs=False,
    )

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The constants cache is independent from the example database.
        storage = tempfile.TemporaryDirectory(prefix="dnd-hypothesis-")
        cls.addClassCleanup(storage.cleanup)
        set_hypothesis_home_dir(storage.name)
        cls.addClassCleanup(set_hypothesis_home_dir, None)

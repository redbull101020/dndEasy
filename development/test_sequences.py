"""Development-only stateful regression tests using the actual local transaction APIs."""

from __future__ import annotations

import sys
import tempfile
import unittest
from unittest.mock import patch

from hypothesis import settings, strategies as st
from hypothesis.configuration import set_hypothesis_home_dir
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from state_commit import apply_or_recover, commit_intent, resolve_check
from test_state_render import write_intent
from test_v43_recovery import interrupt_before_replace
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

    def apply(self, *, interrupt_sheet=None, **intent):
        tx = self.tx
        folder = self.root / "transactions" / tx
        write_intent(self.fixture, tx, **intent)
        if interrupt_sheet:
            # Interrupt after SAVE but before the final sheet. A second crash
            # can occur during recovery, after all sheets have been replaced.
            with interrupt_before_replace(self.root / f"characters/{interrupt_sheet}.md"):
                commit_intent(self.root, tx)
            with unittest.TestCase().assertRaisesRegex(ValidationError, "Unfinished transaction"):
                build_context(self.root, "bootstrap")
            with interrupt_before_replace(folder / "status"):
                apply_or_recover(self.root, folder)
            written = self.canonical_bytes()
            result = apply_or_recover(self.root, folder, recovery=True)
            assert result["scope"] == "full"
            assert self.canonical_bytes() == written
        else:
            result = commit_intent(self.root, tx)
            assert not result["replayed"]
        self.revision += 1
        assert result["status"] == "PASS"
        assert result["save_revision"] == self.revision
        self.receipts[tx] = self.revision

    @initialize(actor=st.sampled_from(PARTICIPANTS), face=st.integers(1, 20),
                outcome=st.sampled_from(OUTCOMES),
                interrupted=st.sampled_from(("roll-01.json", "rolls.json", "status")))
    def opening_check(self, actor, face, outcome, interrupted):
        self.outcome = outcome
        self.check_snapshot()
        params = (self.root, self.tx, "roll-1", "1d20+2", "normal", 13)
        folder = self.root / "transactions" / self.tx
        before = self.canonical_bytes()
        with patch("dice.secrets.randbelow", return_value=face - 1), interrupt_before_replace(folder / interrupted):
            resolve_check(*params, actor=actor)
        with patch("state_commit.dice_roll", side_effect=AssertionError("unexpected extra roll")):
            pending = {p: p.read_bytes() for p in folder.iterdir() if p.is_file()}
            with unittest.TestCase().assertRaises(ValidationError):
                resolve_check(*params[:-1], 14, actor=actor)
            next_tx = f"{self.revision + 2:08d}"
            with unittest.TestCase().assertRaisesRegex(ValidationError, "unfinished transaction"):
                resolve_check(self.root, next_tx, "roll-1", "1d20", "normal", 10, actor=actor)
            assert not (folder.parent / next_tx).exists()
            assert pending == {p: p.read_bytes() for p in folder.iterdir() if p.is_file()}
            recovered = apply_or_recover(self.root, folder)
            assert recovered == {"status": "rolled", "transaction": self.tx, "roll_id": "roll-1"}
            assert before == self.canonical_bytes()
            rolled = resolve_check(*params, actor=actor)
            assert rolled["rolls"] == [face] and rolled["total"] == face + 2
            self.roll_files = {folder / name: (folder / name).read_bytes()
                               for name in ("roll-01.json", "rolls.json")}
            self.apply(interrupt_sheet=actor, mutations=[{"op": "hp-delta", "actor": actor, "value": -1}])
            assert resolve_check(*params, actor=actor) == rolled
        self.hp[actor] -= 1
        self.stage = "playing"

    @precondition(lambda self: not self.paused and not self.award)
    @rule(actor=st.sampled_from(PARTICIPANTS), amount=st.sampled_from([-3, -1, 1, 2]), recover=st.booleans())
    def change_hit_points(self, actor, amount, recover):
        self.apply(interrupt_sheet=actor if recover else None,
                   mutations=[{"op": "hp-delta", "actor": actor, "value": amount}])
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
        self.apply(interrupt_sheet=PARTICIPANTS[-1] if recover else None, mechanic={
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
        assert apply_or_recover(self.root, self.root / "transactions" / tx) == result
        assert before == self.canonical_bytes()

    @invariant()
    def check_snapshot(self):
        if self.receipts:
            assert all(path.read_bytes() == data for path, data in self.roll_files.items())
            assert not list(self.root.rglob("*.tmp-v4"))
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

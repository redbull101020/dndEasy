"""P2 regression checks at the command boundary and both commit entry points."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from protocol import InputError, SCHEMA, validate_intent
import state_commit as commit
from state_render import render
from test_state_render import write_intent
from test_validate_runtime import Fixture, line, transaction
from turn_context import build_context
from v4_core import ValidationError, validate

TX = "00000001"
DAMAGE = {"op": "hp-delta", "actor": "pc-01", "value": -1}
PAUSE = {"op": "campaign-pause"}
RESUME = {"op": "campaign-resume"}


class ProtocolTests(unittest.TestCase):
    def fixture(self, stage="playing"):
        fixture = Fixture(stage)
        self.addCleanup(fixture.close)
        return fixture

    def test_schema_is_current_and_rejects_incompatible_revisions(self):
        expected = Path(__file__).resolve().parents[1] / "schemas" / "runtime-v1.schema.json"
        self.assertEqual(json.loads(expected.read_bytes()), SCHEMA)
        f = self.fixture()
        write_intent(f, TX, mutations=[DAMAGE])
        valid = json.loads((f.root / "transactions" / TX / "intent.json").read_bytes())
        validate_intent(valid)
        for changes in ({"schema_version": 2}, {"schema_version": True},
                        {"mutations": [{**DAMAGE, "value": False}]},
                        {"mutations": [{"op": []}]}, {"transition": {"kind": []}},
                        {"mechanic": {"type": "item-identification", "mode": []}},
                        {"mechanic": {"type": "inventory-change", "operations": [{"actor": []}]}}):
            with self.subTest(changes=changes), self.assertRaises(InputError):
                validate_intent({**valid, **changes})

    def test_paused_play_and_recovery(self):
        for stage in ("playing", "playable"):
            with self.subTest(stage=stage):
                f = self.fixture(stage)
                write_intent(f, TX, mutations=[PAUSE])
                commit.commit_intent(f.root, TX)
                self.assertEqual(build_context(f.root, "bootstrap")["campaign_status"], "paused")
                self.assertEqual(validate(f.root)["workflow_stage"], stage)
                with patch("state_commit.dice_roll", side_effect=AssertionError("rolled while paused")):
                    with self.assertRaisesRegex(ValidationError, "paused"):
                        commit.resolve_check(f.root, "00000002", "roll-1", "1d20", "normal", 12)
                directory = f.root / "transactions" / "00000002"
                self.assertFalse(directory.exists())
                before = (f.root / "SAVE.md").read_bytes()
                for ops in ([DAMAGE], [RESUME, DAMAGE], [PAUSE], []):
                    write_intent(f, "00000002", mutations=ops)
                    with self.assertRaises(ValidationError):
                        commit.commit_intent(f.root, "00000002")
                    self.assertFalse((directory / "proposal.json").exists())
                    self.assertEqual(before, (f.root / "SAVE.md").read_bytes())
                write_intent(f, "00000002", mutations=[RESUME])
                render(f.root, "00000002")
                commit.prepare(f.root, directory)
                self.assertEqual(commit.apply_or_recover(f.root, directory)["campaign_status"], "active")
                self.assertTrue(commit.commit_intent(f.root, "00000002")["replayed"])
                write_intent(f, "00000003", mutations=[DAMAGE])
                self.assertEqual(commit.commit_intent(f.root, "00000003")["save_revision"], 8)

    def test_legacy_resume_cannot_smuggle_an_extra_action(self):
        f = self.fixture()
        write_intent(f, TX, mutations=[PAUSE])
        commit.commit_intent(f.root, TX)
        before = (f.root / "SAVE.md").read_text(encoding="utf-8")
        new = line(line(line(before, "Campaign status", "active"), "Save revision", "7"),
                   "Last transition", "kind=campaign-resume")
        new = line(new, "Location", "Порт")
        folder = transaction(f, "00000002", {"SAVE.md": new}, "resume")
        with self.assertRaisesRegex(ValidationError, "cannot modify gameplay"):
            commit.prepare(f.root, folder)
        self.assertFalse((folder / "manifest.json").exists())
        self.assertEqual((f.root / "SAVE.md").read_text(encoding="utf-8"), before)

    def test_missing_controller_policy_is_rejected(self):
        f = self.fixture()
        path = f.root / "CAMPAIGN.md"
        text = path.read_text(encoding="utf-8")
        f.update("CAMPAIGN.md", "\n".join(x for x in text.split("\n")
                                          if not x.startswith("- Absent controller policy:")))
        with self.assertRaisesRegex(ValidationError, "Absent controller policy"):
            validate(f.root)

    def test_invalid_mechanic_returns_actionable_json_without_writes(self):
        f = self.fixture()
        write_intent(f, TX, mechanic={"type": "paid-reroll", "resolution": "r-1"})
        stderr, stdout = io.StringIO(), io.StringIO()
        args = ["state_commit", "commit-intent", TX, "--root", str(f.root)]
        with patch.object(sys, "argv", args), redirect_stderr(stderr), redirect_stdout(stdout):
            self.assertEqual(commit.main(), 1)
        error = json.loads(stderr.getvalue())
        self.assertEqual((error["code"], error["field"], error["transaction"], error["action"]),
                         ("INVALID_INPUT", "intent.mechanic.actor", TX, "correct-input"))
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual([p.name for p in (f.root / "transactions" / TX).iterdir()], ["intent.json"])

    def test_usage_has_a_separate_exit_code(self):
        stderr = io.StringIO()
        with patch.object(sys, "argv", ["state_commit", "unknown"]), redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as failure:
                commit.main()
        self.assertEqual(failure.exception.code, 2)
        self.assertEqual(json.loads(stderr.getvalue())["code"], "USAGE")

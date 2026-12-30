"""Cancellation, sealed roll and replay regressions for the V4.2.1 writer."""

import json
import os
import unittest
from unittest.mock import patch

import state_commit as commit
from state_render import render
from test_state_render import write_intent
from test_validate_runtime import Fixture
from turn_context import build_context
from v4_core import ValidationError


TX = "00000001"
REASON = "Игрок отменил заявку"
DAMAGE = {"op": "hp-delta", "actor": "pc-01", "value": -1}


class TransactionRecoveryTests(unittest.TestCase):
    def draft(self):
        fixture = Fixture("playing")
        self.addCleanup(fixture.close)
        self.fixture = fixture
        self.root = fixture.root
        self.folder = self.root / "transactions" / TX
        self.save = self.root / "SAVE.md"
        self.sheet = self.root / "characters" / "pc-01.md"
        self.roll = commit.resolve_check(self.root, TX, "roll-1", "1d20+2", "normal", 12, actor="pc-01")
        write_intent(fixture, TX, mutations=[DAMAGE])
        render(self.root, TX)

    def interrupt(self, target, operation, *args):
        replace = os.replace

        def fail_before_replace(temp, dest):
            if dest == target:
                raise InterruptedError(target.name)
            replace(temp, dest)

        with patch("state_commit.os.replace", side_effect=fail_before_replace), self.assertRaises(InterruptedError):
            operation(self.root, self.folder, *args)

    def test_abort_can_resume_after_each_sync(self):
        for name in ("abort.json", "status"):
            with self.subTest(name=name):
                self.draft()
                before = self.save.read_bytes(), self.sheet.read_bytes()
                self.interrupt(self.folder / name, commit.abort, REASON)
                with self.assertRaises(ValidationError):
                    build_context(self.root, "bootstrap")
                with patch("state_commit.dice_roll", side_effect=AssertionError("unexpected roll")):
                    result = commit.abort(self.root, self.folder, REASON)
                self.assertEqual(result, {"status": "aborted", "reason": REASON, "rolls": [self.roll]})
                self.assertEqual(before, (self.save.read_bytes(), self.sheet.read_bytes()))
                self.assertFalse(list(self.folder.glob("*.tmp-v4")))
                self.assertEqual(build_context(self.root, "bootstrap")["save_revision"], 5)

    def test_pending_abort_preserves_the_original_reason_and_blocks_other_operations(self):
        for name in ("abort.json", "status"):
            with self.subTest(name=name):
                self.draft()
                self.interrupt(self.folder / name, commit.abort, REASON)
                before = {p: p.read_bytes() for p in self.folder.iterdir() if p.is_file()}
                with self.assertRaises(ValidationError):
                    commit.abort(self.root, self.folder, "Другая причина")
                with self.assertRaises(ValidationError):
                    render(self.root, TX)
                with self.assertRaises(ValidationError):
                    commit.commit_intent(self.root, TX)
                with self.assertRaises(ValidationError):
                    commit.prepare(self.root, self.folder)
                with self.assertRaises(ValidationError):
                    commit.apply_or_recover(self.root, self.folder)
                with patch("state_commit.dice_roll", side_effect=AssertionError("unexpected roll")):
                    with self.assertRaises(ValidationError):
                        commit.resolve_check(self.root, TX, "roll-2", "1d20", "normal", 10)
                self.assertEqual(before, {p: p.read_bytes() for p in self.folder.iterdir() if p.is_file()})
                commit.abort(self.root, self.folder, REASON)

    def test_unrelated_status_temp_never_starts_an_abort(self):
        self.draft()
        temp = self.folder / "status.tmp-v4"
        temp.write_bytes(b"preparing\n")
        with self.assertRaises(ValidationError):
            commit.abort(self.root, self.folder, REASON)
        self.assertFalse((self.folder / "abort.json").exists())
        self.assertEqual(temp.read_bytes(), b"preparing\n")
        self.assertEqual(commit.apply_or_recover(self.root, self.folder)["save_revision"], 6)

    def test_apply_and_recovery_check_individual_receipts_before_writing(self):
        for recovery in (False, True):
            with self.subTest(recovery=recovery):
                self.draft()
                commit.prepare(self.root, self.folder)
                before = self.save.read_bytes(), self.sheet.read_bytes()
                receipt = self.folder / "roll-01.json"
                original = receipt.read_bytes()
                broken = json.loads(original)
                broken["event"]["roll"]["dc"] += 1
                receipt.write_text(json.dumps(broken), encoding="utf-8")
                with self.assertRaises(ValidationError):
                    commit.apply_or_recover(self.root, self.folder, recovery=recovery)
                self.assertEqual(before, (self.save.read_bytes(), self.sheet.read_bytes()))
                receipt.write_bytes(original)
                self.assertEqual(commit.apply_or_recover(self.root, self.folder, recovery=recovery)["save_revision"], 6)

    def test_partial_commit_checks_receipts_against_the_prepared_baseline(self):
        self.draft()
        commit.prepare(self.root, self.folder)
        before = self.sheet.read_bytes()
        self.interrupt(self.sheet, commit.apply_or_recover)
        self.assertEqual(self.save.read_bytes(), (self.folder / "new/SAVE.md").read_bytes())
        receipt = self.folder / "roll-01.json"
        original = receipt.read_bytes()
        receipt.unlink()
        with self.assertRaises(ValidationError):
            commit.apply_or_recover(self.root, self.folder)
        self.assertEqual(self.sheet.read_bytes(), before)
        receipt.write_bytes(original)
        result = commit.apply_or_recover(self.root, self.folder)
        self.assertEqual(result["save_revision"], 6)
        self.assertEqual(self.sheet.read_bytes(), (self.folder / "new/characters/pc-01.md").read_bytes())
        self.assertFalse(list(self.root.rglob("*.tmp-v4")))

    def test_apply_and_recover_replay_the_same_receipt_even_during_pause(self):
        self.draft()
        first = commit.commit_intent(self.root, TX)
        write_intent(self.fixture, "00000002", mutations=[{"op": "campaign-pause"}])
        paused = commit.commit_intent(self.root, "00000002")
        expected = {**first, "replayed": True, "current_save_revision": paused["save_revision"]}
        self.assertEqual(commit.commit_intent(self.root, TX), expected)
        with patch("state_commit.write_durable", side_effect=AssertionError("replayed a write")):
            for recovery in (False, True):
                with self.subTest(recovery=recovery):
                    replay = commit.apply_or_recover(self.root, self.folder, recovery=recovery)
                    self.assertEqual(replay["save_revision"], 6)
                    self.assertEqual(replay, expected)
        self.assertEqual(build_context(self.root, "bootstrap")["campaign_status"], "paused")


if __name__ == "__main__":
    unittest.main()

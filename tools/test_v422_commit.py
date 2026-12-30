"""Regression tests for interrupted dice publication and conflicting writers."""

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


class InterruptedRollTests(unittest.TestCase):
    def draft(self):
        self.fixture = Fixture("playing")
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        self.folder = self.root / "transactions" / TX
        self.save = self.root / "SAVE.md"

    def roll(self, index=1, **options):
        params = {"expression": "1d20+2", "mode": "normal", "dc": 12, "actor": "pc-01",
                  "resolution": f"r-{index}"}
        return commit.resolve_check(self.root, TX, f"roll-{index}", **{**params, **options})

    def interrupt(self, name, index=1):
        replace = os.replace

        def stop(temp, dest):
            if dest == self.folder / name:
                raise InterruptedError(name)
            replace(temp, dest)

        with patch("state_commit.os.replace", side_effect=stop), self.assertRaises(InterruptedError):
            self.roll(index)
        return self.folder / (name + ".tmp-v4")

    def files(self):
        return {p.name: p.read_bytes() for p in self.folder.iterdir() if p.is_file()}

    def test_explicit_recovery_of_first_and_second_receipt_never_rolls(self):
        for index in (1, 2):
            with self.subTest(index=index):
                self.draft()
                original = self.save.read_bytes()
                if index == 2:
                    first = self.roll()
                temp = self.interrupt(f"roll-{index:02d}.json", index)
                expected = json.loads(temp.read_bytes())["event"]["roll"]
                with patch("state_commit.dice_roll", side_effect=AssertionError("unexpected roll")):
                    with self.assertRaises(ValidationError):
                        self.roll(index)
                    with self.assertRaises(ValidationError):
                        commit.apply_or_recover(self.root, self.folder, recovery=False)
                    result = commit.apply_or_recover(self.root, self.folder)
                    self.assertEqual(result, {"status": "rolled", "transaction": TX, "roll_id": expected["id"]})
                    self.assertFalse(temp.exists())
                    self.assertEqual(original, self.save.read_bytes())
                    self.assertEqual(self.roll(index), expected)
                    if index == 2:
                        self.assertEqual(self.roll(1), first)
                    with self.assertRaises(ValidationError):
                        build_context(self.root, "bootstrap")
                    write_intent(self.fixture, TX)
                    self.assertEqual(commit.commit_intent(self.root, TX)["save_revision"], 6)

    def test_conflicting_retry_cannot_finish_a_different_interrupted_check(self):
        for name in ("rolls.json", "status"):
            with self.subTest(name=name):
                self.draft()
                self.interrupt(name)
                original = self.files()
                expected = json.loads(original["roll-01.json"])["event"]["roll"]
                with patch("state_commit.dice_roll", side_effect=AssertionError("unexpected roll")):
                    for changes in ({"index": 2}, {"dc": 11}, {"actor": "none"}, {"resolution": "r-2"},
                                    {"visibility": "dm"}, {"mode": "advantage"}, {"expression": "1d20+3"}):
                        with self.assertRaises(ValidationError):
                            self.roll(**changes)
                        self.assertEqual(original, self.files())
                    self.assertEqual(self.roll(), expected)
                self.assertFalse(list(self.folder.glob("*.tmp-v4")))

    def test_partial_or_changed_temporary_receipt_is_preserved(self):
        self.draft()
        temp = self.interrupt("roll-01.json")
        data = temp.read_bytes()
        for broken in (data[:25], data + b" ", data.replace(b'"dc":12', b'"dc":13')):
            with self.subTest(length=len(broken)):
                temp.write_bytes(broken)
                with self.assertRaises(ValidationError):
                    commit.apply_or_recover(self.root, self.folder)
                self.assertEqual(self.files(), {temp.name: broken})
        temp.write_bytes(data)
        self.assertEqual(commit.apply_or_recover(self.root, self.folder)["status"], "rolled")

    def test_explicit_recovery_of_aggregate_and_status_keeps_the_identity(self):
        for name in ("rolls.json", "status"):
            with self.subTest(name=name):
                self.draft()
                self.interrupt(name)
                receipt = json.loads((self.folder / "roll-01.json").read_bytes())["event"]["roll"]
                with patch("state_commit.dice_roll", side_effect=AssertionError("unexpected roll")):
                    result = commit.apply_or_recover(self.root, self.folder)
                    self.assertEqual(result["status"], "rolled")
                    self.assertEqual(self.roll(), receipt)
                self.assertFalse(list(self.folder.glob("*.tmp-v4")))

    def test_recovery_does_not_publish_a_stale_or_ambiguous_receipt(self):
        self.draft()
        self.interrupt("roll-01.json")
        pending = self.files()
        old = self.save.read_bytes()
        self.save.write_bytes(old + b"\n")
        with self.assertRaisesRegex(ValidationError, "baseline"):
            commit.apply_or_recover(self.root, self.folder)
        self.assertEqual(self.files(), pending)
        self.save.write_bytes(old)
        extra = self.folder / "rolls.json.tmp-v4"
        extra.write_bytes(b"unrelated")
        with self.assertRaises(ValidationError):
            commit.apply_or_recover(self.root, self.folder)
        self.assertEqual(self.files(), {**pending, extra.name: b"unrelated"})

    def test_concurrent_draft_blocks_apply_before_any_pause_is_committed(self):
        self.draft()
        write_intent(self.fixture, TX, mutations=[{"op": "campaign-pause"}])
        render(self.root, TX)
        commit.prepare(self.root, self.folder)
        old = self.save.read_bytes()
        other = self.folder.parent / "00000002"
        other.mkdir()
        with self.assertRaises(ValidationError):
            commit.apply_or_recover(self.root, self.folder)
        self.assertEqual(old, self.save.read_bytes())
        self.assertEqual((self.folder / "status").read_bytes(), b"prepared\n")
        other.rmdir()
        self.assertEqual(commit.apply_or_recover(self.root, self.folder)["campaign_status"], "paused")


if __name__ == "__main__":
    unittest.main()

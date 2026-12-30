"""V4.1 regression cases for acknowledgement, ledger, preflight and actual write interruptions."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from state_commit import apply_or_recover, commit_intent, prepare, resolve_check
from state_render import render
from test_state_render import write_intent
from test_validate_runtime import Fixture, line, transaction
from v4_core import ValidationError, validate


TX = "00000001"
DAMAGE = {"op": "hp-delta", "actor": "pc-01", "value": -1}
SCENE = {"op": "scene-set", "scene": "start", "field": "Location", "value": "Порт"}


class CommitProtocolTests(unittest.TestCase):
    def fixture(self, stage="playing"):
        fixture = Fixture(stage)
        self.addCleanup(fixture.close)
        return fixture

    def test_retry_after_another_move_returns_original_receipt_only(self):
        fixture = self.fixture()
        write_intent(fixture, TX, mutations=[DAMAGE])
        first = commit_intent(fixture.root, TX)
        self.assertFalse(first["replayed"])
        self.assertEqual(first["transaction"], TX)
        write_intent(fixture, "00000002", mutations=[SCENE])
        commit_intent(fixture.root, "00000002")
        before = (fixture.root / "SAVE.md").read_bytes()
        replay = commit_intent(fixture.root, TX)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["save_revision"], 6)
        self.assertEqual(replay["current_save_revision"], 7)
        self.assertEqual(before, (fixture.root / "SAVE.md").read_bytes())

    def test_changed_request_is_a_conflict_in_prepared_and_committed(self):
        for prepared in (False, True):
            with self.subTest(prepared=prepared):
                fixture = self.fixture()
                folder = fixture.root / "transactions" / TX
                write_intent(fixture, TX, mutations=[DAMAGE])
                original = (folder / "intent.json").read_bytes()
                if prepared:
                    render(fixture.root, TX)
                    prepare(fixture.root, folder)
                else:
                    commit_intent(fixture.root, TX)
                before = (fixture.root / "SAVE.md").read_bytes()
                write_intent(fixture, TX, mutations=[SCENE])
                with self.assertRaisesRegex(ValidationError, "ID conflict"):
                    commit_intent(fixture.root, TX)
                for recovery in (True, False):
                    with self.assertRaises(ValidationError):
                        apply_or_recover(fixture.root, folder, recovery=recovery)
                self.assertEqual(before, (fixture.root / "SAVE.md").read_bytes())
                (folder / "intent.json").write_bytes(original)
                result = apply_or_recover(fixture.root, folder)
                self.assertEqual(result["save_revision"], 6)
                self.assertEqual(result.get("replayed", False), not prepared)

    def test_second_adventure_cannot_disappear_without_a_grant(self):
        fixture = self.fixture("next-playable")
        original = (fixture.root / "SAVE.md").read_text(encoding="utf-8")
        playing = line(original, "Workflow stage", "playing")
        fixture.update("SAVE.md", playing)
        after = line(line(playing, "Workflow stage", "between-adventures"), "Save revision", "9")
        after = line(line(after, "Active adventure", "none"), "Active adventure sha256", "none")
        folder = transaction(fixture, TX, {"SAVE.md": after}, "test missing second grant")
        with self.assertRaisesRegex(ValidationError, "requires adventure-close"):
            prepare(fixture.root, folder)
        self.assertFalse((folder / "status").exists())
        self.assertEqual((fixture.root / "SAVE.md").read_text(encoding="utf-8"), playing)

    def test_closed_history_and_new_entry_are_both_checked(self):
        for old_history in (False, True):
            with self.subTest(old_history=old_history):
                fixture = self.fixture("next-playable")
                original = (fixture.root / "SAVE.md").read_text(encoding="utf-8")
                fixture.update("SAVE.md", line(original, "Workflow stage", "playing"))
                write_intent(fixture, "00000002", mechanic={"type": "adventure-close", "adventure_id": "0002",
                                                          "result": "failure"})
                render(fixture.root, "00000002")
                folder = fixture.root / "transactions" / "00000002"
                # A legacy proposal has no intent or renderer metadata.
                for name in ("render.json", "intent.json"):
                    (folder / name).unlink()
                candidate = folder / "new" / "SAVE.md"
                data = candidate.read_text(encoding="utf-8")
                revision = "6" if old_history else "9"
                self.assertIn(f"save-revision: {revision}", data)
                candidate.write_text(data.replace(f"save-revision: {revision}", "save-revision: 5"),
                                     encoding="utf-8", newline="\n")
                with self.assertRaisesRegex(ValidationError, "exactly one matching ledger"):
                    prepare(fixture.root, folder)

    def test_no_legacy_turn_can_change_a_link_without_validation(self):
        fixture = self.fixture()
        before = (fixture.root / "SAVE.md").read_text(encoding="utf-8")
        after = line(line(before, "Save revision", "6"), "Story sha256", "a" * 64)
        folder = transaction(fixture, TX, {"SAVE.md": after}, "stale story")
        with self.assertRaisesRegex(ValidationError, "Linked SHA-256 mismatch"):
            prepare(fixture.root, folder)
        self.assertFalse((folder / "manifest.json").exists())
        self.assertEqual((fixture.root / "SAVE.md").read_text(encoding="utf-8"), before)

    def test_unchanged_structure_can_still_use_fast_path(self):
        fixture = self.fixture()
        write_intent(fixture, TX, mutations=[DAMAGE])
        self.assertEqual(commit_intent(fixture.root, TX)["scope"], "turn")

    def test_control_mode_only_required_at_final_setup(self):
        fixture = self.fixture("await-lore")
        campaign = (fixture.root / "CAMPAIGN.md").read_text(encoding="utf-8")
        fixture.update("CAMPAIGN.md", line(campaign, "Control mode", "not-set"))
        self.assertEqual(validate(fixture.root)["workflow_stage"], "await-lore")
        ready = self.fixture("playable")
        campaign = (ready.root / "CAMPAIGN.md").read_text(encoding="utf-8")
        ready.update("CAMPAIGN.md", line(campaign, "Control mode", "not-set"))
        with self.assertRaises(ValidationError):
            validate(ready.root)

    def test_recovery_checks_linked_documents_before_write(self):
        fixture = self.fixture()
        folder = fixture.root / "transactions" / TX
        write_intent(fixture, TX, mutations=[DAMAGE])
        render(fixture.root, TX)
        self.assertEqual(prepare(fixture.root, folder)["scope"], "turn")
        before = (fixture.root / "SAVE.md").read_bytes()
        story = fixture.root / "CAMPAIGN_STORY.md"
        original = story.read_bytes()
        story.write_bytes(original + b"\n")
        with self.assertRaisesRegex(ValidationError, "Linked SHA-256 mismatch"):
            apply_or_recover(fixture.root, folder)
        self.assertEqual((fixture.root / "SAVE.md").read_bytes(), before)
        story.write_bytes(original)
        self.assertEqual(apply_or_recover(fixture.root, folder)["scope"], "full")

    def test_wrong_temporary_file_is_preserved_before_any_canonical_change(self):
        fixture = self.fixture()
        folder = fixture.root / "transactions" / TX
        write_intent(fixture, TX, mutations=[DAMAGE])
        render(fixture.root, TX)
        prepare(fixture.root, folder)
        before = (fixture.root / "SAVE.md").read_bytes()
        foreign = fixture.root / "characters" / "pc-01.md.tmp-v4"
        foreign.write_bytes(b"unknown")
        with self.assertRaisesRegex(ValidationError, "preserved"):
            apply_or_recover(fixture.root, folder)
        self.assertEqual(foreign.read_bytes(), b"unknown")
        self.assertEqual((fixture.root / "SAVE.md").read_bytes(), before)

    def test_interruption_after_sync_before_each_replace(self):
        replace = os.replace
        for label in ("render-pending.json", "proposal.json", "new/SAVE.md", "new/characters/pc-01.md",
                      "render.json", "preparing", "old/SAVE.md", "old/characters/pc-01.md",
                      "manifest.json", "prepared", "SAVE.md", "characters/pc-01.md", "committed"):
            with self.subTest(label=label):
                fixture = self.fixture()
                folder = fixture.root / "transactions" / TX
                resolve_check(fixture.root, TX, "roll-1", "1d20+2", "normal", 12, actor="pc-01")
                dice = (folder / "rolls.json").read_bytes()
                write_intent(fixture, TX, mutations=[DAMAGE])

                def interrupt(tmp, dst):
                    key = dst.relative_to(folder if folder in dst.parents else fixture.root).as_posix()
                    if key == "status":
                        key = tmp.read_text(encoding="ascii").strip()
                    if key == label:
                        raise InterruptedError(label)
                    replace(tmp, dst)

                with patch("state_commit.os.replace", side_effect=interrupt), self.assertRaises(InterruptedError):
                    commit_intent(fixture.root, TX)
                with patch("state_commit.dice_roll", side_effect=AssertionError("unexpected reroll")):
                    if label in {"preparing", "prepared", "committed", "manifest.json", "SAVE.md",
                                 "characters/pc-01.md"} or label.startswith("old/"):
                        result = apply_or_recover(fixture.root, folder)
                        self.assertEqual(result["scope"], "full")
                    else:
                        result = commit_intent(fixture.root, TX)
                    self.assertEqual(result["save_revision"], 6)
                    self.assertEqual(apply_or_recover(fixture.root, folder)["save_revision"], 6)
                self.assertFalse(list(fixture.root.rglob("*.tmp-v4")))
                self.assertEqual((folder / "rolls.json").read_bytes(), dice)
                manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
                for name in manifest["files"]:
                    self.assertEqual((fixture.root / name).read_bytes(), (folder / "new" / name).read_bytes())


if __name__ == "__main__":
    unittest.main()

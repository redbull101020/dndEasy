"""Bounded reads, transaction ownership and interrupted render regressions."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from state_render import compact_json, render, sha256
from test_state_render import write_intent
from test_validate_runtime import Fixture
from v4_core import MAX_TEXT_BYTES, ValidationError


TX = "00000001"
DAMAGE = {"op": "hp-delta", "actor": "pc-01", "value": -1}
SCENE = {"op": "scene-set", "scene": "start", "field": "Location", "value": "Порт"}
SHEET = "new/characters/pc-01.md"


class RenderSafetyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture("playing")
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        self.folder = self.root / "transactions" / TX
        self.receipt = self.folder / "render.json"
        self.save = (self.root / "SAVE.md").read_bytes()
        write_intent(self.fixture, TX, mutations=[DAMAGE])

    def rerender(self):
        return render(self.root, TX)

    def reject_without_state_change(self):
        with self.assertRaises(ValidationError):
            self.rerender()
        self.assertEqual((self.root / "SAVE.md").read_bytes(), self.save)

    def emulate_link_metadata(self, target, **overrides):
        # Restricted Windows tokens can read links but cannot create them.
        # Still exercise the runtime's real checks on the exact path.
        original = Path.lstat

        def lstat(path):
            info = original(path)
            if path != target:
                return info
            fields = dict(st_mode=info.st_mode, st_nlink=info.st_nlink, st_file_attributes=0)
            return SimpleNamespace(**{**fields, **overrides})

        self.enterContext(patch.object(Path, "lstat", lstat))

    def test_malformed_mechanic_rejected_before_render(self):
        for mechanic in ({"type": "paid-reroll"}, {"type": "adventure-close", "adventure_id": "0001"},
                         {"type": "item-identification-reroll", "actor": "pc-01"},
                         {"type": "item-effect", "mode": "automatic"},
                         {"type": "item-identification", "mode": "automatic"},
                         {"type": "item-curse-removal", "mode": "automatic"}):
            with self.subTest(kind=mechanic["type"]):
                write_intent(self.fixture, TX, mechanic=mechanic)
                with patch("state_render.recorded_rolls", side_effect=AssertionError("validated too late")):
                    self.reject_without_state_change()
                self.assertFalse(self.receipt.exists())
                self.assertFalse((self.folder / "new").exists())

    def test_duplicate_fields_and_oversized_input(self):
        path = self.folder / "intent.json"
        duplicate = b'{"schema_version":1,' + path.read_bytes()[1:]
        for raw in (duplicate, b"x" * (1024 * 1024 + 1)):
            path.write_bytes(raw)
            self.reject_without_state_change()

    def test_rejects_foreign_receipts_and_pending_records(self):
        self.rerender()
        own = self.receipt.read_bytes()
        foreign = compact_json({**json.loads(own), "transaction": "00000002"})
        for name in ("render.json", "render-pending.json", "render-pending.json.tmp-v4"):
            with self.subTest(name=name):
                path = self.folder / name
                path.write_bytes(foreign)
                self.reject_without_state_change()
                self.assertEqual(path.read_bytes(), foreign)
                if path == self.receipt:
                    path.write_bytes(own)
                else:
                    path.unlink()

    def test_proposal_cannot_authorize_unlisted_or_noncanonical_names(self):
        self.rerender()
        receipt = json.loads(self.receipt.read_bytes())
        write_intent(self.fixture, TX, mutations=[SCENE])
        # A matching digest alone must never authorize deletion of an extra result.
        other = self.folder / "new/characters/pc-02.md"
        other.write_bytes(b"unowned")
        for name in ("new/characters/pc-02.md", "new/CAMPAIGN.md", "new/characters/pc-01.md.tmp-v4",
                     "old/SAVE.md", "intent.json", "../00000002/proposal.json", "new//SAVE.md"):
            with self.subTest(name=name):
                modified = {**receipt, "files": {**receipt["files"], name: sha256(other.read_bytes())}}
                self.receipt.write_bytes(compact_json(modified))
                self.reject_without_state_change()
                self.assertEqual(other.read_bytes(), b"unowned")
                self.assertTrue((self.folder / SHEET).exists())

    def test_first_render_preflights_all_targets_before_writing_any(self):
        for name in (SHEET, SHEET + ".tmp-v4", "new/SAVE.md", "render.json.tmp-v4"):
            with self.subTest(name=name):
                path = self.folder / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"foreign")
                self.reject_without_state_change()
                self.assertEqual(path.read_bytes(), b"foreign")
                self.assertFalse((self.folder / "proposal.json").exists())
                self.assertFalse((self.folder / "render-pending.json").exists())
                path.unlink()

    def test_new_destination_conflict_preserves_previous_candidate(self):
        write_intent(self.fixture, TX, mutations=[SCENE])
        self.rerender()
        old = {name: (self.folder / name).read_bytes() for name in ("new/SAVE.md", "proposal.json", "render.json")}
        external = self.folder / SHEET
        external.parent.mkdir()
        external.write_bytes(b"foreign")
        write_intent(self.fixture, TX, mutations=[DAMAGE])
        self.reject_without_state_change()
        self.assertEqual(external.read_bytes(), b"foreign")
        self.assertEqual(old, {name: (self.folder / name).read_bytes() for name in old})

    def test_does_not_follow_directory_link_or_windows_junction(self):
        external = self.root / "unrelated"
        external.mkdir()
        marker = external / "SAVE.md"
        marker.write_bytes(b"unowned")
        link = self.folder / "new"
        if os.name == "nt":
            import _winapi
            try:
                _winapi.CreateJunction(str(external), str(link))
            except PermissionError:
                link.mkdir(exist_ok=True)
                self.emulate_link_metadata(link, st_file_attributes=0x400)
            else:
                self.addCleanup(link.rmdir)
        else:
            link.symlink_to(external, target_is_directory=True)
            self.addCleanup(link.unlink)
        with self.assertRaisesRegex(ValidationError, "Symlink|reparse"):
            self.rerender()
        self.assertEqual(marker.read_bytes(), b"unowned")
        self.assertEqual(list(external.iterdir()), [marker])
        self.assertFalse((self.folder / "proposal.json").exists())

    def test_refuses_hardlinked_outputs_before_cleanup(self):
        self.rerender()
        path = self.folder / SHEET
        other = self.root / "unrelated.md"
        try:
            other.hardlink_to(path)
        except PermissionError:
            self.emulate_link_metadata(path, st_nlink=2)
        write_intent(self.fixture, TX, mutations=[SCENE])
        self.reject_without_state_change()
        self.assertTrue(path.exists())
        if other.exists():
            self.assertTrue(path.samefile(other))

    def test_previous_large_output_refused_before_read(self):
        self.rerender()
        path = self.folder / SHEET
        path.write_bytes(b"x" * (MAX_TEXT_BYTES + 1))
        with self.assertRaisesRegex(ValidationError, "oversized"):
            self.rerender()
        self.assertEqual(path.stat().st_size, MAX_TEXT_BYTES + 1)

    def test_interrupted_cleanup_retries_only_its_own_files(self):
        self.rerender()
        write_intent(self.fixture, TX, mutations=[SCENE])
        unrelated = self.folder / "new/characters/pc-02.md"
        unrelated.write_bytes(b"untouched")
        replace = os.replace

        def interrupt(tmp, target):
            if target.name == "proposal.json":
                raise InterruptedError("proposal")
            replace(tmp, target)

        with patch("os.replace", side_effect=interrupt), self.assertRaises(InterruptedError):
            self.rerender()
        self.assertFalse((self.folder / SHEET).exists())
        result = self.rerender()
        self.assertEqual(set(result["files"]), {"new/SAVE.md", "proposal.json"})
        self.assertEqual(unrelated.read_bytes(), b"untouched")
        self.assertTrue(self.rerender()["idempotent"])
        self.assertFalse(list(self.folder.rglob("*.tmp-v4")))

    def test_changed_output_after_interruption_is_not_overwritten(self):
        replace = os.replace

        def interrupt(tmp, target):
            if target.name == "render.json":
                raise InterruptedError("render")
            replace(tmp, target)

        with patch("os.replace", side_effect=interrupt), self.assertRaises(InterruptedError):
            self.rerender()
        path = self.folder / SHEET
        path.write_bytes(b"changed after interruption")
        self.reject_without_state_change()
        self.assertEqual(path.read_bytes(), b"changed after interruption")
        self.assertTrue((self.folder / "render-pending.json").exists())


if __name__ == "__main__":
    unittest.main()

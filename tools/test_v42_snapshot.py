"""Round trips and safety boundaries for data-only snapshots."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import snapshot
from state_commit import commit_intent, resolve_check
from test_state_render import write_intent
from test_validate_runtime import Fixture, ROOT, line, sha
from v4_core import ValidationError, validate


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture("playing")
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        empty = Fixture("new")
        self.addCleanup(empty.close)
        self.template = empty.root
        for relative in snapshot.PACKAGE_FILES:
            path = self.template / relative
            if not path.exists():
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes((ROOT / relative).read_bytes())
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.target = Path(workspace.name) / "snapshot"
        self.output = Path(workspace.name) / "campaign"

    def test_round_trip_retains_receipts_and_uses_only_clean_tooling(self):
        resolve_check(self.root, "00000001", "roll-1", "1d20+3", "normal", 10, actor="pc-01", resolution="r-1")
        write_intent(self.fixture, "00000001", mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        receipt = commit_intent(self.root, "00000001")
        (self.root / "journal/0001.md").write_bytes(b"checkpoint\n")
        (self.root / "references/unrelated.pdf").write_bytes(b"unrelated")
        original = (self.root / "SAVE.md").read_bytes()
        result = snapshot.create_snapshot(self.root, self.target)
        self.assertEqual(result["save_revision"], receipt["save_revision"])
        self.assertFalse((self.target / "tools").exists())
        self.assertFalse((self.target / "references").exists())
        snapshot.restore_snapshot(self.template, self.target, self.output)
        self.assertEqual((self.output / "SAVE.md").read_bytes(), original)
        self.assertEqual((self.root / "SAVE.md").read_bytes(), original)
        self.assertEqual((self.output / "journal/0001.md").read_bytes(), b"checkpoint\n")
        self.assertEqual((self.output / "tools/turn_context.py").read_bytes(),
                         (self.template / "tools/turn_context.py").read_bytes())
        self.assertTrue(commit_intent(self.output, "00000001")["replayed"])
        self.assertEqual(validate(self.output), validate(self.root))

    def test_pending_or_changed_source_cannot_publish(self):
        original = snapshot._inventory

        def change_after_copy(root, **options):
            result = original(root, **options)
            if options.get("copy_to") is not None:
                (root / "journal/0001.md").write_bytes(b"new")
            return result

        with patch.object(snapshot, "_inventory", side_effect=change_after_copy):
            with self.assertRaisesRegex(ValidationError, "changed during snapshot"):
                snapshot.create_snapshot(self.root, self.target)
        self.assertFalse(self.target.exists())
        (self.root / "transactions/00000001").mkdir()
        with self.assertRaisesRegex(ValidationError, "Unfinished transaction"):
            snapshot.create_snapshot(self.root, self.target)
        self.assertFalse(self.target.exists())

    def test_restore_checks_index_and_rejects_unexpected_files(self):
        snapshot.create_snapshot(self.root, self.target)
        path = self.target / snapshot.INDEX
        index = json.loads(path.read_bytes())
        index["sha256"]["../outside.md"] = "a" * 64
        path.write_text(json.dumps(index), encoding="utf-8")
        with self.assertRaisesRegex(ValidationError, "hashes"):
            snapshot.restore_snapshot(self.template, self.target, self.output)
        self.assertFalse(self.output.exists())
        self.assertFalse((self.output.parent / "outside.md").exists())
        (self.target / "trusted.py").write_bytes(b"unexpected")
        with self.assertRaisesRegex(ValidationError, "Unexpected snapshot entry"):
            snapshot.restore_snapshot(self.template, self.target, self.output)
        self.assertFalse(self.output.exists())

    def test_no_overwrite_or_nested_target_or_nonpristine_template(self):
        with self.assertRaises(ValidationError):
            snapshot.create_snapshot(self.root, self.root / "nested")
        snapshot.create_snapshot(self.root, self.target)
        with self.assertRaises(ValidationError):
            snapshot.create_snapshot(self.root, self.target)
        with self.assertRaisesRegex(ValidationError, "Clean template"):
            snapshot.restore_snapshot(self.root, self.target, self.output)
        self.output.mkdir()
        with self.assertRaises(ValidationError):
            snapshot.restore_snapshot(self.template, self.target, self.output)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_linked_or_reparse_history_is_rejected(self):
        entry = self.root / "journal/0001.md"
        source = self.root / "backups/source.md"
        source.write_bytes(b"checkpoint")
        try:
            os.link(source, entry)
        except OSError:
            entry.write_bytes(b"checkpoint")
        else:
            with self.assertRaisesRegex(ValidationError, "Unsafe file"):
                snapshot.create_snapshot(self.root, self.target)
        original = Path.lstat
        for links, flags in ((2, 0), (1, 0x400)):
            def linked(path):
                info = original(path)
                if path != entry:
                    return info
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=links, st_file_attributes=flags)

            with patch.object(Path, "lstat", linked), self.assertRaises(ValidationError):
                snapshot.create_snapshot(self.root, self.target)
            self.assertFalse(self.target.exists())

    def test_local_baseline_must_be_provided_separately_and_match(self):
        path = self.root / "CAMPAIGN.md"
        campaign = path.read_text(encoding="utf-8")
        campaign = line(campaign, "Baseline reference access", "local: references/book.pdf")
        campaign = line(campaign, "Baseline reference SHA-256", sha("exact edition"))
        path.write_text(campaign, encoding="utf-8", newline="\n")
        (self.root / "references/book.pdf").write_bytes(b"exact edition")
        snapshot.create_snapshot(self.root, self.target)
        self.assertFalse((self.target / "references/book.pdf").exists())
        with self.assertRaises(ValidationError):
            snapshot.restore_snapshot(self.template, self.target, self.output)
        book = self.template / "references/book.pdf"
        book.write_bytes(b"other edition")
        with self.assertRaisesRegex(ValidationError, "SHA-256 mismatch"):
            snapshot.restore_snapshot(self.template, self.target, self.output)
        self.assertFalse(self.output.exists())
        book.write_bytes(b"exact edition")
        snapshot.restore_snapshot(self.template, self.target, self.output)
        self.assertEqual((self.output / "references/book.pdf").read_bytes(), book.read_bytes())


if __name__ == "__main__":
    unittest.main()

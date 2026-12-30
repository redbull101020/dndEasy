"""Regression coverage for restoring usable campaign histories and selecting adventures."""

import json
from pathlib import Path
import tempfile
import unittest

import snapshot
from state_commit import abort, commit_intent, resolve_check
from test_state_render import write_intent
from test_validate_runtime import Fixture, ROOT, sha
from turn_context import build_context
from v4_core import ValidationError


TX = "00000001"


class SnapshotContextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.target = Path(temp.name) / "snapshot"
        self.output = Path(temp.name) / "restored"

    def fixture(self, stage="playing"):
        fixture = Fixture(stage)
        self.addCleanup(fixture.close)
        return fixture

    def template(self):
        root = self.fixture("new").root
        for relative in snapshot.PACKAGE_FILES:
            path = root / relative
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((ROOT / relative).read_bytes())
        return root

    def rolled(self, cancel=False):
        fixture = self.fixture()
        root = fixture.root
        resolve_check(root, TX, "roll-1", "1d20+2", "normal", 12, actor="pc-01")
        if cancel:
            abort(root, root / "transactions" / TX, "Отмена заявки")
        else:
            write_intent(fixture, TX, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
            commit_intent(root, TX)
        return root

    def test_v1_snapshot_keeps_historical_receipts_and_cancellations(self):
        root = self.rolled()
        resolve_check(root, "00000002", "roll-2", "1d20+2", "normal", 12, actor="pc-01")
        abort(root, root / "transactions/00000002", "Отмена")
        snapshot.create_snapshot(root, self.target)
        index = json.loads((self.target / snapshot.INDEX).read_bytes())
        self.assertEqual(index["format"], "campaign-snapshot-1")
        snapshot.restore_snapshot(self.template(), self.target, self.output)
        self.assertEqual((self.output / "SAVE.md").read_bytes(), (root / "SAVE.md").read_bytes())
        cancellation = "transactions/00000002/abort.json"
        self.assertEqual((self.output / cancellation).read_bytes(), (root / cancellation).read_bytes())
        self.assertTrue(commit_intent(self.output, TX)["replayed"])

    def test_create_rejects_receipts_that_cannot_be_replayed(self):
        root = self.rolled()
        path = root / "transactions" / TX / "manifest.json"
        raw = path.read_bytes()
        for section, key, value in (("candidate", "campaign_id", "a" * 32), ("baseline", "CAMPAIGN.md", "0" * 64)):
            with self.subTest(section=section):
                manifest = json.loads(raw)
                manifest[section][key] = value
                path.write_text(json.dumps(manifest), encoding="utf-8")
                with self.assertRaises(ValidationError):
                    commit_intent(root, TX)
                destination = self.target.with_name(section)
                with self.assertRaises(ValidationError):
                    snapshot.create_snapshot(root, destination)
                self.assertFalse(destination.exists())

    def test_restore_rejects_inconsistent_legacy_snapshot_even_with_valid_index(self):
        root = self.rolled()
        snapshot.create_snapshot(root, self.target)
        relative = f"transactions/{TX}/manifest.json"
        manifest = json.loads((self.target / relative).read_bytes())
        manifest["candidate"]["campaign_id"] = "a" * 32
        raw = json.dumps(manifest)
        (self.target / relative).write_bytes(raw.encode("utf-8"))
        index = self.target / snapshot.INDEX
        data = json.loads(index.read_bytes())
        data["sha256"][relative] = sha(raw)
        index.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValidationError):
            snapshot.restore_snapshot(self.template(), self.target, self.output)
        self.assertFalse(self.output.exists())

    def test_cancelled_rolls_must_match_the_cancellation_record(self):
        root = self.rolled(cancel=True)
        path = root / "transactions" / TX / "abort.json"
        data = json.loads(path.read_bytes())
        data["rolls"] = []
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValidationError):
            snapshot.create_snapshot(root, self.target)
        self.assertFalse(self.target.exists())

    def test_index_revision_must_be_an_integer(self):
        snapshot.create_snapshot(self.fixture("await-lore").root, self.target)
        path = self.target / snapshot.INDEX
        index = json.loads(path.read_bytes())
        self.assertEqual(index["state"]["save_revision"], 1)
        index["state"]["save_revision"] = True
        path.write_text(json.dumps(index), encoding="utf-8")
        with self.assertRaises(ValidationError):
            snapshot.restore_snapshot(self.template(), self.target, self.output)
        self.assertFalse(self.output.exists())

    def test_close_cannot_select_a_future_adventure(self):
        for stage in ("await-final-settings", "next-candidate"):
            with self.subTest(stage=stage):
                root = self.fixture(stage).root
                result = build_context(root, "source", source_type="adventure", section="Rewards")
                self.assertIn("content", result["data"]["dm_private"])
                with self.assertRaises(ValidationError):
                    build_context(root, "close")


if __name__ == "__main__":
    unittest.main()

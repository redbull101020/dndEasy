"""Integrity of the campaign's historical receipts during transfer and replay."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from runtime_model import ValidationError, WriterBusy
import snapshot
from diagnostics import diagnose
from state_commit import abort, begin, commit_intent
from test_state_render import write_intent
from test_validate_runtime import Fixture, ROOT, line, sha
import transaction_store


class TransferIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture("playing")
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.destination = Path(temp.name) / "snapshot"

    def commit(self, identifier):
        write_intent(self.fixture, identifier, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        commit_intent(self.root, identifier)
        return self.root / "transactions" / identifier

    def reject(self, reason):
        with self.assertRaisesRegex(ValidationError, reason):
            snapshot.create_snapshot(self.root, self.destination)
        self.assertFalse(self.destination.exists())

    def check_invalid_history(self, relative, changes):
        """An index matching the damaged file must not authorize a restore."""
        clean = Fixture("new")
        self.addCleanup(clean.close)
        for name in snapshot.PACKAGE_FILES:
            target = clean.root / name
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((ROOT / name).read_bytes())
        archive = self.destination.with_name("archive")
        snapshot.create_snapshot(self.root, archive)
        index = archive / snapshot.INDEX
        metadata = json.loads(index.read_bytes())
        for change in changes:
            with self.subTest(relative=relative, change=change):
                raw = json.dumps(change)
                (self.root / relative).write_bytes(raw.encode())
                (archive / relative).write_bytes(raw.encode())
                metadata["sha256"][relative] = sha(raw)
                index.write_bytes(json.dumps(metadata).encode())
                with self.assertRaises(ValidationError):
                    snapshot.create_snapshot(self.root, self.destination)
                self.assertFalse(self.destination.exists())
                with self.assertRaises(ValidationError):
                    snapshot.restore_snapshot(clean.root, archive, self.destination)
                self.assertFalse(self.destination.exists())

    def test_snapshots_reject_changed_proposal_even_with_consistent_index(self):
        folder = self.commit("00000001")
        path = folder / "proposal.json"
        self.check_invalid_history(path.relative_to(self.root).as_posix(),
                                   [{**json.loads(path.read_bytes()), "reason": "Other"}])

    def test_snapshots_reject_invalid_cancellation_even_with_consistent_index(self):
        begin(self.root, "00000001")
        folder = self.root / "transactions/00000001"
        abort(self.root, folder, "Отмена")
        self.check_invalid_history("transactions/00000001/abort.json", [
            {"reason": " ", "rolls": []}, {"reason": 1, "rolls": []},
            {"reason": "Отмена", "rolls": [], "extra": True},
        ])

    def test_abort_retry_rejects_conflicting_publication(self):
        begin(self.root, "00000001")
        folder = self.root / "transactions/00000001"
        abort(self.root, folder, "Отмена")
        for name in ("abort.json", "status"):
            pending = folder / (name + ".tmp-v4")
            raw = (folder / name).read_bytes()
            pending.write_bytes(raw)
            with self.assertRaises(ValidationError):
                abort(self.root, folder, "Отмена")
            self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
            self.assertEqual(pending.read_bytes(), raw)
            pending.unlink()
        self.assertTrue(abort(self.root, folder, "Отмена")["replayed"])

    def test_old_receipt_must_match_its_own_save_not_the_current_one(self):
        folder = self.commit("00000002")
        self.commit("00000001")
        path = folder / "manifest.json"
        raw = path.read_bytes()
        for key, wrong in (("campaign_status", "paused"), ("active_adventure", "0002"),
                           ("character_count", 2), ("completed_adventures", 1),
                           ("configuration_status", "setup-required")):
            with self.subTest(key=key):
                manifest = json.loads(raw)
                manifest["candidate"][key] = wrong
                path.write_text(json.dumps(manifest), encoding="utf-8")
                self.reject("differs? from SAVE.md")
                with self.assertRaises(ValidationError):
                    commit_intent(self.root, folder.name)
        path.write_bytes(raw)
        self.assertEqual(snapshot.create_snapshot(self.root, self.destination)["save_revision"], 7)
        self.assertEqual(commit_intent(self.root, folder.name)["save_revision"], 6)

    def test_duplicate_committed_revision_is_rejected(self):
        folder = self.commit("00000001")
        second = shutil.copytree(folder, folder.with_name("00000002"))
        # Make either package valid on its own, regardless of filesystem iteration order.
        path = second / "render.json"
        data = json.loads(path.read_bytes())
        data["transaction"] = second.name
        path.write_bytes(json.dumps(data).encode())
        self.reject("Duplicate committed save revision")

    def test_missing_intent_digest_must_not_turn_a_request_into_a_legacy_proposal(self):
        path = self.commit("00000001") / "manifest.json"
        manifest = json.loads(path.read_bytes())
        del manifest["intent_sha256"]
        path.write_text(json.dumps(manifest), encoding="utf-8")
        self.reject("Changed transaction intent")

    def test_adjacent_receipts_must_agree_on_the_intermediate_save(self):
        self.commit("00000001")
        folder = self.commit("00000002")
        path = folder / "old/SAVE.md"
        changed = line(path.read_text(encoding="utf-8"), "Last transition", "kind=ordinary")
        path.write_bytes(changed.encode())
        receipt = folder / "manifest.json"
        manifest = json.loads(receipt.read_bytes())
        manifest["baseline"]["SAVE.md"] = manifest["files"]["SAVE.md"]["old"] = sha(changed)
        receipt.write_text(json.dumps(manifest), encoding="utf-8")
        self.reject("Inconsistent transaction history")

    def test_missing_legacy_history_is_not_a_conflict(self):
        self.commit("00000001")
        text = (self.root / "SAVE.md").read_text(encoding="utf-8")
        self.fixture.update("SAVE.md", line(text, "Save revision", "7"))
        self.commit("00000003")
        self.assertEqual(snapshot.create_snapshot(self.root, self.destination)["save_revision"], 8)

    def test_current_save_cannot_diverge_at_same_revision(self):
        self.commit("00000001")
        text = (self.root / "SAVE.md").read_text(encoding="utf-8")
        self.fixture.update("SAVE.md", line(text, "Last transition", "kind=ordinary"))
        self.reject("Latest transaction differs")
        with self.assertRaisesRegex(ValidationError, "Invalid transaction receipt"):
            commit_intent(self.root, "00000001")

    def test_snapshot_waits_for_the_campaign_writer_before_reading(self):
        with (transaction_store.writer_lock(self.root), patch.object(transaction_store, "WRITER_TIMEOUT", 0),
              ThreadPoolExecutor(max_workers=1) as worker, patch.object(snapshot, "_state") as read):
            pending = worker.submit(snapshot.create_snapshot, self.root, self.destination)
            with self.assertRaises(WriterBusy):
                pending.result(timeout=10)
            read.assert_not_called()
        self.assertFalse(self.destination.exists())
        self.assertEqual(snapshot.create_snapshot(self.root, self.destination)["save_revision"], 5)

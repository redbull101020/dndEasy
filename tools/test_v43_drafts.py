"""A second writer's external draft must not trap a partially applied turn."""

import hashlib
import unittest
from unittest.mock import patch

import transaction_store as store
from state_commit import abort, apply_or_recover, commit_intent, prepare, resolve_check
from state_render import render
from test_state_render import write_intent
from test_v43_recovery import interrupt_before_replace
from test_validate_runtime import Fixture
from v4_core import ValidationError, validate


TX, OTHER = "00000001", "00000002"
REASON = "Отмена второго черновика"
HIT = {"op": "hp-delta", "actor": "pc-01", "value": -1}


class DraftRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture("playing")
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        self.folder = self.root / "transactions" / TX
        self.other = self.folder.parent / OTHER
        self.save = self.root / "SAVE.md"
        self.sheet = self.root / "characters/pc-01.md"

    def files(self):
        paths = (self.save, self.sheet, self.sheet.with_name(self.sheet.name + ".tmp-v4"),
                 *self.folder.parent.rglob("*"))
        return {p: p.read_bytes() for p in paths if p.is_file()}

    def partial_apply(self, *, intent):
        write_intent(self.fixture, TX, mutations=[HIT])
        stale = (self.folder / "intent.json").read_bytes()
        with interrupt_before_replace(self.sheet):
            commit_intent(self.root, TX)
        self.assertEqual((self.folder / "status").read_bytes(), b"prepared\n")
        self.assertEqual(self.save.read_bytes(), (self.folder / "new/SAVE.md").read_bytes())
        self.assertEqual(self.sheet.read_bytes(), (self.folder / "old/characters/pc-01.md").read_bytes())
        with self.assertRaises(ValidationError):
            validate(self.root, check_transactions=False)
        # A second chat stages input while the SAVE roster and sheet still disagree.
        self.other.mkdir()
        if intent:
            (self.other / "intent.json").write_bytes(stale)
        before = self.files()
        with self.assertRaisesRegex(ValidationError, "unfinished transaction"):
            apply_or_recover(self.root, self.folder)
        self.assertEqual(self.files(), before)

    def cancel_and_finish(self):
        before = self.files()
        result = abort(self.root, self.other, REASON)
        self.assertEqual(result, {"status": "aborted", "reason": REASON, "rolls": []})
        self.assertEqual((self.other / "status").read_bytes(), b"aborted\n")
        for path, data in before.items():
            if path.parent != self.other or path.name == "intent.json":
                self.assertEqual(path.read_bytes(), data)
        self.assertEqual(apply_or_recover(self.root, self.folder)["save_revision"], 6)
        self.assertTrue(commit_intent(self.root, TX)["replayed"])
        self.assertEqual(validate(self.root)["save_revision"], 6)
        self.assertIn(b"- HP (current / max): 11 / 12\n", self.sheet.read_bytes())
        self.assertFalse(list(self.root.rglob("*.tmp-v4")))

    def test_empty_draft_can_be_cancelled_during_partial_apply(self):
        self.partial_apply(intent=False)
        self.cancel_and_finish()

    def test_intent_only_abort_resumes_after_two_interrupted_writes(self):
        self.partial_apply(intent=True)
        for name in ("abort.json", "status"):
            with interrupt_before_replace(self.other / name):
                abort(self.root, self.other, REASON)
            before = self.files()
            with self.assertRaises(ValidationError):
                abort(self.root, self.other, "Другая причина")
            with self.assertRaises(ValidationError):
                apply_or_recover(self.root, self.folder)
            self.assertEqual(self.files(), before)
        self.cancel_and_finish()

    def test_second_package_with_additional_files_cannot_bypass_validation(self):
        self.partial_apply(intent=True)
        for name in ("roll-01.json", "proposal.json", "manifest.json", "render.json", "unknown"):
            with self.subTest(name=name):
                extra = self.other / name
                extra.write_bytes(b"{}")
                before = self.files()
                with self.assertRaises(ValidationError):
                    abort(self.root, self.other, REASON)
                self.assertEqual(self.files(), before)
                extra.unlink()

    def test_expected_digest_binds_commit_and_replay_to_callers_intent(self):
        write_intent(self.fixture, TX, mutations=[HIT])
        request = self.folder / "intent.json"
        initial = request.read_bytes()
        original = hashlib.sha256(initial).hexdigest()
        write_intent(self.fixture, TX, mutations=[{**HIT, "value": -3}])
        changed = request.read_bytes()
        replacement = hashlib.sha256(changed).hexdigest()
        self.assertNotEqual(original, replacement)

        # Even the legacy command binds its input before waiting for the lock.
        expected = self.files()
        request.write_bytes(initial)
        lock = store._try_lock

        def replace_before_acquiring(fd):
            request.write_bytes(changed)
            lock(fd)

        with patch.object(store, "_try_lock", side_effect=replace_before_acquiring):
            with self.assertRaises(ValidationError):
                commit_intent(self.root, TX)
        self.assertEqual(self.files(), expected)

        for replay in (False, True):
            before = self.files()
            with self.assertRaises(ValidationError):
                commit_intent(self.root, TX, expected_intent_sha256=original)
            self.assertEqual(self.files(), before)
            result = commit_intent(self.root, TX, expected_intent_sha256=replacement)
            self.assertEqual((result["save_revision"], result["replayed"]), (6, replay))
            self.assertIn(b"- HP (current / max): 9 / 12\n", self.sheet.read_bytes())

    def test_wrong_digest_cannot_resume_a_prepared_request(self):
        write_intent(self.fixture, TX, mutations=[HIT])
        request = (self.folder / "intent.json").read_bytes()
        render(self.root, TX)
        prepare(self.root, self.folder)
        before = self.files()
        with self.assertRaises(ValidationError):
            commit_intent(self.root, TX, expected_intent_sha256=hashlib.sha256(request + b" ").hexdigest())
        self.assertEqual(self.files(), before)
        result = commit_intent(self.root, TX, expected_intent_sha256=hashlib.sha256(request).hexdigest())
        self.assertEqual(result["save_revision"], 6)

    def test_completed_abort_replays_original_receipt_after_lost_response(self):
        rolled = resolve_check(self.root, TX, "roll-1", "1d20+2", "normal", 14, actor="pc-01")
        first = abort(self.root, self.folder, REASON)
        self.assertEqual(first["rolls"], [rolled])
        write_intent(self.fixture, OTHER, mutations=[HIT])
        commit_intent(self.root, OTHER)
        before = self.files()
        with patch("transaction_store.write_durable", side_effect=AssertionError("unexpected write")):
            retry = abort(self.root, self.folder, REASON)
            self.assertTrue(retry["replayed"])
            for field in ("status", "reason", "rolls"):
                self.assertEqual(retry[field], first[field])
            with self.assertRaises(ValidationError):
                abort(self.root, self.folder, "Другая причина")
        self.assertEqual(self.files(), before)

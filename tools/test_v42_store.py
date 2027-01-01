"""Boundaries for the local, single-writer transaction store."""

from __future__ import annotations

import copy
import json
import os
import stat
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import state_commit as commit
import transaction_store as store
from state_render import render
from test_state_render import write_intent
from test_validate_runtime import Fixture
from transaction_rules import recorded_rolls
from v4_core import MAX_TEXT_BYTES, ValidationError


TX = "00000001"


class TransactionStoreTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture("playing")
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        self.folder = self.root / "transactions" / TX
        self.folder.mkdir()

    def candidate(self):
        write_intent(self.fixture, TX, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        render(self.root, TX)

    def test_bounded_read_rejects_oversized_files_before_open(self):
        path = self.folder / "rolls.json"
        with path.open("wb") as stream:
            stream.truncate(store.JSON_LIMIT + 1)
        with patch.object(os, "open", side_effect=AssertionError("unbounded read")):
            with self.assertRaisesRegex(ValidationError, "oversized"):
                store.read_json(path)

    def test_same_size_replacement_between_stat_and_open_is_rejected(self):
        path = self.folder / "status"
        path.write_bytes(b"preparing\n")
        other = self.folder / "replacement"
        other.write_bytes(b"committed\n")
        original = os.open

        def swap(name, flags):
            other.replace(path)
            return original(name, flags)

        with patch.object(os, "open", swap), patch.object(os, "read", side_effect=AssertionError("unsafe read")):
            with self.assertRaisesRegex(ValidationError, "changed before reading"):
                store.read_bounded(path, store.STATUS_LIMIT)

    def test_short_reads_return_complete_bytes_and_stay_within_original_budget(self):
        path = self.folder / "intent.json"
        payload = bytes(range(256)) * 257
        path.write_bytes(payload)
        original = os.read
        received = 0

        def chunked(fd, size):
            nonlocal received
            self.assertLessEqual(size, len(payload) + 1 - received)
            chunk = original(fd, min(size, 4093))
            received += len(chunk)
            return chunk

        with patch.object(os, "read", chunked):
            result = store.read_bounded(path, len(payload))
        self.assertIs(type(result), bytes)
        self.assertEqual(result, payload)

    def test_truncation_after_full_read_is_rejected(self):
        path = self.folder / "status"
        path.write_bytes(b"committed\n")
        original = os.read

        def truncate(fd, size):
            data = original(fd, size)
            with path.open("r+b") as other:
                other.truncate(1)
            return data

        with patch.object(os, "read", truncate), self.assertRaisesRegex(ValidationError, "changed while reading"):
            store.read_bounded(path, store.STATUS_LIMIT)

    def test_changed_length_and_io_failure_close_the_handle(self):
        path = self.folder / "status"
        path.write_bytes(b"committed\n")
        for results, error in (((b"",), ValidationError), ((b"committed", b""), ValidationError),
                               ((b"committed\nx",), ValidationError), ((b"comm", b"itted\nx"), ValidationError),
                               ((OSError("read failure"),), OSError), ((b"comm", OSError("retry failed")), OSError)):
            with self.subTest(results=results), patch.object(os, "read", side_effect=results) as read:
                with self.assertRaises(error):
                    store.read_bounded(path, store.STATUS_LIMIT)
                self.assertEqual(read.call_count, len(results))
                fd, size = read.call_args_list[0].args
                self.assertEqual(size, len(b"committed\n") + 1)
                with self.assertRaises(OSError):
                    os.fstat(fd)

    def test_nested_duplicate_keys_nonfinite_numbers_and_invalid_encoding(self):
        for raw in (b'{"outer":{"a":true,"a":false}}', b'{"x":NaN}', b'{"x":Infinity}',
                    b'{"x":1e999}', b'{"x":"\xff"}', b'[]', b'{"a":' + b'[' * 2000 + b']' * 2000 + b'}'):
            with self.subTest(length=len(raw)), self.assertRaises(ValidationError):
                store.load_json(raw, "test")

    def test_oversized_candidate_fails_before_prepare_or_copy(self):
        self.candidate()
        before = (self.root / "SAVE.md").read_bytes()
        with (self.folder / "new" / "characters" / "pc-01.md").open("r+b") as stream:
            stream.truncate(MAX_TEXT_BYTES + 1)
        with self.assertRaisesRegex(ValidationError, "oversized"):
            commit.prepare(self.root, self.folder)
        self.assertEqual((self.root / "SAVE.md").read_bytes(), before)
        self.assertFalse((self.folder / "status").exists())

    def test_transaction_member_and_parent_must_be_owned(self):
        for name in ("../00000002/status", "new/../SAVE.md", "/status", "old/README.md",
                     "new/characters/pc-01.md:stream", "status.tmp-v4.tmp-v4", "roll-25.json", "new/SAVE.md/extra"):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                store.tx_path(self.root, self.folder, name)
        with self.assertRaises(ValidationError):
            store.read_status(self.root, self.root / "journal" / TX)

    def test_status_and_abort_limits_and_shape(self):
        status = self.folder / "status"
        status.write_bytes(b"committed" + b" " * store.STATUS_LIMIT)
        with self.assertRaises(ValidationError):
            store.unfinished_transaction(self.root)
        status.write_bytes(b"aborted\n")
        abort = self.folder / "abort.json"
        for raw in (b'{"reason":"","rolls":[]}', b'{"reason":"x","rolls":[true]}', b"x" * (store.ABORT_LIMIT + 1)):
            abort.write_bytes(raw)
            with self.assertRaises(ValidationError):
                store.unfinished_transaction(self.root)
        abort.write_bytes(b'{"reason":"test","rolls":[]}')
        self.assertIsNone(store.unfinished_transaction(self.root))

    def test_hardlinked_status_and_temporary_file_are_rejected(self):
        other = self.root / "journal" / "existing"
        other.write_bytes(b"committed\n")
        status = self.folder / "status"
        try:
            status.hardlink_to(other)
        except PermissionError as exc:
            self.skipTest(f"Hard links unavailable: {exc.strerror}")
        with self.assertRaises(ValidationError):
            commit.begin(self.root, TX)
        status.unlink()
        temp = self.folder / "status.tmp-v4"
        temp.hardlink_to(other)
        with self.assertRaisesRegex(ValidationError, "preserved"):
            store.write_durable(status, b"committed\n", resume=True)
        self.assertTrue(temp.exists())
        self.assertEqual(other.read_bytes(), b"committed\n")

    def test_symlinked_status_is_never_followed(self):
        source = self.root / "journal" / "status"
        source.write_bytes(b"committed\n")
        try:
            (self.folder / "status").symlink_to(source)
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) in (5, 1314):
                self.skipTest("Creating Windows symlinks requires permission")
            raise
        with self.assertRaises(ValidationError):
            store.read_status(self.root, self.folder)
        with self.assertRaises(ValidationError):
            commit.abort(self.root, self.folder, "test")

    def test_directory_link_in_status_slot_is_rejected_before_any_read(self):
        # Windows permits junctions even when creating a file symlink is unavailable.
        destination = self.root / "journal"
        source = destination / "sentinel"
        source.write_bytes(b"committed\n")
        link = self.folder / "status"
        if os.name == "nt":
            import _winapi
            try:
                _winapi.CreateJunction(str(destination), str(link))
            except PermissionError as exc:
                self.skipTest(f"Junctions unavailable: {exc.strerror}")
        else:
            link.symlink_to(destination, target_is_directory=True)
        try:
            self.assertTrue(link.is_junction() if os.name == "nt" else link.is_symlink())
            with store.writer_lock(self.root), patch.object(os, "open", side_effect=AssertionError("unexpected file access")):
                with self.assertRaisesRegex(ValidationError, "Symlink or reparse"):
                    store.read_status(self.root, self.folder)
                with self.assertRaisesRegex(ValidationError, "Symlink or reparse"):
                    commit.abort(self.root, self.folder, "test")
        finally:
            if os.name == "nt":
                link.rmdir()
            else:
                link.unlink()
        self.assertEqual(source.read_bytes(), b"committed\n")

    def test_linked_transaction_directory_and_nested_candidate_are_rejected(self):
        # Use a genuine junction on Windows, where symlinks may require extra privileges.
        destination = self.root / "journal"
        for link in (self.folder / "new", self.root / "transactions" / "00000002"):
            if os.name == "nt":
                import _winapi
                try:
                    _winapi.CreateJunction(str(destination), str(link))
                except PermissionError as exc:
                    self.skipTest(f"Junctions unavailable: {exc.strerror}")
            else:
                link.symlink_to(destination, target_is_directory=True)
            try:
                with self.assertRaisesRegex(ValidationError, "Symlink or reparse"):
                    if link.name == "new":
                        store.tx_path(self.root, self.folder, "new/SAVE.md")
                    else:
                        list(store.iter_transaction_statuses(self.root))
            finally:
                if os.name == "nt":
                    link.rmdir()
                else:
                    link.unlink()
            self.assertTrue(destination.is_dir())

    def test_block_link_metadata_even_when_host_denies_creating_links(self):
        real = Path.lstat
        for mode, attributes, links in ((stat.S_IFDIR, 0x400, 1), (stat.S_IFLNK, 0, 1), (stat.S_IFREG, 0, 2)):
            def inspect(path):
                if path == self.folder / "status":
                    return SimpleNamespace(st_mode=mode, st_file_attributes=attributes, st_nlink=links)
                return real(path)

            with self.subTest(mode=mode), patch.object(Path, "lstat", inspect), self.assertRaises(ValidationError):
                store.read_status(self.root, self.folder)

    def test_render_receipt_must_belong_to_this_transaction(self):
        self.candidate()
        path = self.folder / "render.json"
        data = json.loads(path.read_bytes())
        data["transaction"] = "00000002"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValidationError):
            commit.prepare(self.root, self.folder)
        self.assertFalse((self.folder / "status").exists())

    def test_manifest_checks_every_nested_field_before_write(self):
        self.candidate()
        commit.prepare(self.root, self.folder)
        before = (self.root / "SAVE.md").read_bytes()
        path = self.folder / "manifest.json"
        saved = json.loads(path.read_bytes())
        for section, field, value in (("files", "SAVE.md", {"new": "d" * 64}),
                                      ("baseline", "CAMPAIGN.md", []),
                                      ("proposal", "targets", [False]),
                                      ("proposal", "mechanic", {"type": "paid-reroll"}),
                                      ("candidate", "save_revision", True),
                                      ("candidate", "operational_fingerprints_verified", 1)):
            with self.subTest(section=section, field=field):
                record = copy.deepcopy(saved)
                record[section][field] = value
                path.write_text(json.dumps(record), encoding="utf-8")
                with self.assertRaises(ValidationError):
                    commit.apply_or_recover(self.root, self.folder)
                self.assertEqual((self.root / "SAVE.md").read_bytes(), before)
        path.write_text(json.dumps(saved), encoding="utf-8")
        self.assertEqual(commit.apply_or_recover(self.root, self.folder)["status"], "PASS")

    def test_invalid_receipt_and_roll_attribution_fail_closed(self):
        commit.resolve_check(self.root, TX, "roll-1", "1d20", "normal", 12, actor="pc-01")
        receipt = self.folder / "roll-01.json"
        original = receipt.read_bytes()
        data = json.loads(original)
        data["event"]["check"]["actor"] = {}
        receipt.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValidationError):
            recorded_rolls(self.root, self.folder)
        receipt.write_bytes(original)
        record = json.loads((self.folder / "rolls.json").read_bytes())
        for key, value in (("actor", "../pc-01"), ("gp", False), ("sheet_sha256", {}), ("origin_transaction", TX)):
            with self.subTest(field=key):
                broken = copy.deepcopy(record)
                broken["checks"][0][key] = value
                with self.assertRaises(ValidationError):
                    store.validate_roll_record(broken)


if __name__ == "__main__":
    unittest.main()

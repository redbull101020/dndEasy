"""Bound transaction scans by operation counts, independent of disk speed."""

from __future__ import annotations

import stat
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import transaction_store as store
from test_validate_runtime import Fixture
from v4_core import ValidationError, validate


class TransactionScanTests(unittest.TestCase):
    def setUp(self):
        fixture = Fixture("playing")
        self.addCleanup(fixture.close)
        self.root = fixture.root
        self.directory = self.root / "transactions"

    def transaction(self, index, status=None):
        folder = self.directory / f"{index:08d}"
        folder.mkdir()
        if status is not None:
            (folder / "status").write_bytes(status)
        return folder

    def scan(self):
        return dict(store.iter_transaction_statuses(self.root))

    def test_each_parent_checked_once_and_each_status_read_once_per_pass(self):
        folders = [self.transaction(i, b"committed\n") for i in range(1, 11)]
        calls = Counter()
        original = store.os.lstat

        def count(path):
            calls[Path(path)] += 1
            return original(path)

        with patch.object(Path, "lstat", count), patch.object(store.os, "lstat", count), \
                patch.object(store, "read_bounded", wraps=store.read_bounded) as read:
            self.assertEqual(self.scan(), dict.fromkeys(folders, "committed"))
        self.assertEqual(calls[self.directory], 1)
        self.assertEqual(Counter(Path(c.args[0]) for c in read.call_args_list),
                         Counter(folder / "status" for folder in folders))
        for folder in folders:
            self.assertEqual(calls[folder], 1)
            self.assertEqual(calls[folder / "status"], 1)
        # A fresh pass must observe changes even if an earlier scan was clean.
        (folders[2] / "status").write_bytes(b"prepared\n")
        self.assertEqual(store.unfinished_transaction(self.root), folders[2].name)

    def test_every_unfinished_state_including_absent_status_blocks_play(self):
        self.transaction(1, b"committed")
        folder = self.transaction(2)
        for status in (None, "rolled", "preparing", "prepared"):
            with self.subTest(status=status):
                if status:
                    (folder / "status").write_bytes(status.encode("ascii"))
                self.assertEqual(self.scan()[folder], status)
                self.assertEqual(store.unfinished_transaction(self.root), folder.name)
                with self.assertRaisesRegex(ValidationError, "Unfinished transaction"):
                    validate(self.root, turn=True)

    def test_aborted_requires_a_bounded_valid_record(self):
        folder = self.transaction(1, b"aborted")
        for raw in (None, b'{"reason":" ","rolls":[]}', b'{"reason":"test","rolls":[{}]}',
                    b"x" * (store.ABORT_LIMIT + 1)):
            if raw:
                (folder / "abort.json").write_bytes(raw)
            with self.assertRaises(ValidationError):
                self.scan()
        (folder / "abort.json").write_bytes(b'{"reason":"user cancelled","rolls":[]}')
        self.assertEqual(self.scan(), {folder: "aborted"})

    def test_invalid_file_type_empty_oversized_and_unknown_status_are_not_skipped(self):
        folder = self.transaction(1)
        for raw in (b"", b"x" * (store.STATUS_LIMIT + 1), b"finished", b"\xff"):
            (folder / "status").write_bytes(raw)
            with self.assertRaises(ValidationError):
                self.scan()
        (folder / "status").write_bytes(b"committed")
        (self.directory / "00000002").write_bytes(b"file")
        with self.assertRaisesRegex(ValidationError, "transaction directory"):
            self.scan()

    def test_directory_reparse_and_linked_status_fail_before_open(self):
        folder = self.transaction(1, b"committed\n")
        original = store.os.lstat
        for target, mode, attrs, links in (
                (self.directory, stat.S_IFDIR, 0x400, 1),
                (folder, stat.S_IFDIR, 0x400, 1),
                (folder, stat.S_IFLNK, 0, 1),
                (folder / "status", stat.S_IFREG, 0, 2),
                (folder / "status", stat.S_IFLNK, 0, 1),
                (folder / "status", stat.S_IFREG, 0x400, 1)):
            def inspect(path):
                if Path(path) == target:
                    return SimpleNamespace(st_mode=mode, st_file_attributes=attrs, st_nlink=links)
                return original(path)

            with self.subTest(name=target.name), patch.object(Path, "lstat", inspect), \
                    patch.object(store.os, "lstat", inspect), \
                    patch.object(store.os, "open", side_effect=AssertionError("unsafe open")), \
                    self.assertRaises(ValidationError):
                self.scan()


if __name__ == "__main__":
    unittest.main()

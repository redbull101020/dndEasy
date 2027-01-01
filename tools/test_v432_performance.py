"""Bound history work independently of wall-clock speed and disk cache."""

from collections import Counter
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import state_commit as commit
import transaction_store as store
from test_state_render import write_intent
from test_validate_runtime import Fixture
from turn_context import build_context
from v4_core import ValidationError, validate


TX = "00000020"


class HistoryPathTests(unittest.TestCase):
    def test_history_reads_match_aliased_temp_path(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        child = Path(tmp.name) / "child"
        child.mkdir()
        # Keep cleanup tied to the real directory, never to the alias ending in "..".
        alias = SimpleNamespace(name=str(child / ".."), cleanup=tmp.cleanup)
        with patch.object(tempfile, "TemporaryDirectory", return_value=alias):
            game = Fixture("playing")
        status = game.root / "transactions" / "00000001" / "status"
        status.parent.mkdir()
        status.write_bytes(b"committed\n")
        with patch.object(store, "read_bounded", wraps=store.read_bounded) as read:
            build_context(game.root, "turn", actor="pc-01")
        paths = [Path(c.args[0]) for c in read.call_args_list]
        self.assertEqual([p for p in paths if p.name == "status"], [status])


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.game = Fixture("playing")
        self.addCleanup(self.game.close)
        self.root = self.game.root
        self.history = self.root / "transactions"
        self.current = self.history / TX
        self.previous = []
        for index in range(1, 14):
            folder = self.history / f"{index:08d}"
            folder.mkdir()
            path = folder / "status"
            path.write_bytes(b"committed\n")
            self.previous.append(path)
        # Force multiple batches and a partial last batch on both Windows and POSIX.
        for name, value in (("_STATUS_WORKERS", 3), ("_STATUS_BATCH", 6),
                            ("_STATUS_CHUNK", 2), ("_PARALLEL_THRESHOLD", 4)):
            self.enterContext(patch.object(store, name, value))

    def test_committed_history_uses_one_bounded_read_per_status(self):
        original = os.read
        sizes = []

        def read(fd, size):
            sizes.append(size)
            return original(fd, size)

        with patch.object(os, "read", read), patch.object(
                store, "Path", side_effect=AssertionError("built a path for a committed transaction")):
            self.assertIsNone(store.unfinished_transaction(self.root))
        self.assertEqual(sizes, [len(b"committed\n") + 1] * len(self.previous))

    def test_growth_after_status_read_blocks_roll_before_receipt(self):
        path = self.previous[-1]
        info = path.stat()
        original = os.read

        def append_after_read(fd, size):
            data = original(fd, size)
            if os.path.samestat(info, os.fstat(fd)):
                with path.open("ab") as other:
                    other.write(b"X")
            return data

        with patch.object(os, "read", append_after_read), patch("dice.secrets.randbelow", return_value=5) as draw:
            with self.assertRaisesRegex(ValidationError, "changed while reading"):
                commit.resolve_check(self.root, TX, "roll-1", "1d20", "normal", 12, actor="pc-01")
            draw.assert_not_called()
        self.assertEqual(path.read_bytes(), b"committed\nX")
        self.assertFalse(self.current.exists())

    def test_partial_status_read_allows_one_durable_roll_and_replay(self):
        info = self.previous[-1].stat()
        original = os.read

        def chunked(fd, size):
            if os.path.samestat(info, os.fstat(fd)):
                size = min(size, 4)
            return original(fd, size)

        args = (self.root, TX, "roll-1", "1d20", "normal", 12)
        with patch.object(os, "read", chunked), patch("dice.secrets.randbelow", return_value=5) as draw:
            first = commit.resolve_check(*args, actor="pc-01")
            receipt = self.current / "roll-01.json"
            before = receipt.read_bytes()
            self.assertEqual(commit.resolve_check(*args, actor="pc-01"), first)
            self.assertEqual(receipt.read_bytes(), before)
            draw.assert_called_once()

    def test_fresh_roll_reads_history_once_and_each_write_boundary_checks_again(self):
        read = store.read_bounded
        visits = []

        def count(path, *args, **kwargs):
            target = Path(path)
            if target.name == "status" and target.parent != self.current:
                visits.append(target)
            return read(path, *args, **kwargs)

        def check(passes):
            self.assertEqual(Counter(visits), Counter(self.previous * passes))
            visits.clear()

        with patch.object(store, "read_bounded", count):
            build_context(self.root, "turn", actor="pc-01")
            check(1)
            commit.resolve_check(self.root, TX, "roll-1", "1d20", "normal", 12, actor="pc-01")
            check(1)
            second = commit.resolve_check(self.root, TX, "roll-2", "1d20", "normal", 12, actor="pc-01")
            check(1)
            self.assertEqual(commit.resolve_check(self.root, TX, "roll-2", "1d20", "normal", 12,
                                                  actor="pc-01"), second)
            check(1)
            write_intent(self.game, TX)
            self.assertEqual(commit.commit_intent(self.root, TX)["save_revision"], 6)
            check(3)  # prepare, apply, post-commit validation

    def test_resolve_replay_and_new_roll_both_reject_a_competing_draft(self):
        original = commit.resolve_check(self.root, TX, "roll-1", "1d20", "normal", 12)
        (self.history / "00000021").mkdir()
        with patch.object(commit, "dice_roll", side_effect=AssertionError("unexpected roll")):
            for roll_id in ("roll-1", "roll-2"):
                with self.subTest(roll=roll_id), self.assertRaisesRegex(ValidationError, "unfinished transaction"):
                    commit.resolve_check(self.root, TX, roll_id, "1d20", "normal", 12)
            self.assertEqual(commit.roll_once(self.root, self.current, "roll-1", "1d20", "normal", 12,
                                              None, None, None), original)
        self.assertFalse((self.current / "roll-02.json").exists())

    def test_ordered_bounded_batches_match_sequential_results(self):
        with patch.object(store, "_STATUS_WORKERS", 1):
            expected = list(store.iter_transaction_statuses(self.root))
        with patch.object(store, "_scan_chunk", wraps=store._scan_chunk) as scan:
            results = store.iter_transaction_statuses(self.root)
            first = next(results)
            self.assertLessEqual(scan.call_count, 3)
            self.assertEqual([first, *results], expected)
            self.assertEqual(scan.call_count, 7)
        with patch.object(store, "_PARALLEL_THRESHOLD", 32), patch.object(
                store, "_STATUS_BATCH", 100), patch.object(store, "_scan_chunk",
                side_effect=AssertionError("started a worker for a small campaign")):
            self.assertEqual(list(store.iter_transaction_statuses(self.root)), expected)

    def test_same_size_backdated_status_cannot_bypass_apply(self):
        status = self.previous[-1]
        original = status.stat()
        before = (self.root / "SAVE.md").read_bytes()
        write_intent(self.game, TX)
        write = commit.write_durable

        def change_after_prepare(path, data, **kwargs):
            write(path, data, **kwargs)
            if path == self.current / "status" and data == b"prepared\n":
                status.write_bytes(b"preparing\n")
                os.utime(status, ns=(original.st_atime_ns, original.st_mtime_ns))

        with patch.object(commit, "write_durable", change_after_prepare):
            with self.assertRaisesRegex(ValidationError, "unfinished transaction"):
                commit.commit_intent(self.root, TX)
        self.assertEqual((self.root / "SAVE.md").read_bytes(), before)
        self.assertEqual((self.current / "status").read_bytes(), b"prepared\n")
        status.write_bytes(b"committed\n")
        self.assertEqual(commit.apply_or_recover(self.root, self.current)["save_revision"], 6)

    def test_missing_status_or_new_draft_blocks_even_inside_same_lock(self):
        status = self.previous[-1]
        with store.writer_lock(self.root), patch.object(
                commit, "dice_roll", side_effect=AssertionError("unexpected roll")):
            self.assertIsNone(store.unfinished_transaction(self.root))
            status.unlink()
            with self.assertRaisesRegex(ValidationError, "unfinished transaction"):
                commit.resolve_check(self.root, TX, "roll-1", "1d20", "normal", 12)
            self.assertFalse(self.current.exists())
            status.write_bytes(b"committed\n")
            self.assertIsNone(store.unfinished_transaction(self.root))
            (self.history / "00000021").mkdir()
            with self.assertRaisesRegex(ValidationError, "Unfinished transaction"):
                validate(self.root, turn=True)
            with self.assertRaisesRegex(ValidationError, "unfinished transaction"):
                commit.resolve_check(self.root, TX, "roll-1", "1d20", "normal", 12)
            self.assertFalse(self.current.exists())

    def test_parallel_reader_preserves_file_and_cancellation_checks(self):
        status = self.previous[-1]
        original = os.lstat
        for target, mode, attributes, links in (
                (status.parent, stat.S_IFDIR, 0x400, 1), (status.parent, stat.S_IFLNK, 0, 1),
                (status, stat.S_IFREG, 0, 2), (status, stat.S_IFREG, 0x400, 1)):
            def inspect(path):
                if Path(path) == target:
                    return SimpleNamespace(st_mode=mode, st_file_attributes=attributes, st_nlink=links)
                return original(path)

            with self.subTest(target=target), patch.object(os, "lstat", inspect):
                with self.assertRaises(ValidationError):
                    store.unfinished_transaction(self.root)
        for raw in (b"", b"finished", b"x" * (store.STATUS_LIMIT + 1), b"aborted\n"):
            with self.subTest(raw=raw):
                status.write_bytes(raw)
                with self.assertRaises(ValidationError):
                    store.unfinished_transaction(self.root)
        reason = status.with_name("abort.json")
        reason.write_bytes(b'{"reason":"cancelled","rolls":[]}')
        self.assertIsNone(store.unfinished_transaction(self.root))
        reason.write_bytes(b'{"reason":"","rolls":[]}')
        with self.assertRaises(ValidationError):
            store.unfinished_transaction(self.root)

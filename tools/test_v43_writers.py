"""Real, separate OS processes competing for a synthetic campaign."""
from contextlib import redirect_stderr
import io
import json
import multiprocessing
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import state_commit as commit
import transaction_store as store
import turn_context
import validate_runtime
import workshop_render
from test_state_render import write_intent
from test_validate_runtime import Fixture
from v4_core import REVIEWED_OPERATIONAL_SHA256, ValidationError, validate


TX = "00000001"
OTHER = "00000002"
HIT = {"op": "hp-delta", "actor": "pc-01", "value": -1}


def _roll(root, tx, dc=12):
    return commit.resolve_check(root, tx, "roll-1", "1d20+2", "normal", dc, actor="pc-01")


def _run(root, pipe, baseline, action, args):
    # The development pre-seal runner supplies reviewed hashes in memory.
    REVIEWED_OPERATIONAL_SHA256.update(baseline)
    original = store._try_lock
    notified = False

    def observe(fd):
        nonlocal notified
        try:
            original(fd)
        except OSError:
            if not notified:
                pipe.send("blocked")
                notified = True
            raise

    with pipe, patch.object(store, "_try_lock", observe):
        try:
            result = action(root, *args)
        except ValidationError as error:
            result = {"error": str(error)}
        pipe.send(result)


def _crash(root, baseline):
    REVIEWED_OPERATIONAL_SHA256.update(baseline)
    replace = os.replace

    def stop_after_receipt(source, target):
        replace(source, target)
        if target.name == "roll-01.json":
            os._exit(17)  # deliberately bypass finally and all Python cleanup

    with patch("os.replace", stop_after_receipt):
        _roll(root, TX)


class WriterTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture("playing")
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        self.tx = self.root / "transactions" / TX
        self.context = multiprocessing.get_context("spawn")

    def start(self, action, *args):
        process = self.context.Process(target=action, args=(self.root, *args))
        process.start()

        def cleanup():
            if process.is_alive():
                process.terminate()
            process.join(10)
            process.close()

        self.addCleanup(cleanup)
        return process

    def race(self, action, left, right):
        workers = []
        with store.writer_lock(self.root):
            for args in (left, right):
                receiver, sender = self.context.Pipe(duplex=False)
                self.addCleanup(receiver.close)
                with sender:
                    workers.append((self.start(_run, sender, REVIEWED_OPERATIONAL_SHA256, action, args),
                                    receiver))
            # Do not depend on timing. Both processes must actually contend.
            for _, pipe in workers:
                self.assertTrue(pipe.poll(20))
                self.assertEqual(pipe.recv(), "blocked")
        results = []
        for worker, pipe in workers:
            self.assertTrue(pipe.poll(35))
            results.append(pipe.recv())
            worker.join(10)
            self.assertEqual(worker.exitcode, 0)
        return results

    def test_different_ids_on_same_revision_open_only_one_package(self):
        results = self.race(_roll, (TX,), (OTHER,))
        self.assertEqual(sum("error" in r for r in results), 1)
        self.assertIn("unfinished transaction", next(r["error"] for r in results if "error" in r))
        folders = list((self.root / "transactions").glob("[0-9]*"))
        self.assertEqual(len(folders), 1)
        write_intent(self.fixture, folders[0].name, mutations=[HIT])
        self.assertEqual(commit.commit_intent(self.root, folders[0].name)["save_revision"], 6)

    def test_same_id_conflicting_roll_parameters_keep_only_winning_result(self):
        results = self.race(_roll, (TX, 12), (TX, 18))
        self.assertEqual(sum("error" in r for r in results), 1)
        winner = next(r for r in results if "error" not in r)
        self.assertEqual(json.loads((self.tx / "rolls.json").read_bytes())["rolls"], [winner])
        self.assertIn("other parameters", next(r["error"] for r in results if "error" in r))
        self.assertFalse((self.tx / "roll-02.json").exists())

    def test_identical_roll_and_commit_have_one_effect_and_one_receipt(self):
        first, second = self.race(_roll, (TX,), (TX,))
        self.assertEqual(first, second)
        self.assertEqual(json.loads((self.tx / "rolls.json").read_bytes())["rolls"], [first])
        write_intent(self.fixture, TX, mutations=[HIT])
        results = self.race(commit.commit_intent, (TX,), (TX,))
        self.assertEqual(sorted(r["replayed"] for r in results), [False, True])
        receipt = json.loads((self.tx / "manifest.json").read_bytes())["candidate"]
        for result in results:
            self.assertEqual({k: result[k] for k in receipt}, receipt)
        self.assertEqual(validate(self.root)["save_revision"], 6)
        self.assertIn(b"- HP (current / max): 11 / 12", (self.root / "characters/pc-01.md").read_bytes())
        self.assertFalse(list(self.root.rglob("*.tmp-v4")))

    def test_process_exit_releases_lock_and_recovery_reuses_original_roll(self):
        child = self.start(_crash, REVIEWED_OPERATIONAL_SHA256)
        child.join(25)
        self.assertEqual(child.exitcode, 17)
        original = json.loads((self.tx / "roll-01.json").read_bytes())["event"]["roll"]
        with patch.object(commit, "dice_roll", side_effect=AssertionError("reroll")):
            self.assertEqual(commit.apply_or_recover(self.root, self.tx)["status"], "rolled")
            self.assertEqual(_roll(self.root, TX), original)
        self.assertEqual(validate(self.root, check_transactions=False)["save_revision"], 5)

    def test_timeout_does_not_start_operation_or_consume_dice(self):
        errors = io.StringIO()
        with (patch.object(store, "WRITER_TIMEOUT", 0),
              patch.object(store, "_try_lock", side_effect=PermissionError(13, "busy")),
              patch.object(commit, "dice_roll", side_effect=AssertionError("unexpected roll")),
              patch("sys.argv", ["state_commit", "resolve-check", TX, "--root", str(self.root),
                                 "--roll-id", "roll-1", "--expression", "1d20", "--dc", "14"]),
              redirect_stderr(errors)):
            self.assertEqual(commit.main(), 1)
        result = json.loads(errors.getvalue())
        self.assertEqual((result["code"], result["transaction"], result["action"]),
                         ("WRITER_BUSY", TX, "retry-same-request"))
        self.assertFalse(self.tx.exists())
        self.assertEqual(validate(self.root)["save_revision"], 5)

    def test_context_holds_one_revision_from_validation_through_projection(self):
        real_validate = turn_context.validate

        def during_read(*args, **kwargs):
            result = real_validate(*args, **kwargs)
            # A second writer attempts a real edit between validation and reading SAVE.md.
            with ThreadPoolExecutor(max_workers=1) as worker, patch.object(store, "WRITER_TIMEOUT", 0):
                with self.assertRaises(store.WriterBusy):
                    worker.submit(commit.begin, self.root, TX).result(timeout=10)
            return result

        for profile in ("bootstrap", "turn", "source"):
            with self.subTest(profile=profile), patch.object(turn_context, "validate", during_read):
                kwargs = {"source_type": "save", "section": "document"} if profile == "source" else {}
                view = turn_context.build_context(self.root, profile, expected_save_revision=5, **kwargs)
                self.assertEqual(view["save_revision"], 5)
                self.assertFalse(self.tx.exists())
        self.assertEqual(commit.begin(self.root, TX)["status"], "open")

    def test_preview_and_validation_wait_for_the_current_writer(self):
        errors = io.StringIO()
        with (patch.object(store, "WRITER_TIMEOUT", 0),
              patch.object(store, "_try_lock", side_effect=PermissionError(13, "busy")),
              patch("sys.argv", ["validate_runtime", "--root", str(self.root)]),
              redirect_stderr(errors)):
            with self.assertRaises(store.WriterBusy):
                workshop_render.preview(self.root, {})
            self.assertEqual(validate_runtime.main(), 1)
        self.assertEqual(json.loads(errors.getvalue())["code"], "WRITER_BUSY")
        self.assertFalse(self.tx.exists())

    def test_lock_is_local_reentrant_and_allows_validation(self):
        other = Fixture("playing")
        self.addCleanup(other.close)
        before = (self.root / "AGENTS.md").read_bytes()
        with store.writer_lock(self.root):
            self.assertEqual(validate(self.root)["save_revision"], 5)
            self.assertEqual(commit.begin(other.root, OTHER)["status"], "open")
            self.assertEqual(commit.begin(self.root, TX)["status"], "open")
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), before)

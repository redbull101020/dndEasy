"""Repeated crashes during recovery of rolls, paid rerolls and group rewards."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from state_commit import apply_or_recover, commit_intent, resolve_check
from test_state_render import write_intent
from test_validate_runtime import Fixture
from turn_context import build_context
from v4_core import ValidationError


@contextmanager
def interrupt_before_replace(target):
    """Interrupt a real durable write after sync, while keeping its temporary bytes."""
    replace = os.replace

    def stop(temp, dest):
        if dest == target:
            raise InterruptedError("simulated interruption")
        replace(temp, dest)

    with (patch("transaction_store.os.replace", side_effect=stop),
          unittest.TestCase().assertRaisesRegex(InterruptedError, "simulated interruption")):
        yield


class RepeatedRecoveryTests(unittest.TestCase):
    def test_receipt_reservation_failure_precedes_random_draw(self):
        fixture = Fixture("playing")
        self.addCleanup(fixture.close)
        tx = "00000001"
        folder = fixture.root / "transactions" / tx
        original_open = Path.open

        def deny(path, *args, **kwargs):
            if path == folder / "roll-01.json.tmp-v4":
                raise PermissionError("cannot reserve receipt")
            return original_open(path, *args, **kwargs)

        with (patch.object(Path, "open", deny), patch("dice.secrets.randbelow", return_value=5) as draw,
              self.assertRaisesRegex(PermissionError, "cannot reserve receipt")):
            resolve_check(fixture.root, tx, "roll-1", "1d20", "normal", 14, actor="pc-01")
        draw.assert_not_called()
        self.assertFalse(folder.exists())
        self.assertEqual(build_context(fixture.root, "bootstrap")["save_revision"], 5)

    def test_interruption_after_draw_before_receipt_bytes_blocks_silent_reroll(self):
        for index in (1, 2):
            with self.subTest(index=index):
                fixture = Fixture("playing")
                self.addCleanup(fixture.close)
                root = fixture.root
                tx = "00000001"
                folder = root / "transactions" / tx
                if index == 2:
                    resolve_check(root, tx, "roll-1", "1d20", "normal", 14, actor="pc-01")
                before = (root / "SAVE.md").read_bytes()
                params = (root, tx, f"roll-{index}", "1d20", "normal", 14)
                with (patch("dice.secrets.randbelow", return_value=5) as draw,
                      patch("state_commit._receipt", side_effect=InterruptedError("lost after draw")),
                      self.assertRaisesRegex(InterruptedError, "lost after draw")):
                    resolve_check(*params, actor="pc-01")
                draw.assert_called_once()
                marker = folder / f"roll-{index:02d}.json.tmp-v4"
                self.assertTrue(marker.is_file(), "Missing evidence of the interrupted draw")
                self.assertEqual(marker.read_bytes(), b"")
                pending = {p: p.read_bytes() for p in folder.iterdir() if p.is_file()}
                with patch("state_commit.dice_roll", side_effect=AssertionError("unexpected redraw")):
                    with self.assertRaisesRegex(ValidationError, "receipt"):
                        resolve_check(*params, actor="pc-01")
                    with self.assertRaisesRegex(ValidationError, "empty|receipt"):
                        apply_or_recover(root, folder)
                    with self.assertRaisesRegex(ValidationError, "Unfinished transaction"):
                        build_context(root, "bootstrap")
                self.assertEqual({p: p.read_bytes() for p in folder.iterdir() if p.is_file()}, pending)
                self.assertEqual((root / "SAVE.md").read_bytes(), before)

    def test_paid_reroll_survives_repeated_interruption_and_lost_acknowledgement(self):
        fixture = Fixture("playing")
        self.addCleanup(fixture.close)
        root = fixture.root
        origin, tx = "00000001", "00000002"
        folder = root / "transactions" / tx
        sheet = root / "characters/pc-01.md"
        resolve_check(root, origin, "roll-1", "1d20+2", "normal", 14, actor="pc-01")
        write_intent(fixture, origin)
        commit_intent(root, origin)

        def reroll():
            return resolve_check(root, tx, "roll-2", "1d20+2", "normal", 14, actor="pc-01",
                                 resolution="r-1", reroll_origin=origin, check_type="paid-reroll")

        with interrupt_before_replace(folder / "roll-01.json"):
            reroll()
        receipt = (folder / "roll-01.json.tmp-v4").read_bytes()
        roll = json.loads(receipt)["event"]["roll"]
        self.enterContext(patch("state_commit.dice_roll", side_effect=AssertionError("unexpected roll")))
        for target in ("rolls.json", "status"):
            with interrupt_before_replace(folder / target):
                apply_or_recover(root, folder)
            with self.assertRaisesRegex(ValidationError, "Unfinished transaction"):
                build_context(root, "bootstrap")
        self.assertEqual(apply_or_recover(root, folder),
                         {"status": "rolled", "transaction": tx, "roll_id": "roll-2"})
        self.assertEqual(reroll(), roll)
        self.assertIn(b"- GP: 20\n", sheet.read_bytes())
        write_intent(fixture, tx, mechanic={
            "type": "paid-reroll", "origin_transaction": origin, "actor": "pc-01",
            "resolution": "r-1", "new_outcome_gp_effect": 0, "new_outcome_gp_reason": "Без дохода",
        })
        with interrupt_before_replace(sheet):
            commit_intent(root, tx)
        with interrupt_before_replace(folder / "status"):
            apply_or_recover(root, folder)
        charged = sheet.read_bytes()
        self.assertEqual(charged.count(b"kind=reroll-fee; gp=-10"), 1)
        self.assertIn(b"- GP: 10\n", charged)
        self.assertEqual(apply_or_recover(root, folder)["save_revision"], 7)
        for replay in (commit_intent(root, tx), apply_or_recover(root, folder)):
            self.assertTrue(replay["replayed"])
            self.assertEqual((replay["save_revision"], replay["current_save_revision"]), (7, 7))
        self.assertEqual(reroll(), roll)
        self.assertEqual((folder / "roll-01.json").read_bytes(), receipt)
        self.assertEqual(json.loads((folder / "rolls.json").read_bytes())["rolls"], [roll])
        self.assertEqual(sheet.read_bytes(), charged)
        self.assertFalse(list(root.rglob("*.tmp-v4")))

    def test_mismatched_temp_preserved_after_first_reward_then_close_exactly_once(self):
        fixture = Fixture("playing", party=3, included=(1, 3))
        self.addCleanup(fixture.close)
        root = fixture.root
        tx = "00000001"
        folder = root / "transactions" / tx
        first, excluded, last = (root / f"characters/pc-{n:02d}.md" for n in (1, 2, 3))
        initial = excluded.read_bytes()
        write_intent(fixture, tx, mechanic={"type": "adventure-close", "adventure_id": "0001",
                                           "result": "success"})
        with interrupt_before_replace(last):
            commit_intent(root, tx)
        self.assertIn(b"- GP: 30\n", first.read_bytes())
        self.assertIn(b"- GP: 20\n", last.read_bytes())
        temp = last.with_name(last.name + ".tmp-v4")
        original = temp.read_bytes()
        temp.write_bytes(original.replace(b"- GP: 30\n", b"- GP: 31\n"))
        paths = [first, excluded, last, temp, root / "SAVE.md", folder / "manifest.json", folder / "status"]
        interrupted = [p.read_bytes() for p in paths]
        for operation, arg in ((apply_or_recover, folder), (commit_intent, tx)):
            with self.assertRaisesRegex(ValidationError, "preserved"):
                operation(root, arg)
            self.assertEqual([p.read_bytes() for p in paths], interrupted)
        with self.assertRaisesRegex(ValidationError, "Unfinished transaction"):
            build_context(root, "bootstrap")
        # Emulate an operator restoring the exact bytes saved before the damage.
        temp.write_bytes(original)
        with interrupt_before_replace(folder / "status"):
            apply_or_recover(root, folder)
        self.assertEqual(commit_intent(root, tx)["save_revision"], 6)
        self.assertTrue(apply_or_recover(root, folder)["replayed"])
        self.assertEqual(build_context(root, "bootstrap")["workflow_stage"], "between-adventures")
        self.assertEqual((root / "SAVE.md").read_bytes().count(b"- Adventure: 0001 |"), 1)
        for sheet in (first, last):
            data = sheet.read_bytes()
            self.assertEqual(data.count(b"- Award: adventure=0001;"), 1)
            self.assertEqual(data.count(b"kind=adventure-reward; gp=+10"), 1)
            self.assertIn(b"- GP: 30\n", data)
            self.assertIn(b"- Character revision: 2\n", data)
        self.assertEqual(excluded.read_bytes(), initial)
        self.assertFalse(list(root.rglob("*.tmp-v4")))

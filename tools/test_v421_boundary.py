"""Regression checks for V4.2.1 packaging and a rolled use of a consumable."""
from __future__ import annotations

import tempfile
from pathlib import Path
import unittest

import build_release
import state_commit as commit
import test_release
from test_state_render import write_intent, item_from_card
from test_validate_runtime import Fixture, item_card
from transaction_rules import sheet_inventory
from v4_core import ValidationError, validate


def inventory(actor: str, op: str, quantity: int) -> dict:
    return {"type": "inventory-change", "operations": [
        {"op": op, "actor": actor, "item": "arrow", "quantity_change": quantity, "peer": None}
    ]}


class RolledInventoryTests(unittest.TestCase):
    def setUp(self):
        f = self.fixture = Fixture("playing", party=2, included=(1, 2))
        self.addCleanup(f.close)
        self.root = f.root
        write_intent(f, "00000001", mechanic=inventory("pc-01", "acquire", 2),
                     new_items=[item_from_card(item_card("arrow", 1))])
        commit.commit_intent(f.root, "00000001")

    def check_cost(self, balance):
        name = "characters/pc-01.md"
        data = (self.root / name).read_bytes()
        items, _, log = sheet_inventory(data, name)
        self.assertEqual(items["arrow"]["quantity"], 1)
        self.assertEqual(len(log), 2)
        self.assertEqual(commit.gp(data), balance)

    def test_roll_and_use_commit_together_and_reroll_pays_only_the_fee(self):
        tx = "00000002"
        commit.resolve_check(self.root, tx, "roll-1", "1d20+2", "normal", 12, actor="pc-01")
        write_intent(self.fixture, tx, mechanic=inventory("pc-01", "use", -1))
        self.assertEqual(commit.commit_intent(self.root, tx)["save_revision"], 7)
        self.assertTrue(commit.commit_intent(self.root, tx)["replayed"])
        self.check_cost(20)
        retry = "00000003"
        commit.resolve_check(self.root, retry, "roll-2", "1d20+2", "normal", 12, actor="pc-01",
                             reroll_origin=tx, resolution="r-1", check_type="paid-reroll")
        write_intent(self.fixture, retry, mechanic={
            "type": "paid-reroll", "actor": "pc-01", "resolution": "r-1", "origin_transaction": tx,
            "new_outcome_gp_effect": 0, "new_outcome_gp_reason": "Без дохода",
        })
        self.assertEqual(commit.commit_intent(self.root, retry)["save_revision"], 8)
        self.assertTrue(commit.commit_intent(self.root, retry)["replayed"])
        self.check_cost(10)
        self.assertEqual(validate(self.root)["save_revision"], 8)

    def test_new_roll_cannot_pay_another_actors_cost_or_authorize_an_acquisition(self):
        tx = "00000002"
        commit.resolve_check(self.root, tx, "roll-1", "1d20+2", "normal", 12, actor="pc-02")
        for change in (inventory("pc-01", "use", -1), inventory("pc-02", "acquire", 1)):
            with self.subTest(change=change):
                write_intent(self.fixture, tx, mechanic=change)
                with self.assertRaises(ValidationError):
                    commit.commit_intent(self.root, tx)
                self.assertFalse((self.root / "transactions" / tx / "manifest.json").exists())
                self.assertEqual(validate(self.root, check_transactions=False)["save_revision"], 6)


class PackageSourceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = test_release.ReleasePackagingTests.copy_runtime(self, Path(folder.name))
        self.output = Path(folder.name) / "output"

    def test_alternate_root_must_match_the_reviewed_distribution(self):
        for name in ("tools/v4_core.py", "trusted.py", "TRUSTED.json", "README.md"):
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                with self.assertRaisesRegex(RuntimeError, "distribution"):
                    build_release.create_release(self.root, self.output)
                self.assertFalse((self.output / build_release.ARCHIVE_NAME).exists())
                path.write_bytes(original)

    def test_changed_but_valid_new_template_is_not_distributed(self):
        path = self.root / "SAVE.md"
        path.write_bytes(path.read_bytes() + b"\n")
        self.assertEqual(validate(self.root)["workflow_stage"], "new")
        with self.assertRaisesRegex(RuntimeError, "template"):
            build_release.create_release(self.root, self.output)
        self.assertFalse((self.output / build_release.ARCHIVE_NAME).exists())

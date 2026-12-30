"""V4.2.2: inventory conservation, recorded audit fields and reward recipients."""

from __future__ import annotations

import unittest

from state_commit import check_mechanic, commit_intent, load_proposal, prepare, resolve_check
from state_render import build_candidate, render
from test_state_render import item_from_card, write_intent
from test_validate_runtime import (Fixture, NOW, add_events, change_character_and_save,
                                   effect_definition, inventory_event, item_card, item_truth_card,
                                   line, set_item_truth_registry, sha, transaction)
from v4_core import ValidationError


def operation(actor, action, change, peer=None):
    return {"actor": actor, "item": "item-0001", "op": action, "quantity_change": change, "peer": peer}


class Mechanics422Tests(unittest.TestCase):
    def setUp(self):
        self.new_game()

    def new_game(self):
        self.fixture = Fixture("playing", party=2, included=(1,))
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        self.tx = "00000001"

    def read(self, path="SAVE.md"):
        return (self.root / path).read_text(encoding="utf-8")

    def give(self, actor, card):
        path = f"characters/{actor}.md"
        old = self.read(path)
        new = old.replace("## Inventory\n\nnone", "## Inventory\n\n" + card)
        self.fixture.update(path, new)
        self.fixture.update("SAVE.md", self.read().replace(sha(old), sha(new)))

    def effect(self, trigger, actor, operations, owners=("pc-01",)):
        effect = effect_definition(trigger=trigger, frequency="repeatable")
        truth = item_truth_card(stackable=True, equippable=False, slot="none", category="consumable",
                                modifiers="none", effects=[effect])
        self.fixture.update("SAVE.md", set_item_truth_registry(self.read(), [truth]))
        self.card = item_card("item-0001", identification="unidentified", enchanted="unknown")
        for owner in owners:
            self.give(owner, self.card)
        return {"type": "item-effect", "actor": actor, "item": "item-0001", "effect": effect["id"],
                "trigger": trigger, "mode": "automatic", "outcome": "automatic", "modifier": None,
                "resolution": "none", "application": effect["automatic_effect"], "hint": effect["automatic_hint"],
                "inventory_operations": operations}

    def candidate(self, mechanic, actor):
        intent = {"expected_configuration_revision": 2, "expected_save_revision": 5, "reason": "Проверка",
                  "transition": {"kind": "test"}, "mechanic": mechanic,
                  "mutations": [{"op": "condition-add", "actor": actor, "condition": "Холод"}]}
        overlays, _ = build_candidate(self.root, self.root / "transactions" / self.tx, intent,
                                      self.read(), "playing", None, NOW)
        return {path: data.decode("utf-8") for path, data in overlays.items()}

    def revise(self, changes, actor, new):
        path = f"characters/{actor}.md"
        old = changes[path]
        self.assertNotEqual(old, new)
        changes["SAVE.md"] = changes["SAVE.md"].replace(sha(old), sha(new))
        changes[path] = new

    def test_overdraft_cannot_be_masked_by_later_acquisition(self):
        for triggered in (False, True):
            with self.subTest(triggered=triggered):
                operations = [operation("pc-01", "use", -1), operation("pc-01", "acquire", 1)]
                if triggered:
                    self.new_game()
                    mechanic = self.effect("use", "pc-01", operations)
                else:
                    self.give("pc-01", item_card("item-0001"))
                    mechanic = {"type": "inventory-change", "operations": operations}
                changes = self.candidate(mechanic, "pc-01")
                sheet = changes["characters/pc-01.md"]
                for op in operations:
                    event = inventory_event(self.tx, op["op"], op["item"], op["quantity_change"])
                    op["quantity_change"] *= 2
                    sheet = sheet.replace(event, inventory_event(self.tx, op["op"], op["item"], op["quantity_change"]))
                self.revise(changes, "pc-01", sheet)
                folder = transaction(self.fixture, self.tx, changes, "legacy", mechanic)
                with self.assertRaisesRegex(ValidationError, "negative"):
                    prepare(self.root, folder)

    def test_triggered_transfer_preserves_public_card(self):
        operations = [operation("pc-01", "transfer-out", -1, "pc-02"), operation("pc-02", "transfer-in", 1, "pc-01")]
        mechanic = self.effect("possess", "pc-02", operations)
        replacement = self.card.replace("Тестовый предмет", "Другая вещь")
        self.assertNotEqual(replacement, self.card)
        write_intent(self.fixture, self.tx, mechanic=mechanic, new_items=[item_from_card(replacement)],
                     mutations=[{"op": "condition-add", "actor": "pc-02", "condition": "Холод"}])
        with self.assertRaisesRegex(ValidationError, "Transferred item definition"):
            commit_intent(self.root, self.tx)

    def test_triggered_transfer_accepts_original_public_card(self):
        operations = [operation("pc-01", "transfer-out", -1, "pc-02"), operation("pc-02", "transfer-in", 1, "pc-01")]
        mechanic = self.effect("possess", "pc-02", operations)
        write_intent(self.fixture, self.tx, mechanic=mechanic,
                     mutations=[{"op": "condition-add", "actor": "pc-02", "condition": "Холод"}])
        commit_intent(self.root, self.tx)
        self.assertIn("### Item item-0001", self.read("characters/pc-02.md"))

    def test_second_actor_cannot_skip_their_own_trigger(self):
        operations = [operation(actor, "use", 0) for actor in ("pc-01", "pc-02")]
        mechanic = self.effect("use", "pc-01", operations, owners=("pc-01", "pc-02"))
        with self.assertRaisesRegex(ValidationError, "trigger"):
            self.candidate(mechanic, "pc-01")

    def test_special_currency_events_require_their_mechanic(self):
        for number, kind in enumerate(("origin-reversal", "reroll-fee", "reroll-outcome", "adventure-reward"), 1):
            with self.subTest(kind=kind):
                if number > 1:
                    self.new_game()
                tx = f"{number:08}"
                sheet = line(self.read("characters/pc-01.md"), "Character revision", "2")
                sheet = add_events(sheet, [(tx, kind, 30)], 50)
                changes = change_character_and_save(self.fixture, "pc-01", sheet)
                folder = transaction(self.fixture, tx, changes, "legacy")
                with self.assertRaisesRegex(ValidationError, "currency event"):
                    prepare(self.root, folder)

    def test_adventure_close_cannot_grant_rewards_to_outsider(self):
        mechanic = {"type": "adventure-close", "adventure_id": "0001", "result": "success"}
        changes = self.candidate(mechanic, "pc-02")
        sheet = add_events(changes["characters/pc-02.md"], [(self.tx, "adventure-reward", 15)], 35)
        self.revise(changes, "pc-02", sheet)
        folder = transaction(self.fixture, self.tx, changes, "legacy", mechanic)
        with self.assertRaisesRegex(ValidationError, "currency event"):
            prepare(self.root, folder)

    def test_adventure_close_cannot_add_markers_to_outsider(self):
        mechanic = {"type": "adventure-close", "adventure_id": "0001", "result": "success"}
        changes = self.candidate(mechanic, "pc-02")
        sheet = changes["characters/pc-02.md"].replace("## Features\n\nnone", "## Features\n\n- Reward marker ID: shield")
        self.revise(changes, "pc-02", sheet)
        folder = transaction(self.fixture, self.tx, changes, "legacy", mechanic)
        with self.assertRaisesRegex(ValidationError, "reward markers"):
            prepare(self.root, folder)

    def test_reroll_fee_cannot_be_duplicated_on_another_hero(self):
        resolve_check(self.root, self.tx, "roll-1", "1d20", "normal", 15, actor="pc-01", resolution="r-1")
        write_intent(self.fixture, self.tx)
        commit_intent(self.root, self.tx)
        tx = "00000002"
        resolve_check(self.root, tx, "roll-2", "1d20", "normal", 15, actor="pc-01", resolution="r-1",
                      reroll_origin=self.tx)
        mechanic = {"type": "paid-reroll", "actor": "pc-01", "origin_transaction": self.tx, "resolution": "r-1",
                    "new_outcome_gp_effect": 0, "new_outcome_gp_reason": "Без дохода"}
        write_intent(self.fixture, tx, mechanic=mechanic,
                     mutations=[{"op": "condition-add", "actor": "pc-02", "condition": "Холод"}])
        render(self.root, tx)
        folder = self.root / "transactions" / tx
        proposal = load_proposal(self.root, folder)
        changes = {path: (folder / "new" / path).read_text(encoding="utf-8") for path in proposal["targets"]}
        sheet = add_events(changes["characters/pc-02.md"], [(tx, "reroll-fee", -10)], 10)
        self.revise(changes, "pc-02", sheet)
        with self.assertRaisesRegex(ValidationError, "currency event"):
            check_mechanic(self.root, folder, proposal, {path: text.encode("utf-8") for path, text in changes.items()})
        commit_intent(self.root, tx)
        self.assertIn("- GP: 10\n", self.read("characters/pc-01.md"))
        self.assertIn("- GP: 20\n", self.read("characters/pc-02.md"))

    def test_no_dice_can_be_claimed_by_a_plain_transition(self):
        for fields in ({"roll": "roll-89", "paid-reroll": "used"}, {"raw": "17"},
                       {"expression": "1d20+2", "modifier": "+2", "total": 19}, {"total": 18}):
            with self.subTest(fields=fields):
                self.new_game()
                write_intent(self.fixture, self.tx, transition={"kind": "test", **fields})
                with self.assertRaisesRegex(ValidationError, "roll audit"):
                    commit_intent(self.root, self.tx)

    def test_none_roll_and_plain_legacy_text_still_allowed(self):
        write_intent(self.fixture, self.tx, transition={"kind": "test", "roll": "none"})
        commit_intent(self.root, self.tx)
        sheet = line(self.read("characters/pc-01.md"), "Character revision", "2")
        changes = change_character_and_save(self.fixture, "pc-01", add_events(sheet, [("00000002", "ordinary", 1)], 21))
        prepare(self.root, transaction(self.fixture, "00000002", changes, "legacy"))

    def test_extra_roll_fields_rejected_with_one_real_check(self):
        resolve_check(self.root, self.tx, "roll-1", "1d20", "normal", 15, actor="pc-01", resolution="r-1")
        write_intent(self.fixture, self.tx, transition={"kind": "test", "roll2-total": 99})
        with self.assertRaisesRegex(ValidationError, "roll audit"):
            commit_intent(self.root, self.tx)


if __name__ == "__main__":
    unittest.main()

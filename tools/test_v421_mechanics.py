"""Preflight all prospective rewards and restrict inventory changes to their subjects."""

from __future__ import annotations

import re
import unittest

from state_commit import apply_or_recover, prepare
from state_render import build_candidate
from test_state_render import item_from_card
from test_validate_runtime import (Fixture, NOW, acquire_unknown_item, effect_definition, item_card,
                                   item_truth_card, line, reward_item_card, set_item_truth_registry,
                                   sha, transaction)
from v4_core import ValidationError, validate


class Mechanics421Tests(unittest.TestCase):
    def fixture(self, stage="playing"):
        fixture = Fixture(stage, party=2, included=(1,))
        self.addCleanup(fixture.close)
        return fixture

    @staticmethod
    def text(fixture, relative="SAVE.md"):
        return (fixture.root / relative).read_text(encoding="utf-8")

    def change_sheet(self, fixture, update, actor="pc-01"):
        relative = f"characters/{actor}.md"
        before = self.text(fixture, relative)
        after = update(before)
        self.assertNotEqual(before, after)
        fixture.update(relative, after)
        fixture.update("SAVE.md", self.text(fixture).replace(sha(before), sha(after)))

    def grant(self, fixture, *, outcome="failure", gp=0, xp=0, items="none", markers="none",
              card=None, truth=None):
        relative = "adventures/0001.md"
        scenario = self.text(fixture, relative)
        approved = f"- Grant: {outcome} | pc-01 | gp={gp} | xp={xp} | items={items} | markers={markers}"
        scenario = re.sub(rf"(?m)^- Grant: {outcome} \| pc-01 .*$", approved, scenario)
        for title, value in (("Reward Items", card), ("Reward Item Truths", truth)):
            if value:
                scenario = scenario.replace(f"## {title}\n\nnone", f"## {title}\n\n{value}")
        fixture.update(relative, scenario)
        save = self.text(fixture)
        label = "Adventure candidate" if "- Adventure candidate: 0001" in save else "Active adventure"
        fixture.update("SAVE.md", line(save, f"{label} sha256", sha(scenario)))

    def test_milestone_xp_rejected_for_all_prospective_outcomes(self):
        for stage in ("await-final-settings", "playable"):
            for outcome in ("success", "failure", "abandon"):
                with self.subTest(stage=stage, outcome=outcome):
                    fixture = self.fixture(stage)
                    self.change_sheet(fixture, lambda sheet: line(sheet, "XP", "not-applicable"))
                    self.grant(fixture, outcome=outcome, xp=1)
                    with self.assertRaisesRegex(ValidationError, "XP"):
                        validate(fixture.root)

    def test_preflight_stack_definition_for_every_owner(self):
        for actor in ("pc-01", "pc-02"):
            with self.subTest(actor=actor):
                fixture = self.fixture("playable")
                card = item_card("potion").replace("Тестовый предмет", "Чужая настойка")
                self.change_sheet(fixture, lambda text: text.replace("## Inventory\n\nnone", "## Inventory\n\n" + card), actor)
                self.grant(fixture, items="potion:2", card=reward_item_card("potion"))
                with self.assertRaisesRegex(ValidationError, "stack|Item definition mismatch"):
                    validate(fixture.root)

    def test_overflow_and_duplicate_marker_rejected_before_activation(self):
        for case in ("gp", "xp", "items", "markers"):
            with self.subTest(case=case):
                fixture = self.fixture("await-final-settings")
                if case == "items":
                    card = item_card("potion", 1_000_000_000)
                    self.change_sheet(fixture, lambda t: t.replace("## Inventory\n\nnone", "## Inventory\n\n" + card))
                    self.grant(fixture, items="potion:1", card=reward_item_card("potion"))
                elif case == "markers":
                    self.change_sheet(fixture, lambda t: t.replace("## Features\n\nnone",
                                                                  "## Features\n\n- Reward marker ID: shield"))
                    self.grant(fixture, markers="shield")
                elif case == "xp":
                    self.change_sheet(fixture, lambda t: line(t, "XP", "1"))
                    self.grant(fixture, xp=1_000_000_000)
                else:
                    self.grant(fixture, gp=1_000_000_000)
                with self.assertRaises(ValidationError):
                    validate(fixture.root)

    def test_reward_cannot_redefine_unowned_item_truth(self):
        fixture = self.fixture("playable")
        original = item_truth_card()
        fixture.update("SAVE.md", set_item_truth_registry(self.text(fixture), [original]))
        self.grant(fixture, items="item-0001:1", card=reward_item_card(
            "item-0001", identification="unidentified", stackable=False, equippable=True, slot="ring",
            category="accessory", enchanted="unknown"), truth=original.replace("ac=+1", "ac=+2"))
        with self.assertRaisesRegex(ValidationError, "Item Truth"):
            validate(fixture.root)

    def test_alternative_outcomes_can_each_fill_same_stack_to_limit(self):
        fixture = self.fixture("playable")
        card = item_card("potion", 999_999_999)
        self.change_sheet(fixture, lambda t: t.replace("## Inventory\n\nnone", "## Inventory\n\n" + card))
        self.grant(fixture, items="potion:1", card=reward_item_card("potion"))
        self.grant(fixture, outcome="success", items="potion:1")
        self.assertEqual(validate(fixture.root)["workflow_stage"], "playable")

    def test_existing_game_checks_incompatible_actual_outcome(self):
        fixture = self.fixture()
        self.change_sheet(fixture, lambda sheet: line(sheet, "XP", "not-applicable"))
        self.grant(fixture, outcome="success", xp=5)
        self.assertEqual(validate(fixture.root)["workflow_stage"], "playing")
        with self.assertRaisesRegex(ValidationError, "Milestone"):
            folder = self.legacy(fixture, "close", alter=False)
            prepare(fixture.root, folder)

    def test_existing_game_opens_and_valid_outcome_still_closes(self):
        fixture = self.fixture()
        self.change_sheet(fixture, lambda sheet: line(sheet, "XP", "not-applicable"))
        self.grant(fixture, outcome="failure", xp=5)
        self.assertEqual(validate(fixture.root)["workflow_stage"], "playing")
        folder = self.legacy(fixture, "close", alter=False)
        prepare(fixture.root, folder)
        self.assertEqual(apply_or_recover(fixture.root, folder)["completed_adventures"], 1)

    def legacy(self, fixture, kind, *, alter=True, actor="pc-02", events_only=False):
        mutations = [{"op": "hp-delta", "actor": "pc-02", "value": -1}]
        extra = {}
        if kind == "close":
            mechanic = {"type": "adventure-close", "adventure_id": "0001", "result": "success"}
        elif kind == "inventory":
            extra = {"new_items": [item_from_card(item_card("potion"))]}
            mechanic = {"type": "inventory-change", "operations": [
                {"actor": "pc-01", "op": "acquire", "item": "potion", "quantity_change": 1, "peer": None}]}
        elif kind == "identify":
            acquire_unknown_item(fixture)
            mechanic = {"type": "item-identification", "mode": "automatic", "actor": "pc-01",
                        "item": "item-0001", "approach": "spell", "automatic_rule": "Ритуал опознания."}
        else:
            effect = effect_definition(trigger="scene-start")
            acquire_unknown_item(fixture, effects=[effect])
            mechanic = {"type": "item-effect", "actor": "pc-01", "item": "item-0001",
                        "effect": effect["id"], "trigger": "scene-start", "mode": "automatic",
                        "modifier": None, "outcome": "automatic", "resolution": "none",
                        "application": effect["automatic_effect"], "hint": effect["automatic_hint"],
                        "inventory_operations": []}
            mutations.append({"op": "condition-add", "actor": "pc-01", "condition": "Холод"})
        revision = validate(fixture.root)["save_revision"]
        tx = "00000002"
        intent = {"reason": "Проверка изменения листа", "expected_configuration_revision": 2,
                  "expected_save_revision": revision, "mutations": mutations, "transition": {"kind": kind},
                  "mechanic": mechanic, **extra}
        overlays, _ = build_candidate(fixture.root, fixture.root / "transactions" / tx, intent,
                                      self.text(fixture), "playing", None, NOW)
        changes = {key: value.decode("utf-8") for key, value in overlays.items()}
        if alter:
            relative = f"characters/{actor}.md"
            before = changes[relative]
            if events_only:
                event = "- Event: tx=00000002; op=acquire; item=extra; quantity-change=+1; peer=none"
                changed = before.replace("## Inventory Events\n\nnone", "## Inventory Events\n\n" + event)
            else:
                changed = before.replace("## Inventory\n\nnone", "## Inventory\n\n")
                changed = changed.replace("## Inventory\n\n", "## Inventory\n\n" + item_card("extra") + "\n\n")
            self.assertNotEqual(before, changed)
            changes[relative] = changed
            changes["SAVE.md"] = changes["SAVE.md"].replace(sha(before), sha(changed))
        return transaction(fixture, tx, changes, "legacy", mechanic)

    def test_unrelated_inventory_cannot_change_even_with_valid_roster_hashes(self):
        for kind in ("inventory", "identify", "effect", "close"):
            with self.subTest(kind=kind):
                fixture = self.fixture()
                folder = self.legacy(fixture, kind)
                before = self.text(fixture)
                with self.assertRaisesRegex(ValidationError, "Unrelated inventory"):
                    prepare(fixture.root, folder)
                self.assertFalse((folder / "manifest.json").exists())
                self.assertEqual(before, self.text(fixture))

    def test_unrelated_inventory_history_cannot_change_alone(self):
        fixture = self.fixture()
        folder = self.legacy(fixture, "inventory", events_only=True)
        with self.assertRaisesRegex(ValidationError, "Unrelated inventory"):
            prepare(fixture.root, folder)

    def test_scene_trigger_cannot_silently_add_items_to_actor(self):
        fixture = self.fixture()
        folder = self.legacy(fixture, "effect", actor="pc-01")
        with self.assertRaisesRegex(ValidationError, "curse status"):
            prepare(fixture.root, folder)

    def test_unrelated_non_inventory_change_remains_valid(self):
        fixture = self.fixture()
        folder = self.legacy(fixture, "inventory", alter=False)
        prepare(fixture.root, folder)
        apply_or_recover(fixture.root, folder)
        self.assertIn("11 / 12", self.text(fixture, "characters/pc-02.md"))


if __name__ == "__main__":
    unittest.main()

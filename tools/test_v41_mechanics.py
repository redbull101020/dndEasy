"""V4.1 lifecycle, reward, combat and inventory regression tests (05–08, 12)."""

from __future__ import annotations

import re
import unittest

from state_commit import apply_or_recover, commit_intent, prepare, save_sections
from test_state_render import item_from_card, truth_from_card, write_intent
from test_validate_runtime import (
    Fixture, acquire_unknown_item, change_character_and_save, effect_definition, effect_event,
    equip_hidden_curse, item_card, item_truth_card, line, reward_item_card, set_item_effect_ledger, sha, transaction,
)
from v4_core import ValidationError, validate


class MechanicsTests(unittest.TestCase):
    def campaign(self, stage="playing", **kwargs):
        fixture = Fixture(stage, **kwargs)
        self.addCleanup(fixture.close)
        return fixture

    @staticmethod
    def text(fixture, path="SAVE.md"):
        return (fixture.root / path).read_text(encoding="utf-8")

    def commit(self, fixture, index, **intent):
        identifier = f"{index:08d}"
        write_intent(fixture, identifier, **intent)
        commit_intent(fixture.root, identifier)
        return validate(fixture.root)

    def close_adventure(self, fixture, index, adventure="0001"):
        return self.commit(fixture, index, mechanic={
            "type": "adventure-close", "adventure_id": adventure, "result": "success",
        })

    def activate_second(self, fixture, index, participants):
        revision = validate(fixture.root)["save_revision"]
        adventure = fixture.adventure(2, participants, revision)
        save = line(self.text(fixture), "Save revision", str(revision + 1))
        candidate = line(line(save, "Adventure candidate", "0002"), "Adventure candidate sha256", sha(adventure))
        folder = transaction(fixture, f"{index:08d}", {"adventures/0002.md": adventure, "SAVE.md": candidate},
                             "approve second adventure")
        prepare(fixture.root, folder)
        apply_or_recover(fixture.root, folder)
        save = line(line(save, "Workflow stage", "playable"), "Save revision", str(revision + 2))
        activated = line(line(save, "Active adventure", "0002"), "Active adventure sha256", sha(adventure))
        folder = transaction(fixture, f"{index + 1:08d}", {"SAVE.md": activated}, "activate second adventure")
        prepare(fixture.root, folder)
        apply_or_recover(fixture.root, folder)
        self.assertEqual(validate(fixture.root)["active_adventure"], "0002")

    @staticmethod
    def combat_setup():
        return [{"op": "active-combat-set", "field": field, "value": value}
                for field, value in (("Status", "active"), ("Round", "1"), ("Turn", "pc-01"),
                                     ("Initiative", "pc-01=14"), ("Participants", "pc-01"))]

    def test_first_action_combat_end_and_second_adventure(self):
        fixture = self.campaign("playable")
        result = self.commit(fixture, 1, mutations=self.combat_setup())
        self.assertEqual(result["workflow_stage"], "playing")
        self.assertIn("- Initiative: pc-01=14", self.text(fixture))
        self.commit(fixture, 2, mutations=[{"op": "combat-end"}])
        self.assertEqual(save_sections((fixture.root / "SAVE.md").read_bytes())["Active Combat"],
                         "- Status: inactive")
        self.assertEqual(self.close_adventure(fixture, 3)["completed_adventures"], 1)
        self.activate_second(fixture, 4, (1,))
        result = self.commit(fixture, 6, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        self.assertEqual(result["workflow_stage"], "playing")
        self.assertEqual(self.close_adventure(fixture, 7, "0002")["completed_adventures"], 2)

    def test_setting_inactive_clears_old_combat_fields(self):
        fixture = self.campaign()
        self.commit(fixture, 1, mutations=self.combat_setup())
        self.commit(fixture, 2, mutations=[{"op": "active-combat-set", "field": "Status", "value": "inactive"}])
        self.assertNotIn("- Round: 1", self.text(fixture))
        self.assertEqual(self.close_adventure(fixture, 3)["workflow_stage"], "between-adventures")

    def test_zero_hp_requires_explicit_death_and_grant_survives_replacement(self):
        fixture = self.campaign()
        path = "characters/pc-01.md"
        self.commit(fixture, 1, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -12}])
        self.assertIn("- Character status: ready", self.text(fixture, path))
        self.commit(fixture, 2, mutations=[{"op": "character-death", "actor": "pc-01"}])
        self.assertIn("- Character status: dead", self.text(fixture, path))
        self.assertEqual(validate(fixture.root, turn=True)["status"], "PASS")
        self.close_adventure(fixture, 3)
        dead = self.text(fixture, path)
        self.assertIn("- Award: adventure=0001; result=success; gp=10", dead)
        self.assertIn("- GP: 30", dead)
        # Replacing the active party never drops the previous sheet or alters its award.
        retired = line(line(dead, "Character status", "retired"), "Character revision", "5")
        replacement = fixture.character(2)
        changes = change_character_and_save(fixture, "pc-01", retired, transition="new party")
        save = line(changes["SAVE.md"], "Player characters", "pc-02")
        changes["SAVE.md"] = save.replace(sha(retired), sha(retired) +
                                            f"\n- Character: pc-02 | revision: 1 | sha256: {sha(replacement)}")
        changes["characters/pc-02.md"] = replacement
        folder = transaction(fixture, "00000004", changes, "replace hero")
        prepare(fixture.root, folder)
        apply_or_recover(fixture.root, folder)
        self.activate_second(fixture, 5, (2,))
        self.assertIn("- Award: adventure=0001", self.text(fixture, path))
        self.assertEqual(validate(fixture.root)["character_count"], 2)

    def test_death_requires_zero_hp(self):
        fixture = self.campaign()
        before = self.text(fixture)
        with self.assertRaisesRegex(ValidationError, "zero HP"):
            self.commit(fixture, 1, mutations=[{"op": "character-death", "actor": "pc-01"}])
        self.assertEqual(self.text(fixture), before)

    def test_dead_hero_cannot_start_another_adventure_without_replacement(self):
        fixture = self.campaign("next-candidate")
        current = self.text(fixture, "characters/pc-01.md")
        dead = line(line(current, "HP (current / max)", "0 / 12"), "Character status", "dead")
        fixture.update("characters/pc-01.md", dead)
        fixture.update("SAVE.md", self.text(fixture).replace(sha(current), sha(dead)))
        with self.assertRaisesRegex(ValidationError, "ineligible status"):
            validate(fixture.root)

    def test_retired_history_does_not_reduce_twelve_player_capacity(self):
        fixture = self.campaign("playable", party=12)
        retired = line(fixture.character(13), "Character status", "retired")
        fixture.update("characters/pc-13.md", retired)
        save = self.text(fixture).replace("## Player Characters\n\n", "## Player Characters\n\n" +
                                           f"- Character: pc-13 | revision: 1 | sha256: {sha(retired)}\n")
        fixture.update("SAVE.md", save)
        self.assertEqual(validate(fixture.root)["character_count"], 13)

    def sword_rewards(self, fixture, assignments):
        scenario = self.text(fixture, "adventures/0001.md")
        for outcome, actor in assignments:
            scenario = re.sub(rf"(?m)^(- Grant: {outcome} \| {actor} \| .*?)items=none",
                              r"\1items=sword:1", scenario)
        card = reward_item_card("sword", stackable=False, equippable=True, slot="main-hand", category="weapon")
        scenario = scenario.replace("## Reward Items\n\nnone", "## Reward Items\n\n" + card)
        fixture.update("adventures/0001.md", scenario)
        save = self.text(fixture)
        label = "Adventure candidate" if "- Adventure candidate: 0001" in save else "Active adventure"
        fixture.update("SAVE.md", line(save, f"{label} sha256", sha(scenario)))

    def test_unique_grants_are_validated_per_outcome(self):
        for stage in ("await-final-settings", "playable", "playing"):
            with self.subTest(stage=stage):
                fixture = self.campaign(stage, party=2, included=(1, 2))
                self.sword_rewards(fixture, [("failure", "pc-01"), ("failure", "pc-02")])
                with self.assertRaisesRegex(ValidationError, "already owned or allocated"):
                    validate(fixture.root)
        fixture = self.campaign(party=2, included=(1, 2))
        self.sword_rewards(fixture, [("success", "pc-01"), ("failure", "pc-02")])
        self.close_adventure(fixture, 1)
        self.assertIn("- Item ID: sword", self.text(fixture, "characters/pc-01.md"))
        self.assertNotIn("- Item ID: sword", self.text(fixture, "characters/pc-02.md"))

    def test_unique_grant_checks_existing_owner_outside_participants(self):
        fixture = self.campaign("playable", party=2, included=(1,))
        self.sword_rewards(fixture, [("abandon", "pc-01")])
        owner = self.text(fixture, "characters/pc-02.md")
        card = item_card("sword", stackable=False, equippable=True, slot="main-hand", category="weapon")
        updated = owner.replace("## Inventory\n\nnone", "## Inventory\n\n" + card)
        fixture.update("characters/pc-02.md", updated)
        fixture.update("SAVE.md", self.text(fixture).replace(sha(owner), sha(updated)))
        with self.assertRaisesRegex(ValidationError, "already owned or allocated"):
            validate(fixture.root)

    @staticmethod
    def identify():
        return {"type": "item-identification", "mode": "automatic", "actor": "pc-01", "item": "item-0001",
                "approach": "spell", "automatic_rule": "Свойства раскрыты заклинанием."}

    @staticmethod
    def remove_curse():
        return {"type": "item-curse-removal", "mode": "automatic", "actor": "pc-01", "item": "item-0001",
                "outcome": "success", "approach": "cleansing-rite",
                "automatic_rule": "Обряд очищения снимает проклятие."}

    @staticmethod
    def inventory(action, actor="pc-01"):
        return {"type": "inventory-change", "operations": [
            {"actor": actor, "op": action, "item": "item-0001", "quantity_change": 0, "peer": None},
        ]}

    def test_identify_before_or_after_removal_and_reequip_once(self):
        for scope, expected in (("actor", "latent"), ("item", "removed")):
            for identify_first in (False, True):
                with self.subTest(scope=scope, identify_first=identify_first):
                    fixture = self.campaign()
                    equip_hidden_curse(fixture, removal_scope=scope)
                    steps = [self.identify(), self.remove_curse()]
                    if not identify_first:
                        steps.reverse()
                    self.commit(fixture, 3, mechanic=steps[0])
                    self.commit(fixture, 4, mechanic=steps[1])
                    sheet = self.text(fixture, "characters/pc-01.md")
                    self.assertIn("- Curse status: " + expected, sheet)
                    self.assertIn("- Equipped: item-0001 | slot: ring", sheet)
                    self.commit(fixture, 5, mechanic=self.inventory("unequip"))
                    self.commit(fixture, 6, mechanic=self.inventory("equip"))
                    self.assertEqual(self.text(fixture).count("op=trigger;"), 1)
                    self.assertIn("- AC: 13", self.text(fixture, "characters/pc-01.md"))

    def test_identified_activation_and_reject_unrelated_inventory_on_removal(self):
        fixture = self.campaign()
        effect = effect_definition(activates_curse=True)
        acquire_unknown_item(fixture, cursed="yes", binding="equipped", removal_mode="automatic",
                             removal_rule=self.remove_curse()["automatic_rule"], removal_scope="actor",
                             effects=[effect])
        self.commit(fixture, 2, mechanic=self.identify())
        self.commit(fixture, 3, mechanic={
            "type": "item-effect", "actor": "pc-01", "item": "item-0001", "effect": effect["id"],
            "trigger": "equip", "mode": "automatic", "modifier": None, "outcome": "automatic",
            "resolution": "none", "application": effect["automatic_effect"], "hint": effect["automatic_hint"],
            "inventory_operations": self.inventory("equip")["operations"],
        }, mutations=[{"op": "condition-add", "actor": "pc-01", "condition": "Ледяная дрожь"}])
        text = self.text(fixture, "characters/pc-01.md")
        self.assertIn("- Curse status: active", text)
        altered = line(line(text, "Character revision", "5"), "Curse status", "latent")
        altered = altered.replace("## Inventory Events\n", item_card("extra") + "\n\n## Inventory Events\n")
        changes = change_character_and_save(fixture, "pc-01", altered, transition=(
            "actor=pc-01; item=item-0001; curse-removal=success; mode=automatic; automatic=cleansing-rite"))
        changes["SAVE.md"] = set_item_effect_ledger(changes["SAVE.md"], [
            effect_event("00000003", "trigger", "pc-01", "item-0001", "effect-01", "equip", "automatic"),
            effect_event("00000003", "activate", "pc-01", "item-0001", "effect-01", "equip", "active"),
            effect_event("00000004", "end", "pc-01", "item-0001", "curse", "rule", "ended"),
        ])
        folder = transaction(fixture, "00000004", changes, "invalid extra item", self.remove_curse())
        with self.assertRaisesRegex(ValidationError, "projected curse status"):
            prepare(fixture.root, folder)
        self.assertEqual(self.text(fixture, "characters/pc-01.md"), text)

    def test_global_cleansing_reprojects_all_owners_of_identified_stack(self):
        fixture = self.campaign(party=2, included=(1, 2))
        effect = effect_definition(trigger="use", frequency="once-per-actor", activates_curse=True)
        card = item_from_card(item_card("item-0001", identification="unidentified", enchanted="unknown"))
        truth = truth_from_card(item_truth_card(
            stackable=True, equippable=False, slot="none", category="consumable", modifiers="none",
            cursed="yes", binding="possessed", removal_mode="automatic", removal_scope="item",
            removal_rule=self.remove_curse()["automatic_rule"], effects=[effect]))
        self.commit(fixture, 1, mechanic={"type": "inventory-change", "operations": [
            {"actor": "pc-01", "op": "acquire", "item": "item-0001", "quantity_change": 2, "peer": None},
        ]}, new_items=[card], item_truths=[truth])
        self.commit(fixture, 2, mechanic={"type": "inventory-change", "operations": [
            {"actor": "pc-01", "op": "transfer-out", "item": "item-0001", "quantity_change": -1, "peer": "pc-02"},
            {"actor": "pc-02", "op": "transfer-in", "item": "item-0001", "quantity_change": 1, "peer": "pc-01"},
        ]})
        self.commit(fixture, 3, mechanic=self.identify())
        self.commit(fixture, 4, mechanic={
            "type": "item-effect", "actor": "pc-01", "item": "item-0001", "effect": effect["id"],
            "trigger": "use", "mode": "automatic", "modifier": None, "outcome": "automatic",
            "resolution": "none", "application": effect["automatic_effect"], "hint": effect["automatic_hint"],
            "inventory_operations": self.inventory("use")["operations"],
        }, mutations=[{"op": "condition-add", "actor": "pc-01", "condition": "Ледяная дрожь"}])
        self.assertIn("- Curse status: active", self.text(fixture, "characters/pc-01.md"))
        self.assertIn("- Curse status: latent", self.text(fixture, "characters/pc-02.md"))
        self.commit(fixture, 5, mechanic=self.remove_curse())
        for actor in ("pc-01", "pc-02"):
            sheet = self.text(fixture, f"characters/{actor}.md")
            self.assertIn("- Curse status: removed", sheet)
            self.assertIn("- Quantity: 1", sheet)
        self.assertEqual(self.text(fixture).count("op=cleanse;"), 1)

    def test_once_per_actor_stays_available_to_next_owner(self):
        fixture = self.campaign(party=2, included=(1, 2))
        effect = effect_definition(frequency="once-per-actor")
        acquire_unknown_item(fixture, effects=[effect])
        self.commit(fixture, 2, mechanic={
            "type": "item-effect", "actor": "pc-01", "item": "item-0001", "effect": effect["id"],
            "trigger": "equip", "mode": "automatic", "modifier": None, "outcome": "automatic",
            "resolution": "none", "application": effect["automatic_effect"], "hint": effect["automatic_hint"],
            "inventory_operations": self.inventory("equip")["operations"],
        }, mutations=[{"op": "condition-add", "actor": "pc-01", "condition": "Ледяная дрожь"}])
        self.commit(fixture, 3, mechanic=self.inventory("unequip"))
        self.commit(fixture, 4, mechanic=self.inventory("equip"))
        self.commit(fixture, 5, mechanic={"type": "inventory-change", "operations": [
            *self.inventory("unequip")["operations"],
            {"actor": "pc-01", "op": "transfer-out", "item": "item-0001", "quantity_change": -1, "peer": "pc-02"},
            {"actor": "pc-02", "op": "transfer-in", "item": "item-0001", "quantity_change": 1, "peer": "pc-01"},
        ]})
        with self.assertRaisesRegex(ValidationError, "requires item-effect"):
            self.commit(fixture, 6, mechanic=self.inventory("equip", "pc-02"))
        self.assertEqual(self.text(fixture).count("op=trigger;"), 1)


if __name__ == "__main__":
    unittest.main()

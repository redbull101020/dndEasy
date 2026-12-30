"""A character workshop takes approved inputs, never a hand-built roster or history."""
import unittest

from runtime_model import ValidationError
from test_validate_runtime import (Fixture, NOW, PYTEST_ID, item_card, item_truth_card,
                                   line, set_item_truth_registry, sha)
from v4_core import validate
from workshop_character import build_character
from workshop_render import preview, submit


def hero_fields(name="Астра") -> dict[str, str]:
    return {
        "Name": name, "Controller": "Игрок", "Ancestry/species": "Человек", "Background": "Солдат",
        "Class and level": "Воин 1", "Public goal": "Найти пропавшую экспедицию.",
        "Secret goal": "none", "Secret goal visibility": "none",
        "Base Strength": "16", "Base Dexterity": "14", "Base Constitution": "10",
        "Base Intelligence": "12", "Base Wisdom": "13", "Base Charisma": "8",
        "Base AC": "12", "Base initiative modifier": "+2", "Base speed": "30",
        "Rules max HP": "10", "Proficiency bonus": "2", "Passive Perception": "11",
        "Hit Dice (current / max)": "1 / 1d10", "Opening GP": "20",
    }


class CharacterWorkshopTests(unittest.TestCase):
    def setUp(self):
        fixture = Fixture("await-characters")
        self.addCleanup(fixture.close)
        self.root = fixture.root

    def sheet(self, *, actor="pc-01", level=1, fields=None, sections=None):
        return build_character(self.root, actor, PYTEST_ID, NOW, level,
                               hero_fields() if fields is None else fields,
                               {} if sections is None else sections)

    def test_approved_inputs_produce_valid_full_sheet_without_writes(self):
        fields = {**hero_fields(), "Languages": "Общий", "Combat options": r"Защита \1"}
        sections = {"Resources": "- Выносливость: 1 / 1", "Currency": "- CP: 2\n- SP: 12",
                    "Relationships": "Доверяет дозорным."}
        sheet = self.sheet(fields=fields, sections=sections)
        self.assertEqual(self.sheet(fields=fields, sections=sections), sheet)
        self.assertFalse((self.root / "characters/pc-01.md").exists())
        for expected in ("# Character pc-01", "- Character revision: 1", "- Character status: ready",
                         "- Player character HP bonus: 2", "- Base max HP: 12", "- HP (current / max): 12 / 12",
                         "- Strength: 16", "- AC: 12", "- Initiative modifier: +2", "- Speed: 30",
                         "- GP: 20", "- Opening GP: 20", "- SP: 12", "- PP: 0", "- Event history: none",
                         r"- Combat options: Защита \1", "- Languages: Общий", sections["Relationships"]):
            self.assertIn(expected, sheet.splitlines())
        self.assertNotIn("not-set", sheet)
        save = (self.root / "SAVE.md").read_text(encoding="utf-8")
        candidate = line(line(save, "Workflow stage", "await-story"), "Save revision", "3")
        candidate = line(candidate, "Player characters", "pc-01")
        candidate = candidate.replace("## Player Characters\n\nnone",
                                      f"## Player Characters\n\n- Character: pc-01 | revision: 1 | sha256: {sha(sheet)}")
        state = validate(self.root, overrides={"characters/pc-01.md": sheet.encode(), "SAVE.md": candidate.encode()})
        self.assertEqual((state["workflow_stage"], state["character_count"]), ("await-story", 1))
        self.assertEqual(validate(self.root)["character_count"], 0)

    def test_replacement_uses_approved_level_and_sums_equipment_before_filling_hp(self):
        fields = {**hero_fields("Борис"), "Class and level": "Воин 3", "Rules max HP": "22",
                  "Hit Dice (current / max)": "3 / 3d10", "Base initiative modifier": "-1"}
        inventory = item_card("ring", stackable=False, equippable=True, slot="ring", category="accessory",
                              modifiers="strength=+1,ac=+2,initiative=-1,speed=+5,max-hp=+4")
        inventory += "\n\n" + item_card("shield", stackable=False, equippable=True, slot="off-hand",
                                       category="armor", modifiers="ac=+1,max-hp=-1")
        sections = {"Inventory": inventory,
                    "Equipment": "- Equipped: ring | slot: ring\n- Equipped: shield | slot: off-hand"}
        with self.assertRaisesRegex(ValidationError, "starting level"):
            self.sheet(fields=fields, sections=sections)
        sheet = self.sheet(actor="pc-03", level=None, fields=fields, sections=sections)
        for expected in ("# Character pc-03", "- Character ID: pc-03", "- Name: Борис", "- Base max HP: 28",
                         "- Player character HP bonus: 6", "- HP (current / max): 31 / 31", "- Strength: 17",
                         "- AC: 15", "- Speed: 35", "- Initiative modifier: -2"):
            self.assertIn(expected, sheet.splitlines())

    def test_import_keeps_missing_hp_after_equipment_and_replay(self):
        fields = {**hero_fields(), "Imported HP (current / max)": "7 / 12", "Temporary HP": "3"}
        inventory = item_card("ring", stackable=False, equippable=True, slot="ring", category="accessory",
                              modifiers="max-hp=+4")
        hero = {"actor": "pc-01", "fields": fields,
                "sections": {"Inventory": inventory, "Equipment": "- Equipped: ring | slot: ring"}}
        request = {"schema_version": 1, "reason": "Перенос развития",
                   "expected_configuration_revision": 1, "expected_save_revision": 2,
                   "transition": {"kind": "characters-approve"},
                   "mutations": [{"op": "characters-approve", "approved": False, "heroes": [hero]}]}
        path = self.root / "characters/pc-01.md"
        self.assertEqual(preview(self.root, request)["workflow_stage"], "await-story")
        self.assertFalse(path.exists())
        request["mutations"][0]["approved"] = True
        submit(self.root, "00000003", request)
        sheet = path.read_text("utf-8")
        self.assertIn("- HP (current / max): 11 / 16\n", sheet)
        self.assertIn("- Temporary HP: 3\n", sheet)
        self.assertNotIn("Imported HP", sheet)
        self.assertEqual(fields["Imported HP (current / max)"], "7 / 12")
        self.assertTrue(submit(self.root, "00000003", request)["replayed"])
        self.assertEqual(path.read_text("utf-8"), sheet)
        self.assertEqual(validate(self.root)["save_revision"], 3)

    def test_import_rejects_invalid_or_unrepresentable_missing_hp(self):
        sections = {"Inventory": item_card("ring", stackable=False, equippable=True, slot="ring",
                                           category="accessory", modifiers="max-hp=-3"),
                    "Equipment": "- Equipped: ring | slot: ring"}
        for raw in ("-1 / 9", "0 / 0", "10 / 9", "0 / 10", "09 / 9", "9/9", "0 / " + "9" * 5000):
            with self.subTest(raw=raw[:20]), self.assertRaises(ValidationError):
                self.sheet(fields={**hero_fields(), "Imported HP (current / max)": raw}, sections=sections)
        sheet = self.sheet(fields={**hero_fields(), "Imported HP (current / max)": "0 / 9"}, sections=sections)
        self.assertIn("- HP (current / max): 0 / 9\n", sheet)
        self.assertIn("- Character status: ready\n", sheet)

    def test_hidden_modifiers_use_only_registered_truth(self):
        masked = item_card("item-0001", stackable=False, equippable=True, slot="ring", category="accessory",
                           identification="unidentified", enchanted="unknown")
        sections = {"Inventory": masked, "Equipment": "- Equipped: item-0001 | slot: ring"}
        with self.assertRaisesRegex(ValidationError, "Item Truth"):
            self.sheet(sections=sections)
        save = self.root / "SAVE.md"
        truth = item_truth_card(modifiers="ac=+1,max-hp=+2")
        save.write_bytes(set_item_truth_registry(save.read_text(encoding="utf-8"), [truth]).encode())
        sheet = self.sheet(sections=sections)
        self.assertIn("- AC: 13\n", sheet)
        self.assertIn("- HP (current / max): 14 / 14\n", sheet)
        self.assertIn("- Modifiers: hidden\n", sheet)
        self.assertNotIn("ac=+1,max-hp=+2", sheet)

    def test_template_fields_sections_and_history_cannot_be_injected(self):
        for extra in ({"Character revision": "4"}, {"Campaign ID": PYTEST_ID}, {"Character status": "dead"},
                      {"HP (current / max)": "1 / 12"}, {"Player character HP bonus": "99"}, {"Strength": "16"},
                      {"Name": "Лея\n## Awards"}, {"Name": "Лея\u2028- Event: текст"}, {"Unknown": "x"},
                      {"Base speed": "01"}, {"Class and level": "Воин 21"}, {"Rules max HP": True}):
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                self.sheet(fields={**hero_fields(), **extra})
        for body in ({"Awards": "none"}, {"Inventory Events": "none"}, {"Currency Events": "none"},
                     {"Metadata": "none"}, {"Features": "- Reward marker ID: test"},
                     {"Resources": "- Imported HP (current / max): 1 / 12"},
                     {"Resources": "Сила\n## Inventory\n\nnone"}, {"Relationships": "- Event: подмена"},
                     {"Currency": "- GP: 1"}, {"Currency": "- GP: 20\n- GP: 20"}, {"Features": "- GP: 500"},
                     {"Inventory": item_card("arrow") + "\n### Item Truth Registry"},
                     {"Equipment": "- Equipped: ghost | slot: ring"}, {"Resources": "- HP (current / max): 9 / 9"}):
            with self.subTest(body=body), self.assertRaises(ValidationError):
                self.sheet(sections=body)
        with self.assertRaisesRegex(ValidationError, "Opening GP"):
            self.sheet(fields={key: value for key, value in hero_fields().items() if key != "Opening GP"})
        with self.assertRaises(ValidationError):
            self.sheet(actor="../pc-02")

    def test_modified_workshop_template_is_not_used(self):
        template = self.root / "workshops/CHARACTER_TEMPLATE.md"
        template.write_bytes(template.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValidationError, "fingerprint"):
            self.sheet()

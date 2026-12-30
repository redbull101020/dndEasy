"""Advancement is one approved transition, never a second adventure reward."""
import json
from pathlib import Path
import unittest

from runtime_model import ValidationError
from state_commit import apply_or_recover, prepare
from state_render import character_sections
from test_v43_recovery import interrupt_before_replace
from test_v432_workshops import adventure, hero, intent
from test_validate_runtime import Fixture, item_card, item_truth_card, line, set_item_truth_registry, sha, transaction
from turn_context import build_context
from v4_core import validate
from workshop_render import build, preview, submit


OP = "character-level-up"
TX = "00000007"
SHEET = "characters/pc-01.md"


class LevelUpTests(unittest.TestCase):
    def start(self, stage="between-adventures", **kwargs):
        self.fixture = Fixture(stage, **kwargs)
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root

    def read(self, path):
        return (self.root / path).read_text("utf-8")

    def tree(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None for p in self.root.rglob("*")}

    def revise_fixture(self, fields, equipment=None, truth=None):
        old = text = self.read(SHEET)
        for key, value in fields.items():
            text = line(text, key, value)
        if equipment:
            text = text.replace("## Inventory\n\nnone", "## Inventory\n\n" + equipment)
            text = text.replace("## Equipment\n\nnone", "## Equipment\n\n- Equipped: item-0001 | slot: ring")
        save = self.read("SAVE.md").replace(sha(old), sha(text))
        if truth:
            save = set_item_truth_registry(save, [truth])
        self.fixture.update(SHEET, text)
        self.fixture.update("SAVE.md", save)
        validate(self.root)

    def request(self, approved=True, **kwargs):
        return intent(validate(self.root), OP, {"actor": "pc-01", "target_level": 2, "rules_max_hp": 16,
                                                 **kwargs}, approved)

    def test_wounded_hero_preview_commit_replay_and_next_adventure(self):
        self.start(party=2, included=(1, 2))
        self.revise_fixture({"HP (current / max)": "7 / 12", "Temporary HP": "3",
                             "Hit Dice (current / max)": "0 / 1d6", "XP": "not-applicable"})
        draft = self.request(False, fields={"Skills": "История, магия"}, new_features=["Ночное зрение"])
        old = self.tree()
        plan = preview(self.root, draft)
        self.assertEqual(plan["targets"], ["SAVE.md", SHEET])
        change = plan["level_up"]
        self.assertEqual(change["before"]["player_hp_bonus"], 2)
        self.assertEqual(change["after"], {
            "level": 2, "character_revision": 3, "rules_max_hp": 16, "player_hp_bonus": 4,
            "base_max_hp": 20, "current_hp": 15, "max_hp": 20, "missing_hp": 5,
            "hit_dice": "1 / 2d6", "proficiency_bonus": 2,
        })
        self.assertEqual(change["fields"]["Skills"]["after"], "История, магия")
        with self.assertRaisesRegex(ValidationError, "approval"):
            submit(self.root, TX, draft)
        self.assertEqual(self.tree(), old)
        draft["mutations"][0]["approved"] = True
        before = character_sections(self.read(SHEET), "pc-01")
        result = submit(self.root, TX, draft)
        self.assertEqual((result["workflow_stage"], result["save_revision"], result["scope"]),
                         ("between-adventures", 7, "full"))
        self.assertFalse(result["replayed"])
        sheet = self.read(SHEET)
        after = character_sections(sheet, "pc-01")
        for section in ("Awards", "Currency", "Currency Events", "Equipment", "Inventory", "Inventory Events"):
            self.assertEqual(after[section], before[section])
        for field in ("Class and level: Wizard 2", "HP (current / max): 15 / 20", "XP: not-applicable",
                      "Temporary HP: 3", "Feature: Ночное зрение", "Skills: История, магия"):
            self.assertIn("- " + field, sheet.splitlines())
        self.assertIn("revision: 3 | sha256: " + sha(sheet), self.read("SAVE.md"))
        self.assertEqual(old[Path("characters/pc-02.md")], (self.root / "characters/pc-02.md").read_bytes())
        self.assertEqual(build_context(self.root, "bootstrap")["save_revision"], 7)
        fresh = validate(self.root)
        second = intent(fresh, "adventure-approve", adventure("pc-01", "pc-02"))
        submit(self.root, "00000008", second)
        self.assertIn("Participant levels at draft: pc-01=2, pc-02=1", self.read("adventures/0002.md"))
        unchanged = self.tree()
        receipt = submit(self.root, TX, draft)
        self.assertTrue(receipt["replayed"])
        self.assertEqual((receipt["save_revision"], receipt["current_save_revision"]), (7, 8))
        with self.assertRaisesRegex(ValidationError, "Stale"):
            submit(self.root, "00000009", draft)
        self.assertEqual(self.tree(), unchanged)

    def test_hidden_equipment_is_included_once_and_not_exposed(self):
        self.start()
        ring = item_card("item-0001", stackable=False, equippable=True, slot="ring", category="accessory",
                         identification="unidentified", enchanted="unknown")
        truth = item_truth_card(modifiers="strength=+1,max-hp=+4")
        self.revise_fixture({"HP (current / max)": "11 / 16", "Strength": "9"}, ring, truth)
        request = self.request(fields={"Base Strength": "10"})
        plan = preview(self.root, request)
        self.assertNotIn("item-0001", json.dumps(plan))
        self.assertNotIn("max-hp=+4", json.dumps(plan))
        after = plan["level_up"]["after"]
        self.assertEqual((after["current_hp"], after["max_hp"], after["missing_hp"]), (19, 24, 5))
        submit(self.root, TX, request)
        for label in ("HP (current / max): 19 / 24", "Strength: 11", "Modifiers: hidden"):
            self.assertIn("- " + label, self.read(SHEET).splitlines())

    def test_negative_equipment_does_not_heal_to_full(self):
        self.start()
        ring = item_card("item-0001", stackable=False, equippable=True, slot="ring", category="accessory",
                         modifiers="max-hp=-3")
        self.revise_fixture({"HP (current / max)": "2 / 9"}, ring)
        submit(self.root, TX, self.request())
        self.assertIn("- HP (current / max): 10 / 17", self.read(SHEET))

    def test_transferred_hero_keeps_wounds_through_replacement_and_level_up(self):
        self.start()
        incoming = hero("pc-02", "Вера")
        incoming["fields"]["Imported HP (current / max)"] = "3 / 10"
        replacement = intent(validate(self.root), "character-replace", {"retire": "pc-01", "hero": incoming})
        submit(self.root, TX, replacement)
        sheet = "characters/pc-02.md"
        self.assertIn("- HP (current / max): 5 / 12\n", self.read(sheet))
        request = self.request(actor="pc-02")
        change = preview(self.root, request)["level_up"]
        self.assertEqual((change["before"]["missing_hp"], change["after"]["missing_hp"]), (7, 7))
        submit(self.root, "00000008", request)
        self.assertIn("- HP (current / max): 13 / 20\n", self.read(sheet))

    def test_unsupported_actor_stage_status_and_pending_candidate(self):
        for stage in ("new", "playing", "playable", "next-candidate", "complete"):
            with self.subTest(stage=stage):
                self.start(stage)
                old = self.tree()
                with self.assertRaises(ValidationError):
                    submit(self.root, TX, self.request())
                self.assertEqual(self.tree(), old)
        for status in ("dead", "retired"):
            self.start()
            if status == "retired":
                self.fixture.update("SAVE.md", line(self.read("SAVE.md"), "Player characters", "none"))
            self.revise_fixture({"Character status": status, "HP (current / max)": "0 / 12"})
            with self.assertRaisesRegex(ValidationError, "ready"):
                submit(self.root, TX, self.request())
        self.start()
        self.fixture.update("SAVE.md", line(self.read("SAVE.md"), "Campaign status", "paused"))
        with self.assertRaisesRegex(ValidationError, "paused"):
            submit(self.root, TX, self.request())

    def test_reject_skipped_levels_injections_and_repeated_awards_without_writing(self):
        self.start()
        old = self.tree()
        for changes in ({"actor": "pc-99"}, {"target_level": 1}, {"target_level": 3}, {"target_level": True},
                        {"rules_max_hp": 0}, {"rules_max_hp": 10}, {"rules_max_hp": 999999},
                        {"rules_max_hp": True}, {"fields": {"Base max HP": "100"}},
                        {"fields": {"Proficiency bonus": "9"}}, {"fields": {"XP": "300"}},
                        {"fields": {"Imported HP (current / max)": "12 / 12"}},
                        {"fields": {"GP": "99"}}, {"fields": {"Award": "none"}},
                        {"fields": {"Skills": "Магия\n- GP: 999"}}, {"new_features": ["- Reward marker ID: hero"]},
                        {"new_features": ["Дар\n## Currency"]}, {"new_features": ["Дар", "Дар"]}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                submit(self.root, TX, self.request(**changes))
        mixed = self.request()
        mixed["mutations"].append({"op": "hp-delta", "actor": "pc-01", "value": 5})
        with self.assertRaises(ValidationError):
            submit(self.root, TX, mixed)
        self.assertEqual(self.tree(), old)

    def test_level_cap_and_proficiency_boundary(self):
        self.start()
        self.revise_fixture({"Class and level": "Wizard 4", "Player character HP bonus": "8",
                             "Base max HP": "18", "HP (current / max)": "16 / 18",
                             "Hit Dice (current / max)": "1 / 4d6"})
        change = preview(self.root, self.request(target_level=5))["level_up"]["after"]
        self.assertEqual((change["proficiency_bonus"], change["hit_dice"]), (3, "2 / 5d6"))
        self.revise_fixture({"Class and level": "Wizard 20", "Player character HP bonus": "40",
                             "Base max HP": "50", "HP (current / max)": "48 / 50"})
        with self.assertRaisesRegex(ValidationError, "next level"):
            submit(self.root, TX, self.request(target_level=21))

    def test_interruption_recovers_and_another_request_cannot_reuse_approval(self):
        self.start()
        request = self.request()
        with interrupt_before_replace(self.root / SHEET):
            submit(self.root, TX, request)
        folder = self.root / "transactions" / TX
        apply_or_recover(self.root, folder)
        old = self.tree()
        self.assertTrue(submit(self.root, TX, request)["replayed"])
        with self.assertRaisesRegex(ValidationError, "conflict"):
            submit(self.root, TX, self.request(target_level=3, rules_max_hp=22))
        with self.assertRaisesRegex(ValidationError, "next level"):
            submit(self.root, "00000008", self.request())
        self.assertEqual(self.tree(), old)

    def test_manual_proposal_cannot_bypass_approval(self):
        self.start()
        request = self.request()
        outputs = build(self.root, validate(self.root), request, request["mutations"][0], "2026-12-30T01:01:01+00:00")
        files = {key: content.decode("utf-8") for key, content in outputs.items()}
        files["SAVE.md"] = line(files["SAVE.md"], "Last transition", "kind=ordinary")
        folder = transaction(self.fixture, TX, files, "Обычный ход")
        with self.assertRaisesRegex(ValidationError, "separate approved"):
            prepare(self.root, folder)
        self.assertFalse((folder / "manifest.json").exists())

    def test_existing_sheet_cannot_reenter_creation_to_avoid_advancement_checks(self):
        self.start()
        old = self.read(SHEET)
        sheet = line(line(old, "Character status", "creating"), "Character revision", "3")
        save = line(line(self.read("SAVE.md"), "Player characters", "none"), "Save revision", "7")
        save = save.replace("revision: 2 | sha256: " + sha(old), "revision: 3 | sha256: " + sha(sheet))
        folder = transaction(self.fixture, TX, {"SAVE.md": save, SHEET: sheet}, "Повтор создания")
        with self.assertRaisesRegex(ValidationError, "creation"):
            prepare(self.root, folder)
        self.assertFalse((folder / "manifest.json").exists())

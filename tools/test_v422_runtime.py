"""Regression coverage for state boundaries and lossless Markdown updates."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from runtime_model import ValidationError, _sections, field
from state_commit import begin, commit_intent, prepare, resolve_check
from test_state_render import write_intent
from test_validate_runtime import Fixture, identification_attempt, item_truth_card, line, sha, transaction
from v4_core import CHARACTER_SECTIONS, SAVE_SECTIONS, parse_reward_item_truths, validate


class Runtime422Tests(unittest.TestCase):
    def test_field_matches_exact_lf_delimited_keys_and_rejects_duplicates(self):
        key = "HP (current / max)"
        entry = f"- {key}:\t 11 / 12  "
        prose = f"См. {entry}\u2028{entry}\n - {key}: 1\n- HP: 2"
        for text in (entry, entry + "\n" + prose, prose + "\n" + entry, "\n" + entry + "\n"):
            self.assertEqual(field(text, key, "sheet"), "11 / 12")
        for count, text in ((0, prose), (2, entry + "\n" + entry), (3, ("\n" + entry) * 3)):
            with self.assertRaisesRegex(ValidationError, f"occurs {count} times"):
                field(text, key, "sheet")
        for value in ("\t ", "я" * 8193):
            with self.assertRaisesRegex(ValidationError, "Empty or oversized"):
                field(f"- {key}:{value}\n- AC: 19", key, "sheet")

    def fixture(self, stage="playing", **kwargs):
        fixture = Fixture(stage, **kwargs)
        self.addCleanup(fixture.close)
        return fixture

    @staticmethod
    def read(fixture, name="SAVE.md"):
        return (fixture.root / name).read_text(encoding="utf-8")

    def change_sheet(self, fixture, actor, change):
        name = f"characters/{actor}.md"
        before = self.read(fixture, name)
        after = change(before)
        self.assertNotEqual(before, after)
        fixture.update(name, after)
        fixture.update("SAVE.md", self.read(fixture).replace(sha(before), sha(after)))

    @staticmethod
    def commit(fixture, number, *mutations):
        tx = f"{number:08d}"
        write_intent(fixture, tx, mutations=list(mutations))
        return commit_intent(fixture.root, tx)

    def test_backslashes_are_literal_in_prose_and_replaced_fields(self):
        fixture = self.fixture()
        scene = field(self.read(fixture), "Focus scene", "SAVE.md")
        resource = {"op": "resource-set", "actor": "pc-01", "resource": "Знак", "value": "старый"}
        combat = {"op": "active-combat-set", "field": "Situation", "value": "начало"}
        self.commit(fixture, 1, resource, *[
            {"op": "active-combat-set", "field": name, "value": value}
            for name, value in (("Status", "active"), ("Round", "1"), ("Turn", "pc-01"),
                                ("Initiative", "pc-01=14"), ("Participants", "pc-01"))], combat)
        text = r"Символы \1 \t \n \g<0> и \\"
        self.commit(fixture, 2, {**resource, "value": text}, {**combat, "value": text},
                    {"op": "recent-context-set", "scene": scene, "value": text})
        save = _sections(self.read(fixture), "Save", SAVE_SECTIONS, "SAVE.md")
        self.assertEqual(field(save["Current Scenes"], "Recent context", "SAVE.md"), text)
        self.assertEqual(field(save["Active Combat"], "Situation", "SAVE.md"), text)
        self.assertEqual(field(self.read(fixture, "characters/pc-01.md"), "Знак", "sheet"), text)

    def test_section_names_inside_prose_do_not_redirect_edits(self):
        fixture = self.fixture()
        scene = field(self.read(fixture), "Focus scene", "SAVE.md")
        text = "На табличке написано ## Adventure Ledger"
        self.commit(fixture, 1, {"op": "recent-context-set", "scene": scene, "value": text})
        self.commit(fixture, 2, {"op": "scene-set", "scene": scene, "field": "Location", "value": "Башня"})
        section = _sections(self.read(fixture), "Save", SAVE_SECTIONS, "SAVE.md")["Current Scenes"]
        self.assertEqual(field(section, "Recent context", "SAVE.md"), text)
        self.assertEqual(field(section, "Location", "SAVE.md"), "Башня")

    def test_consequence_ending_in_heading_does_not_erase_next_entry(self):
        fixture = self.fixture()
        for n, text in enumerate(("Знак ### Operational Notes", "Погасли фонари"), 1):
            self.commit(fixture, n, {"op": "world-consequence-add", "value": text})
        self.assertIn("- Consequence: Знак ### Operational Notes\n- Consequence: Погасли фонари",
                      self.read(fixture))

    def test_impossible_starting_level_rejected_in_first_workshop(self):
        fixture = self.fixture("await-lore")
        campaign = self.read(fixture, "CAMPAIGN.md")
        for level in ("0", "21", "слово"):
            with self.subTest(level=level), self.assertRaises(ValidationError):
                validate(fixture.root, overrides={"CAMPAIGN.md": line(campaign, "Starting level", level).encode()})

    def test_hit_dice_cannot_exceed_their_maximum(self):
        fixture = self.fixture()
        op = {"op": "character-field-set", "actor": "pc-01", "section": "Combat",
              "field": "Hit Dice (current / max)"}
        self.commit(fixture, 1, {**op, "value": "0 / 1d6"})
        before = self.read(fixture)
        with self.assertRaises(ValidationError):
            self.commit(fixture, 2, {**op, "value": "2 / 1d6"})
        self.assertEqual(self.read(fixture), before)

    def test_invalid_combat_and_stale_inactive_round_are_rejected(self):
        for pairs in ((("Status", "unknown"),), (("Round", "2"),),
                      (("Status", "active"), ("Round", "-1"))):
            with self.subTest(fields=pairs):
                fixture = self.fixture()
                before = self.read(fixture)
                with self.assertRaises(ValidationError):
                    self.commit(fixture, 1, *[{"op": "active-combat-set", "field": key, "value": value}
                                              for key, value in pairs])
                self.assertEqual(self.read(fixture), before)

    def test_complete_and_ended_are_consistent(self):
        for stage, status in (("between-adventures", "ended"), ("complete", "active")):
            with self.subTest(stage=stage):
                fixture = self.fixture(stage)
                save = line(self.read(fixture), "Campaign status", status)
                with self.assertRaises(ValidationError):
                    validate(fixture.root, overrides={"SAVE.md": save.encode()})

    def test_completed_campaign_cannot_open_a_draft(self):
        fixture = self.fixture("complete")
        before = validate(fixture.root)
        for validate_state in (True, False):
            with self.assertRaisesRegex(ValidationError, "ended"):
                begin(fixture.root, "00000001", validate_state=validate_state)
        self.assertFalse((fixture.root / "transactions/00000001").exists())
        self.assertEqual(validate(fixture.root), before)

    def test_completed_campaign_cannot_roll(self):
        fixture = self.fixture("complete")
        with patch("state_commit.dice_roll", side_effect=AssertionError("unexpected draw")):
            with self.assertRaises(ValidationError):
                resolve_check(fixture.root, "00000001", "roll-1", "1d20", "normal", 12, actor="pc-01")
        self.assertFalse((fixture.root / "transactions/00000001").exists())

    def test_ended_campaign_is_read_only_for_intents_and_legacy_proposals(self):
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                fixture = self.fixture("complete")
                baseline = validate(fixture.root)
                before = self.read(fixture)
                if legacy:
                    save = line(before, "Save revision", str(baseline["save_revision"] + 1))
                    folder = transaction(fixture, "00000001", {"SAVE.md": save}, "after end")
                    with self.assertRaises(ValidationError):
                        prepare(fixture.root, folder)
                else:
                    folder = fixture.root / "transactions/00000001"
                    folder.mkdir()
                    request = {"schema_version": 1, "reason": "after end", "transition": {"kind": "ordinary"},
                               "expected_save_revision": baseline["save_revision"],
                               "expected_configuration_revision": baseline["configuration_revision"],
                               "mutations": [{"op": "hp-delta", "actor": "pc-01", "value": -1}]}
                    (folder / "intent.json").write_text(json.dumps(request), encoding="utf-8")
                    with self.assertRaises(ValidationError):
                        commit_intent(fixture.root, folder.name)
                self.assertEqual(self.read(fixture), before)

    def test_nonparticipant_cannot_have_an_award_even_if_hash_matches(self):
        fixture = self.fixture("between-adventures", party=2, included=(1,))
        first = self.read(fixture, "characters/pc-01.md")
        award = _sections(first, "Character pc-01", CHARACTER_SECTIONS, "pc-01")["Awards"]
        self.change_sheet(fixture, "pc-02", lambda text: text.replace("## Awards\n\nnone", "## Awards\n\n" + award))
        with self.assertRaises(ValidationError):
            validate(fixture.root)

    def test_ledger_sequence_cannot_start_with_second_adventure(self):
        fixture = self.fixture("between-adventures")
        save = self.read(fixture).replace("- Adventure: 0001 |", "- Adventure: 0002 |")
        self.assertNotEqual(save, self.read(fixture))
        second = fixture.adventure(2, (1,), 4)
        fixture.update("adventures/0002.md", second)
        fixture.update("SAVE.md", save.replace(sha(self.read(fixture, "adventures/0001.md")), sha(second)))
        self.change_sheet(fixture, "pc-01", lambda text: text.replace("adventure=0001;", "adventure=0002;"))
        with self.assertRaises(ValidationError):
            validate(fixture.root)

    def test_reward_item_cannot_arrive_with_fabricated_attempts(self):
        self.assertTrue(parse_reward_item_truths(item_truth_card(), "adventure"))
        with self.assertRaises(ValidationError):
            parse_reward_item_truths(item_truth_card(attempts=[identification_attempt("00000001")]), "adventure")


if __name__ == "__main__":
    unittest.main()

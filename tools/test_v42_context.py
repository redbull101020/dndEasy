"""V4.2 control policy, paused diagnostics and long item histories."""

import json
import unittest

from test_validate_runtime import (
    Fixture, acquire_unknown_item, effect_definition, effect_event, identification_attempt,
    item_truth_card, line, set_item_effect_ledger, set_item_truth_registry,
)
from turn_context import PROFILE_DATA_LIMITS, PROFILE_OUTPUT_LIMITS, build_context, compact_json
from v4_core import ValidationError


class ContextV42Tests(unittest.TestCase):
    def fixture(self, party=1):
        fixture = Fixture("playing", party=party)
        self.addCleanup(fixture.close)
        return fixture

    def check_size(self, context):
        profile = context["profile"]
        self.assertLessEqual(len(compact_json(context["data"])), PROFILE_DATA_LIMITS[profile])
        self.assertLessEqual(len(compact_json(context)), PROFILE_OUTPUT_LIMITS[profile])

    def test_paused_reads_keep_consent_and_bounds_across_profiles(self):
        fixture = self.fixture()
        acquire_unknown_item(fixture)
        root = fixture.root
        path = root / "CAMPAIGN.md"
        campaign = line(path.read_text(encoding="utf-8"), "Control mode", "по согласию")
        campaign = line(campaign, "Absent controller policy", "ждать возвращения игрока")
        campaign = line(campaign, "Stop/pause signal", "Стоп")
        path.write_text(campaign, encoding="utf-8", newline="\n")
        path = root / "SAVE.md"
        path.write_text(line(path.read_text(encoding="utf-8"), "Campaign status", "paused"),
                        encoding="utf-8", newline="\n")
        checks = [
            ("bootstrap", {}), ("session", {}), ("close", {}),
            ("source", {"source_type": "story", "section": "Player Introduction"}),
            ("source", {"source_type": "save", "section": "Metadata"}),
        ]
        for profile in ("turn", "combat", "item"):
            for known in (None, 1, 2):
                options = {"actor": "pc-01", "known_configuration_revision": known}
                if profile == "item":
                    options["item"] = "item-0001"
                checks.append((profile, options))
        for profile, options in checks:
            with self.subTest(profile=profile, options=options):
                result = build_context(root, profile, **options)
                self.assertEqual(result["campaign_status"], "paused")
                self.check_size(result)
                view = result["data"]["player_visible"] or result["data"]["dm_private"]
                policy = view.get("campaign") or view["policy"]
                self.assertIn("по согласию", policy["party_setup"])
                self.assertIn("ждать возвращения игрока", policy["party_setup"])
                self.assertIn("Стоп", policy["content_boundaries"])
                self.assertIn("Roll authority", policy["roll_policy"])
                if profile != "source":
                    self.assertIn("player_preferences", policy)
                    self.assertIn("world_and_rules_tracking", policy)
                    self.assertEqual("rules_baseline" in policy, options.get("known_configuration_revision") != 2)

    def test_large_policy_and_escaped_recent_context_can_be_read_without_overflow(self):
        root = self.fixture(party=12).root
        recent = '"' * 4096
        path = root / "SAVE.md"
        path.write_text(line(path.read_text(encoding="utf-8"), "Recent context", recent),
                        encoding="utf-8", newline="\n")
        path = root / "CAMPAIGN.md"
        campaign = path.read_text(encoding="utf-8")
        for field in ("Control mode", "Lines", "Roll authority"):
            campaign = line(campaign, field, '"' * 8192)
        path.write_text(campaign, encoding="utf-8", newline="\n")
        bootstrap = build_context(root, "bootstrap")
        self.check_size(bootstrap)
        visible = bootstrap["data"]["player_visible"]
        self.assertEqual(visible["scene"]["recent_context"], recent)
        path = visible["campaign"]["content_boundaries"]["deferred"]
        first = build_context(root, "bootstrap", component=path, expected_save_revision=bootstrap["save_revision"])
        self.check_size(first)
        page = first["data"]["player_visible"]
        self.assertEqual(page["policy"]["party_setup"], {"source": "campaign", "section": "Party Setup"})
        party = build_context(root, "source", source_type="campaign", section="Party Setup",
                              expected_save_revision=bootstrap["save_revision"])
        self.check_size(party)
        self.assertIn("Control mode", party["data"]["dm_private"]["content"])
        self.assertFalse(party["data"]["player_visible"])

    def test_item_state_uses_full_history_and_exposes_latest_records_and_private_pages(self):
        fixture = self.fixture()
        effects = [effect_definition("effect-01", activates_curse=True),
                   effect_definition("effect-02", frequency="repeatable")]
        curse = dict(cursed="yes", binding="equipped", removal_mode="automatic", removal_scope="actor",
                     removal_rule="Обряд очищения", effects=effects)
        acquire_unknown_item(fixture, **curse)
        save_path = fixture.root / "SAVE.md"
        events = [effect_event("00000002", "trigger", "pc-01", "item-0001", "effect-01", "equip", "automatic"),
                  effect_event("00000002", "activate", "pc-01", "item-0001", "effect-01", "equip", "active")]
        events.extend(effect_event(f"{n:08d}", "trigger", "pc-01", "item-0001", "effect-02", "equip", "automatic")
                      for n in range(3, 208))
        attempts = [identification_attempt(f"{n:08d}", approach=f"approach-{n}") for n in range(210, 415)]
        save = set_item_truth_registry(save_path.read_text(encoding="utf-8"),
                                       [item_truth_card(attempts=attempts, **curse)])
        save_path.write_text(set_item_effect_ledger(save, events), encoding="utf-8", newline="\n")
        args = {"actor": "pc-01", "item": "item-0001", "known_configuration_revision": 2}
        result = build_context(fixture.root, "item", **args)
        self.check_size(result)
        private = result["data"]["dm_private"]
        public = compact_json(result["data"]["player_visible"])
        for marker in ("effect-01", "effect-02", "approach-414", "Обряд очищения", "item_state"):
            self.assertNotIn(marker, public)
        self.assertEqual(private["item_state"]["curse_status"], "active")
        self.assertEqual(private["item_state"]["available_effects"], ["effect-02"])
        events = private["item_effect_events"]
        self.assertEqual(events["total"], 207)
        self.assertEqual([row["tx"] for row in events["recent"]], ["00000205", "00000206", "00000207"])
        history = private["item_truth"]["attempts"]
        self.assertEqual(history["total"], 205)
        self.assertEqual([row["approach"] for row in history["recent"]],
                         ["approach-412", "approach-413", "approach-414"])
        chunks = []
        offset = 0
        while offset is not None:
            response = build_context(fixture.root, "item", component=history["deferred"], offset=offset,
                                     expected_save_revision=result["save_revision"], **args)
            self.check_size(response)
            self.assertFalse(response["data"]["player_visible"])
            page = response["data"]["dm_private"]
            self.assertIn("party_setup", page["policy"])
            chunks.append(page["content"])
            offset = page["next_offset"]
        rows = json.loads("".join(chunks))
        self.assertEqual(len(rows), 205)
        self.assertEqual(rows[0]["approach"], "approach-210")
        self.assertEqual(rows[-3:], history["recent"])
        with self.assertRaisesRegex(ValidationError, "Stale context page"):
            build_context(fixture.root, "item", component=history["deferred"], offset=4096,
                          expected_save_revision=result["save_revision"] - 1, **args)


if __name__ == "__main__":
    unittest.main()

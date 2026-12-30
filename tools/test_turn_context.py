"""Regression tests for compact validated V4 context projections."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from test_validate_runtime import (
    Fixture,
    acquire_unknown_item,
    effect_definition,
    effect_event,
    set_item_effect_ledger,
    sha,
)
from turn_context import (
    PROFILE_DATA_LIMITS,
    PROFILE_OUTPUT_LIMITS,
    PUBLIC_SOURCE_SECTIONS,
    SOURCE_SECTIONS,
    build_context,
    compact_json,
    envelope_with_metrics,
)
from v4_core import ValidationError, validate


# Deterministic fixtures with two irrelevant Currency Events. These values are
# also published in TOKEN_METRICS.md and checked there by a consistency test.
CONTEXT_METRIC_SNAPSHOTS = {
    1: {
        "session": (3227, 3644, 0.313149, 4142, 4559),
        "turn": (3513, 3536, 0.478937, 4171, 4194),
        "combat": (3131, 3139, 0.426858, 3793, 3801),
        "item": (4124, 4608, 0.562236, 4783, 5267),
        "close": (2841, 2966, 0.321307, 3590, 3715),
        "source": (772, 772, 0.129032, 1431, 1431),
    },
    3: {
        "session": (3615, 4032, 0.237096, 4708, 5125),
        "turn": (3884, 3907, 0.330188, 4722, 4745),
        "combat": (3502, 3510, 0.297713, 4344, 4352),
        "item": (4124, 4608, 0.545142, 4783, 5267),
        "close": (4005, 4130, 0.290554, 4934, 5059),
        "source": (1260, 1260, 0.187305, 1918, 1918),
    },
    12: {
        "session": (5368, 5785, 0.143173, 7262, 7679),
        "turn": (5565, 5588, 0.175574, 7204, 7227),
        "combat": (5183, 5191, 0.163522, 6826, 6834),
        "item": (4125, 4609, 0.479595, 4785, 5269),
        "close": (9247, 9372, 0.256647, 10979, 11104),
        "source": (3457, 3457, 0.343092, 4120, 4120),
    },
}
MAX_SOURCE = ("adventure", "Rewards")


def context_set(fixture: Fixture) -> dict[str, dict[str, object]]:
    return {
        "session": build_context(fixture.root, "session", debug=True),
        "turn": build_context(fixture.root, "turn", actor="pc-01", debug=True),
        "combat": build_context(fixture.root, "combat", actor="pc-01", debug=True),
        "item": build_context(fixture.root, "item", actor="pc-01", item="item-0001", debug=True),
        "close": build_context(fixture.root, "close", debug=True),
        "source": build_context(
            fixture.root, "source", source_type=MAX_SOURCE[0], section=MAX_SOURCE[1], debug=True
        ),
    }


def set_irrelevant_history(fixture: Fixture, base: str, old_hash: str, count: int) -> str:
    history = "\n".join(
        f"- Event: tx={number:08d}; kind=ordinary; gp=+0"
        for number in range(100, 100 + count)
    )
    character = base.replace("- Event history: none", "- Event history: listed\n" + history)
    path = fixture.root / "characters" / "pc-01.md"
    path.write_text(character, encoding="utf-8", newline="\n")
    new_hash = sha(character)
    save_path = fixture.root / "SAVE.md"
    save_path.write_text(
        save_path.read_text(encoding="utf-8").replace(old_hash, new_hash),
        encoding="utf-8",
        newline="\n",
    )
    return new_hash


class TurnContextTests(unittest.TestCase):
    def test_bootstrap_routes_setup_and_builds_playable_session(self) -> None:
        new = Fixture("new")
        playing = Fixture("playing")
        try:
            setup = build_context(new.root, "bootstrap")
            self.assertEqual(setup["workflow_stage"], "new")
            self.assertEqual(setup["data"]["player_visible"]["next_action"], "coordinator")
            self.assertNotIn("source_hashes", setup)
            active = build_context(playing.root, "bootstrap")
            self.assertEqual(active["profile"], "bootstrap")
            self.assertIn("campaign", active["data"]["player_visible"])
            self.assertIn("recent_context", active["data"]["player_visible"]["scene"])
        finally:
            new.close()
            playing.close()

    def test_model_envelope_omits_diagnostics_and_debug_restores_them(self) -> None:
        fixture = Fixture("playing")
        try:
            model = build_context(fixture.root, "turn", actor="pc-01")
            self.assertEqual(model["schema_version"], 2)
            self.assertNotIn("source_hashes", model)
            self.assertNotIn("metrics", model)
            debug = build_context(fixture.root, "turn", actor="pc-01", debug=True)
            self.assertIn("source_hashes", debug)
            self.assertIn("metrics", debug)
            self.assertLess(len(compact_json(model)), len(compact_json(debug)))
        finally:
            fixture.close()

    def test_session_is_full_party_start_projection_and_verifies_links(self) -> None:
        fixture = Fixture("playing", party=3, included=(1, 2, 3))
        try:
            session = build_context(fixture.root, "session")
            visible = session["data"]["player_visible"]
            self.assertEqual(len(visible["party"]), 3)
            self.assertIn("roll_policy", visible["campaign"])
            self.assertIn("house_rules", visible["campaign"])
            self.assertIn("persistent_rulings", visible["campaign"])
            lore = fixture.root / "LORE.md"
            lore.write_text(lore.read_text(encoding="utf-8") + "\n", encoding="utf-8", newline="\n")
            with self.assertRaisesRegex(ValidationError, "Linked SHA-256 mismatch"):
                build_context(fixture.root, "source", source_type="lore", section="World Constants")
        finally:
            fixture.close()

    def test_source_visibility_allowlist_and_minimal_hashes(self) -> None:
        fixture = Fixture("playing", party=12, included=tuple(range(1, 13)))
        try:
            linked = {"lore": "LORE.md", "story": "CAMPAIGN_STORY.md", "adventure": "adventures/0001.md",
                      "campaign": "CAMPAIGN.md", "save": "SAVE.md", "character": "characters/pc-01.md"}
            for source_type, sections in SOURCE_SECTIONS.items():
                actor = "pc-01" if source_type == "character" else None
                for section in sections:
                    context = build_context(
                        fixture.root, "source", source_type=source_type, section=section, actor=actor, debug=True
                    )
                    data = context["data"]
                    public = section in PUBLIC_SOURCE_SECTIONS[source_type]
                    self.assertEqual(bool(data["player_visible"]), public)
                    self.assertEqual(bool(data["dm_private"]), not public)
                    selected = data["player_visible"] if public else data["dm_private"]
                    self.assertEqual(selected["source"], source_type)
                    self.assertEqual(selected["section"], section)
                    self.assertEqual(set(context["source_hashes"]), {"CAMPAIGN.md", "SAVE.md", linked[source_type]})
                    self.assertEqual(any(key.startswith("characters/") for key in context["source_hashes"]),
                                     source_type == "character")
        finally:
            fixture.close()

    def test_turn_uses_only_focus_scene_and_requires_actor_membership(self) -> None:
        fixture = Fixture("playing", party=2, included=(1, 2))
        try:
            save_path = fixture.root / "SAVE.md"
            save = save_path.read_text(encoding="utf-8")
            save = save.replace("- Player characters: pc-01, pc-02", "- Player characters: pc-01", 1)
            save = save.replace(
                "\n\n## Adventure Ledger",
                "\n\n### Scene elsewhere\n\n- Player characters: pc-02\n- Location: elsewhere\n"
                "- Situation: waiting\n- Visible entities: none\n- Immediate dangers: none\n"
                "- Recent context: none\n\n## Adventure Ledger",
                1,
            )
            save_path.write_text(save, encoding="utf-8", newline="\n")
            context = build_context(fixture.root, "turn", actor="pc-01")
            self.assertEqual(context["data"]["player_visible"]["party"], [])
            actor = context["data"]["player_visible"]["actor"]
            self.assertIn("actions_and_attacks", actor)
            self.assertNotIn("hp", actor)
            self.assertNotIn("temporary_hp", actor)
            self.assertNotIn("ac", actor)
            self.assertNotIn("speed", actor)
            self.assertNotIn("conditions", actor)
            for profile in ("turn", "combat"):
                with self.subTest(profile=profile):
                    with self.assertRaisesRegex(ValidationError, "Actor is not in focus scene: pc-02"):
                        build_context(fixture.root, profile, actor="pc-02")
        finally:
            fixture.close()

    def test_turn_excludes_audit_histories_and_private_character_goal(self) -> None:
        fixture = Fixture("playing", party=3, included=(1, 2, 3))
        try:
            path = fixture.root / "characters" / "pc-01.md"
            before = path.read_text(encoding="utf-8")
            after = before.replace("- Secret goal: none", "- Secret goal: Никому не раскрывать этот замысел")
            path.write_text(after, encoding="utf-8", newline="\n")
            save = fixture.root / "SAVE.md"
            save.write_text(save.read_text(encoding="utf-8").replace(sha(before), sha(after)),
                            encoding="utf-8", newline="\n")
            context = build_context(fixture.root, "turn", actor="pc-01")
            rendered = compact_json(context["data"])
            self.assertNotIn("Currency Events", rendered)
            self.assertNotIn("Inventory Events", rendered)
            self.assertNotIn("Awards", rendered)
            self.assertNotIn("Secret goal", rendered)
            self.assertNotIn("Никому не раскрывать", rendered)
            self.assertIn("public_goal", context["data"]["player_visible"]["actor"])
        finally:
            fixture.close()

    def test_turn_omits_handoff_context_unless_explicitly_requested(self) -> None:
        fixture = Fixture("playing")
        try:
            compact = build_context(fixture.root, "turn", actor="pc-01")
            self.assertNotIn("recent_context", compact["data"]["player_visible"]["scene"])
            expanded = build_context(
                fixture.root, "turn", actor="pc-01", include_recent_context=True
            )
            self.assertIn("recent_context", expanded["data"]["player_visible"]["scene"])
        finally:
            fixture.close()

    def test_known_configuration_revision_suppresses_stable_policy(self) -> None:
        fixture = Fixture("playing")
        try:
            context = build_context(
                fixture.root, "turn", actor="pc-01", known_configuration_revision=2
            )
            policy = context["data"]["player_visible"]["policy"]
            self.assertFalse(policy["changed"])
            self.assertEqual(
                set(policy),
                {"changed", "roll_policy", "content_boundaries", "party_setup",
                 "world_and_rules_tracking", "player_preferences"},
            )
            changed = build_context(
                fixture.root, "turn", actor="pc-01", known_configuration_revision=1
            )["data"]["player_visible"]["policy"]
            self.assertTrue(changed["changed"])
            self.assertIn("house_rules", changed)
            self.assertIn("persistent_rulings", changed)
        finally:
            fixture.close()

    def test_combat_does_not_duplicate_full_actor_or_other_sheets(self) -> None:
        fixture = Fixture("playing", party=12, included=tuple(range(1, 13)))
        try:
            context = build_context(fixture.root, "combat", actor="pc-01")
            visible = context["data"]["player_visible"]
            self.assertEqual(len(visible["combatants"]), 11)
            self.assertNotIn("pc-01", {item["id"] for item in visible["combatants"]})
            self.assertIn("actions_and_attacks", visible["actor"])
            self.assertIn("spells", visible["actor"])
            self.assertTrue(all("actions_and_attacks" not in item for item in visible["combatants"]))
            self.assertTrue(all("spells" not in item for item in visible["combatants"]))
            without_actor = build_context(fixture.root, "combat")
            self.assertNotIn("actor", without_actor["data"]["player_visible"])
        finally:
            fixture.close()

    def test_item_is_scene_independent_except_for_target_party_size(self) -> None:
        observed: list[tuple[int, int]] = []
        for party in (1, 12):
            fixture = Fixture("playing", party=party, included=tuple(range(1, party + 1)))
            try:
                acquire_unknown_item(fixture)
                context = build_context(
                    fixture.root, "item", actor="pc-01", item="item-0001", debug=True
                )
                visible = context["data"]["player_visible"]
                private = context["data"]["dm_private"]
                self.assertEqual(set(visible), {"stage", "last_transition", "item", "actor", "policy"})
                self.assertNotIn("scene", visible)
                self.assertNotIn("party", visible)
                self.assertEqual(visible["item"]["id"], "item-0001")
                self.assertEqual(private["item_truth"]["id"], "item-0001")
                self.assertNotIn("item-9999", compact_json(context["data"]))
                # Only the number in the mandatory control policy grows from 1 to 12.
                self.assertIn(f"Target party size: {party}", visible["policy"]["party_setup"])
                digits = len(str(party))
                observed.append((context["metrics"]["data_chars"] - digits, context["metrics"]["data_bytes"] - digits))
            finally:
                fixture.close()
        self.assertEqual(observed[0], observed[1])

    def test_item_keeps_relevant_events_and_pages_long_histories(self) -> None:
        fixture = Fixture("playing")
        try:
            effect = effect_definition(frequency="repeatable")
            acquire_unknown_item(fixture, effects=[effect])
            save_path = fixture.root / "SAVE.md"
            base = save_path.read_text(encoding="utf-8")
            one = [effect_event("00000100", "trigger", "pc-01", "item-0001", "effect-01", "equip", "automatic")]
            save_path.write_text(set_item_effect_ledger(base, one), encoding="utf-8", newline="\n")
            context = build_context(fixture.root, "item", actor="pc-01", item="item-0001")
            self.assertEqual(len(context["data"]["dm_private"]["item_effect_events"]), 1)
            many = [
                effect_event(f"{number:08d}", "trigger", "pc-01", "item-0001", "effect-01", "equip", "automatic")
                for number in range(100, 300)
            ]
            save_path.write_text(set_item_effect_ledger(base, many), encoding="utf-8", newline="\n")
            context = build_context(fixture.root, "item", actor="pc-01", item="item-0001")
            reference = context["data"]["dm_private"]["item_effect_events"]
            self.assertEqual(reference["deferred"], "dm_private.item_effect_events")
            self.assertEqual(reference["total"], 200)
            self.assertEqual([row["tx"] for row in reference["recent"]], ["00000297", "00000298", "00000299"])
            pages = []
            offset = 0
            while offset is not None:
                page = build_context(fixture.root, "item", actor="pc-01", item="item-0001",
                                     expected_save_revision=context["save_revision"], offset=offset,
                                     component=reference["deferred"])["data"]
                self.assertFalse(page["player_visible"])
                pages.append(page["dm_private"]["content"])
                offset = page["dm_private"]["next_offset"]
            self.assertEqual(len(json.loads("".join(pages))), 200)
        finally:
            fixture.close()

    def test_close_is_reward_oriented(self) -> None:
        fixture = Fixture("playing", party=3, included=(1, 2, 3))
        try:
            context = build_context(fixture.root, "close")
            visible = context["data"]["player_visible"]
            self.assertEqual(len(visible["participants"]), 3)
            for participant in visible["participants"]:
                self.assertEqual(
                    set(participant),
                    {"id", "name", "class_and_level", "xp", "currency", "inventory", "awards", "reward_markers"},
                )
            rendered = compact_json(context["data"])
            self.assertNotIn("actions_and_attacks", rendered)
            self.assertNotIn("spells", rendered)
            self.assertNotIn("active_world_state", rendered)
            self.assertIn("success:pc-01", context["data"]["dm_private"]["grants"])
        finally:
            fixture.close()

    def test_cli_parameter_contract_and_actor_errors(self) -> None:
        fixture = Fixture("playing")
        try:
            invalid = [
                ("session", {"actor": "pc-01"}, "Actor is not valid"),
                ("session", {"item": "item-0001"}, "Invalid item profile arguments"),
                ("session", {"source_type": "lore"}, "only valid for source"),
                ("session", {"section": "Player Introduction"}, "only valid for source"),
                ("turn", {"item": "item-0001"}, "Invalid item profile arguments"),
                ("combat", {"source_type": "lore", "section": "Player Introduction"}, "only valid for source"),
                ("close", {"actor": "pc-01"}, "Actor is not valid"),
                ("source", {"actor": "pc-01", "source_type": "lore", "section": "Player Introduction"}, "Actor is not valid"),
                ("item", {}, "requires --actor and --item"),
                ("source", {}, "requires --source and --section"),
                ("session", {"known_configuration_revision": 2}, "only valid for turn/combat/item"),
                ("item", {"actor": "pc-01", "item": "item-0001", "include_recent_context": True},
                 "only valid for turn/combat"),
            ]
            for profile, arguments, message in invalid:
                with self.subTest(profile=profile, arguments=arguments):
                    with self.assertRaisesRegex(ValidationError, message):
                        build_context(fixture.root, profile, **arguments)
            with self.assertRaisesRegex(ValidationError, "Invalid actor ID"):
                build_context(fixture.root, "turn", actor="../pc-01")
            with self.assertRaisesRegex(ValidationError, "Unknown actor: pc-99"):
                build_context(fixture.root, "turn", actor="pc-99")
            with self.assertRaisesRegex(ValidationError, "allowlisted"):
                build_context(fixture.root, "source", source_type="lore", section="../SAVE.md")
        finally:
            fixture.close()

    def test_turn_profile_still_checks_operational_fingerprints(self) -> None:
        fixture = Fixture("playing")
        try:
            self.assertTrue(validate(fixture.root, turn=True)["operational_fingerprints_verified"])
            instructions = fixture.root / "AGENTS.md"
            instructions.write_text(
                instructions.read_text(encoding="utf-8") + "\nизменение\n",
                encoding="utf-8",
                newline="\n",
            )
            with self.assertRaisesRegex(ValidationError, "operational fingerprint mismatch"):
                build_context(fixture.root, "turn")
        finally:
            fixture.close()

    def test_profile_metric_snapshots_and_irrelevant_history_growth(self) -> None:
        for party in (1, 3, 12):
            fixture = Fixture("playing", party=party, included=tuple(range(1, party + 1)))
            try:
                acquire_unknown_item(fixture)
                path = fixture.root / "characters" / "pc-01.md"
                base = path.read_text(encoding="utf-8")
                old_hash = sha(base)
                observed: dict[int, dict[str, tuple[int, int]]] = {}
                for count in (2, 200):
                    old_hash = set_irrelevant_history(fixture, base, old_hash, count)
                    contexts = context_set(fixture)
                    observed[count] = {}
                    for profile, context in contexts.items():
                        metrics = context["metrics"]
                        if count == 2:
                            actual = (
                                metrics["data_chars"], metrics["data_bytes"], metrics["ratio"],
                                metrics["output_chars"], metrics["output_bytes"],
                            )
                            self.assertEqual(actual, CONTEXT_METRIC_SNAPSHOTS[party][profile])
                            if party == 3 and profile == "turn":
                                for rev, length in ((None, 4028), (2, 3142)):
                                    default = build_context(fixture.root, "turn", actor="pc-01",
                                                            known_configuration_revision=rev)
                                    self.assertEqual(len(compact_json(default)), length)
                        observed[count][profile] = (metrics["data_chars"], metrics["data_bytes"])
                self.assertEqual(observed[2], observed[200])
            finally:
                fixture.close()

    def test_compact_output_metrics_are_exact_and_pretty_independent(self) -> None:
        fixture = Fixture("playing")
        try:
            acquire_unknown_item(fixture)
            for profile, context in context_set(fixture).items():
                with self.subTest(profile=profile):
                    rendered = compact_json(context)
                    metrics = context["metrics"]
                    self.assertEqual(metrics["output_chars"], len(rendered))
                    self.assertEqual(metrics["output_bytes"], len(rendered.encode("utf-8")))
                    self.assertEqual(metrics["output_budget_chars"], PROFILE_OUTPUT_LIMITS[profile])
                    self.assertEqual(
                        metrics["output_budget_usage"],
                        f"{metrics['output_chars'] / PROFILE_OUTPUT_LIMITS[profile]:.6f}",
                    )
                    pretty = json.dumps(context, ensure_ascii=False, sort_keys=True, indent=2)
                    self.assertGreaterEqual(len(pretty), metrics["output_chars"])
        finally:
            fixture.close()

    def test_both_budget_gates_report_deterministic_component_breakdown(self) -> None:
        fixture = Fixture("playing")
        try:
            acquire_unknown_item(fixture)
            contexts = context_set(fixture)
            arguments = {
                "session": {"debug": True},
                "turn": {"actor": "pc-01", "debug": True},
                "combat": {"actor": "pc-01", "debug": True},
                "item": {"actor": "pc-01", "item": "item-0001", "debug": True},
                "close": {"debug": True},
                "source": {"source_type": MAX_SOURCE[0], "section": MAX_SOURCE[1], "debug": True},
            }
            for profile, context in contexts.items():
                metrics = context["metrics"]
                with self.subTest(profile=profile, gate="data"):
                    with patch.dict(PROFILE_DATA_LIMITS, {profile: metrics["data_chars"] - 1}):
                        with self.assertRaisesRegex(
                            ValidationError,
                            rf"Context profile {profile} exceeds data hard budget: "
                            rf"{metrics['data_chars']} characters > {metrics['data_chars'] - 1}; components=",
                        ):
                            # The producer now pages oversized fields before this hard gate.
                            envelope_with_metrics(profile, context, {}, context["data"], include_diagnostics=False)
                with self.subTest(profile=profile, gate="output"):
                    with patch.dict(PROFILE_OUTPUT_LIMITS, {profile: 100}):
                        with self.assertRaisesRegex(
                            ValidationError,
                            rf"Context profile {profile} exceeds compact output hard budget: [0-9]+ "
                            rf"characters > 100; components=",
                        ):
                            build_context(fixture.root, profile, **arguments[profile])
        finally:
            fixture.close()


if __name__ == "__main__":
    unittest.main()

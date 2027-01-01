"""V4.1 restart, setup, private effects and context page regressions."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from state_commit import commit_intent, resolve_check
from test_state_render import item_from_card, write_intent
from test_validate_runtime import Fixture, PYTEST_ID, acquire_unknown_item, effect_definition, item_card, line
from turn_context import PAGE_CHARS, PROFILE_DATA_LIMITS, build_context, compact_json
from v4_core import ValidationError


class ContextV41Tests(unittest.TestCase):
    def fixture(self, stage: str, party: int = 1) -> Fixture:
        fixture = Fixture(stage, party=party)
        self.addCleanup(fixture.close)
        return fixture

    def test_setup_can_restart_from_any_workshop_without_reading_raw_files(self) -> None:
        routes = {
            "new": "coordinator", "await-lore": "lore-workshop", "await-characters": "character-workshop",
            "await-story": "story-workshop", "await-final-settings": "final-settings",
        }
        for stage, route in routes.items():
            with self.subTest(stage=stage):
                root = self.fixture(stage, party=2).root
                if stage != "new":
                    path = root / "CAMPAIGN.md"
                    path.write_text(line(path.read_text(encoding="utf-8"), "Control mode", "not-set"),
                                    encoding="utf-8", newline="\n")
                context = build_context(root, "bootstrap")
                public = context["data"]["player_visible"]
                private = context["data"]["dm_private"]
                self.assertEqual(public["next_action"], route)
                for source, filename in (("campaign", "CAMPAIGN.md"), ("save", "SAVE.md")):
                    doc = build_context(root, "source", source_type=source, section="document",
                                        expected_save_revision=context["save_revision"])["data"]
                    self.assertFalse(doc["player_visible"])
                    self.assertEqual(doc["dm_private"]["content"].encode(), (root / filename).read_bytes())
                if stage == "new":
                    continue
                self.assertEqual(private["campaign_id"], PYTEST_ID)
                campaign = public["campaign"]
                self.assertIn("dnd-5e-2024", campaign["rules_baseline"])
                self.assertIn("Stop/pause signal", campaign["content_boundaries"])
                self.assertIn("Starting level: 1", campaign["character_creation"])
                self.assertEqual(campaign["target_party_size"], 2)
                if stage in {"await-story", "await-final-settings"}:
                    self.assertEqual(len(public["party"]), 2)
                    identity = build_context(root, "source", source_type="character",
                                             actor="pc-02", section="Identity")["data"]
                    self.assertFalse(identity["player_visible"])
                    self.assertIn("Hero 2", identity["dm_private"]["content"])
                if stage == "await-final-settings":
                    self.assertEqual(private["adventure_candidate"], "0001")

    def test_section_case_hint_preserves_source_and_visibility(self) -> None:
        root = self.fixture("playing").root
        with self.assertRaisesRegex(ValidationError, '--section "Currency"'):
            build_context(root, "source", source_type="character", actor="pc-01", section="currency")
        with self.assertRaises(ValidationError) as error:
            build_context(root, "source", source_type="save", section="currency")
        self.assertNotIn("Currency", str(error.exception))
        result = build_context(root, "source", source_type="character", actor="pc-01", section="Currency")
        self.assertFalse(result["data"]["player_visible"])
        self.assertIn("- GP:", result["data"]["dm_private"]["content"])

    def test_restart_keeps_full_recent_context_and_pages_scene_at_one_revision(self) -> None:
        fixture = self.fixture("playing", party=12)
        root = fixture.root
        situation = "Город " * 999 + "остыл."
        recent = "Ю" * 4096
        write_intent(fixture, "00000001", mutations=[
            {"op": "scene-set", "scene": "start", "field": "Situation", "value": situation},
            {"op": "recent-context-set", "scene": "start", "value": recent},
        ])
        revision = commit_intent(root, "00000001")["save_revision"]
        for profile in ("bootstrap", "session", "turn"):
            kwargs = {"include_recent_context": True} if profile == "turn" else {}
            context = build_context(root, profile, **kwargs)
            self.assertLessEqual(len(compact_json(context["data"])), PROFILE_DATA_LIMITS[profile])
            scene = context["data"]["player_visible"]["scene"]
            self.assertEqual(scene["recent_context"], recent)
            key = scene["situation"]["deferred"]
            self.assertEqual(key, "player_visible.scene.situation")
            with self.assertRaisesRegex(ValidationError, "requires --expected-save-revision"):
                build_context(root, profile, component=key, **kwargs)
            first = build_context(root, profile, component=key, expected_save_revision=revision, **kwargs)
            self.assertFalse(first["data"]["dm_private"])
            page = first["data"]["player_visible"]
            self.assertEqual(page["next_offset"], PAGE_CHARS)
            second = build_context(root, profile, component=key, expected_save_revision=revision,
                                   offset=page["next_offset"], **kwargs)["data"]["player_visible"]
            self.assertIsNone(second["next_offset"])
            self.assertEqual(page["content"] + second["content"], situation)

        source = {"source_type": "save", "section": "document"}
        chunks = []
        offset = 0
        while offset is not None:
            result = build_context(root, "source", offset=offset, expected_save_revision=revision, **source)
            self.assertFalse(result["data"]["player_visible"])
            page = result["data"]["dm_private"]
            chunks.append(page["content"])
            offset = page["next_offset"]
        self.assertEqual("".join(chunks).encode(), (root / "SAVE.md").read_bytes())
        write_intent(fixture, "00000002", mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        commit_intent(root, "00000002")
        with self.assertRaisesRegex(ValidationError, "Stale context page"):
            build_context(root, "bootstrap", component=key, expected_save_revision=revision, offset=PAGE_CHARS)
        with self.assertRaisesRegex(ValidationError, "Stale context page"):
            build_context(root, "source", offset=PAGE_CHARS, expected_save_revision=revision, **source)

    def test_commit_rejects_unavailable_mandatory_bootstrap_before_writes(self) -> None:
        fixture = self.fixture("playing")
        root = fixture.root
        before = (root / "SAVE.md").read_bytes()
        with patch.dict(PROFILE_DATA_LIMITS, {"bootstrap": 4000}):
            self.assertEqual(build_context(root, "bootstrap")["workflow_stage"], "playing")
            write_intent(fixture, "00000001", mutations=[
                {"op": "recent-context-set", "scene": "start", "value": "Я" * 4096},
            ])
            with self.assertRaisesRegex(ValidationError, "bootstrap exceeds data hard budget"):
                commit_intent(root, "00000001")
        self.assertEqual(before, (root / "SAVE.md").read_bytes())
        self.assertFalse((root / "transactions/00000001/manifest.json").exists())

    def test_pages_cannot_select_arbitrary_targets_or_cross_visibility(self) -> None:
        root = self.fixture("playing").root
        for actor in (None, "pc-99", "../../pc-01"):
            with self.assertRaises(ValidationError):
                build_context(root, "source", actor=actor, source_type="character", section="document")
        for key in ("../SAVE.md", "player_visible.secret_facts", "dm_private.__dict__"):
            with self.assertRaises(ValidationError):
                build_context(root, "session", component=key, expected_save_revision=5)
        for offset in (-1, 1000000):
            with self.assertRaises(ValidationError):
                build_context(root, "source", source_type="save", section="document",
                              expected_save_revision=5, offset=offset)
        with self.assertRaisesRegex(ValidationError, "requires --expected-save-revision"):
            build_context(root, "source", source_type="save", section="document", offset=2)

    def test_hidden_item_effects_expose_only_observable_hints(self) -> None:
        for mode in ("automatic", "save"):
            with self.subTest(mode=mode):
                fixture = self.fixture("playing")
                root = fixture.root
                effect = effect_definition(resolution=mode, dc=1)
                acquire_unknown_item(fixture, effects=[effect])
                outcome, resolution, modifier = "automatic", "none", None
                if mode == "save":
                    outcome, resolution, modifier = "success", "r-2", 3
                    resolve_check(root, "00000002", "roll-2", "1d20+3", "normal", 1,
                                  actor="pc-01", resolution=resolution, visibility="dm", check_type="item-effect")
                operation = {"op": "equip", "actor": "pc-01", "item": "item-0001",
                             "quantity_change": 0, "peer": None}
                write_intent(fixture, "00000002", mechanic={
                    "type": "item-effect", "actor": "pc-01", "item": "item-0001", "effect": effect["id"],
                    "trigger": "equip", "mode": mode, "modifier": modifier, "resolution": resolution,
                    "outcome": outcome, "application": effect[f"{outcome}_effect"], "hint": effect[f"{outcome}_hint"],
                    "inventory_operations": [operation],
                })
                commit_intent(root, "00000002")
                for profile in ("bootstrap", "session", "turn", "combat", "close", "item"):
                    kwargs = {"actor": "pc-01", "item": "item-0001"} if profile == "item" else {}
                    data = build_context(root, profile, **kwargs)["data"]
                    public = data["player_visible"]
                    self.assertEqual(public["last_transition"], effect[f"{outcome}_hint"])
                    for key in ("item-effect", "effect-01", "trigger=", "visibility=dm", "outcome=",
                                "roll-2", "1d20+3", effect[f"{outcome}_effect"]):
                        self.assertNotIn(key, compact_json(public))
                    self.assertIn("visibility=dm", data["dm_private"]["last_transition"])

    def test_named_item_can_be_inspected_during_and_between_adventures(self) -> None:
        fixture = self.fixture("playing")
        acquire_unknown_item(fixture, transaction_id="00000001", actor="pc-01")
        operation = {"op": "acquire", "actor": "pc-01", "item": "healing-potion", "quantity_change": 1, "peer": None}
        write_intent(fixture, "00000002", mechanic={"type": "inventory-change", "operations": [operation]},
                     new_items=[item_from_card(item_card("healing-potion"))])
        commit_intent(fixture.root, "00000002")
        for stage in ("playing", "between-adventures"):
            if stage == "between-adventures":
                write_intent(fixture, "00000003", mechanic={
                    "type": "adventure-close", "adventure_id": "0001", "result": "success",
                }, mutations=[{"op": "workflow-stage-set", "value": stage}])
                commit_intent(fixture.root, "00000003")
            for item_id in ("healing-potion", "item-0001"):
                context = build_context(fixture.root, "item", actor="pc-01", item=item_id)
                self.assertEqual(context["workflow_stage"], stage)
                self.assertEqual(context["data"]["player_visible"]["item"]["id"], item_id)
        lore = fixture.root / "LORE.md"
        lore.write_bytes(lore.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValidationError, "SHA-256 mismatch"):
            build_context(fixture.root, "item", actor="pc-01", item="healing-potion")

    def test_pause_and_policy_changes_reach_the_model(self) -> None:
        root = self.fixture("playing").root
        path = root / "SAVE.md"
        path.write_text(line(path.read_text(encoding="utf-8"), "Campaign status", "paused"),
                        encoding="utf-8", newline="\n")
        session = build_context(root, "bootstrap")
        turn = build_context(root, "turn", known_configuration_revision=1)
        for snapshot in session, turn:
            self.assertEqual(snapshot["campaign_status"], "paused")
        keys = {"party_setup", "player_preferences", "world_and_rules_tracking", "rules_baseline"}
        self.assertTrue(keys <= session["data"]["player_visible"]["campaign"].keys())
        self.assertTrue(keys <= turn["data"]["player_visible"]["policy"].keys())


if __name__ == "__main__":
    unittest.main()

"""Regression tests for semantic rendering into V4 transaction candidates."""

from __future__ import annotations

import hashlib
import json
import re
import unittest
from unittest import mock

from state_commit import apply_or_recover, begin, commit_intent, prepare, resolve_check, roll_once
from state_render import render
from turn_context import build_context
from test_validate_runtime import (
    Fixture,
    effect_definition,
    item_card,
    item_truth_card,
    origin_resolution,
    reward_item_card,
    line,
    sha,
)
from v4_core import RECENT_CONTEXT_MAX_CHARS, ValidationError, parse_item_truth_registry, parse_items, validate


RENDER_RATIO_LIMITS = {
    "ordinary": 0.25,
    "inventory-change": 0.60,
    "item-identification": 0.15,
    "item-identification-reroll": 0.12,
    "item-effect": 0.20,
    "item-curse-removal": 0.15,
    "paid-reroll": 0.15,
    "adventure-close": 0.10,
}

RENDER_METRIC_SNAPSHOTS = {
    "ordinary-combined": (378, 3602, 0.104942),
    "scene-set": (301, 1453, 0.207158),
    "recent-context-set": (291, 1465, 0.198635),
    "hp-delta": (258, 3553, 0.072615),
    "temporary-hp-set": (265, 3553, 0.074585),
    "character-field-set": (333, 3553, 0.093724),
    "resource-set": (312, 3587, 0.086981),
    "condition-add": (302, 3586, 0.084216),
    "condition-remove": (305, 3553, 0.085843),
    "active-combat-set": (276, 1446, 0.190871),
    "world-consequence-add": (299, 1503, 0.198935),
    "inventory-acquire": (1262, 4607, 0.273931),
    "inventory-transfer": (481, 7749, 0.062073),
    "inventory-basic-truth": (2322, 5525, 0.420271),
    "inventory-with-truth": (2876, 6052, 0.475215),
    "item-identification": (451, 6037, 0.074706),
    "item-identification-success": (449, 6072, 0.073946),
    "item-identification-reroll": (377, 6508, 0.057929),
    "item-effect": (873, 6609, 0.132093),
    "item-curse-removal": (609, 6641, 0.091703),
    "paid-reroll": (385, 3953, 0.097394),
    "adventure-close": (354, 4766, 0.074276),
}

RENDER_DOCUMENTED_SNAPSHOTS = {
    "ordinary mutations": RENDER_METRIC_SNAPSHOTS["scene-set"],
    "inventory-change": RENDER_METRIC_SNAPSHOTS["inventory-with-truth"],
    "item-identification": RENDER_METRIC_SNAPSHOTS["item-identification"],
    "item-identification-reroll": RENDER_METRIC_SNAPSHOTS["item-identification-reroll"],
    "item-effect": RENDER_METRIC_SNAPSHOTS["item-effect"],
    "item-curse-removal": RENDER_METRIC_SNAPSHOTS["item-curse-removal"],
    "paid-reroll": RENDER_METRIC_SNAPSHOTS["paid-reroll"],
    "adventure-close": RENDER_METRIC_SNAPSHOTS["adventure-close"],
}


def truth_from_card(card: str) -> dict:
    wrapped = ("### Item Truth Registry\n\n" + card + "\n\n### Item Effect Ledger\n\nnone\n\n"
               "### Secret Facts\n\nnone\n\n### Clocks\n\nnone\n\n### NPC Intentions\n\nnone\n\n### Plans\n\nnone")
    return next(iter(parse_item_truth_registry(wrapped, "test").values()))


def item_from_card(card: str) -> dict:
    return next(iter(parse_items(card, "test").values()))


def write_intent(fixture: Fixture, transaction_id: str, *, mutations: list[dict] | None = None,
                 mechanic: dict | None = None, new_items: list[dict] | None = None,
                 item_truths: list[dict] | None = None, transition: dict | None = None) -> None:
    result = validate(fixture.root, turn=True, check_transactions=False)
    folder = fixture.root / "transactions" / transaction_id
    folder.mkdir(exist_ok=True)
    intent: dict[str, object] = {
        "schema_version": 1,
        "expected_configuration_revision": result["configuration_revision"],
        "expected_save_revision": result["save_revision"],
        "reason": "renderer regression test",
        "transition": transition or {"kind": "ordinary", "summary": "test-transition"},
        "mutations": mutations or [],
    }
    if mechanic is not None:
        intent["mechanic"] = mechanic
    if new_items is not None:
        intent["new_items"] = new_items
    if item_truths is not None:
        intent["item_truths"] = item_truths
    (folder / "intent.json").write_text(json.dumps(intent, ensure_ascii=False), encoding="utf-8", newline="\n")


class StateRenderTests(unittest.TestCase):
    def assert_render_metrics(self, result: dict, operation: str, snapshot: str) -> None:
        self.assertGreater(result["candidate_bytes"], 0)
        self.assertLess(result["intent_bytes"], result["candidate_bytes"])
        self.assertLessEqual(result["write_ratio"], RENDER_RATIO_LIMITS[operation])
        self.assertEqual(
            (result["intent_bytes"], result["candidate_bytes"], result["write_ratio"]),
            RENDER_METRIC_SNAPSHOTS[snapshot],
        )

    def test_begin_is_idempotent_and_rejects_other_unfinished_transaction(self) -> None:
        fixture = Fixture("playing")
        try:
            self.assertEqual(begin(fixture.root, "00000001")["status"], "open")
            self.assertEqual(begin(fixture.root, "00000001")["status"], "open")
            with self.assertRaisesRegex(ValidationError, "Another unfinished transaction"):
                begin(fixture.root, "00000002")
            with self.assertRaisesRegex(ValidationError, "Unfinished transaction"):
                validate(fixture.root)
        finally:
            fixture.close()

    def test_model_facing_facades_resolve_and_commit(self) -> None:
        fixture = Fixture("playing")
        try:
            rolled = resolve_check(
                fixture.root, "00000001", "roll-1", "1d20+2", "normal", 12
            )
            self.assertEqual(rolled["id"], "roll-1")
            self.assertTrue((fixture.root / "transactions" / "00000001" / "rolls.json").is_file())
            write_intent(
                fixture, "00000001",
                mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}],
                transition={"kind": "damage", "actor": "pc-01", "summary": "lost-1-hp"},
            )
            committed = commit_intent(fixture.root, "00000001")
            self.assertEqual(committed["status"], "PASS")
            self.assertEqual(
                (fixture.root / "transactions" / "00000001" / "status").read_text(encoding="ascii").strip(),
                "committed",
            )
            self.assertIn(
                "11 / 12", (fixture.root / "characters" / "pc-01.md").read_text(encoding="utf-8")
            )
            self.assertEqual(commit_intent(fixture.root, "00000001")["save_revision"], 6)
        finally:
            fixture.close()

    def test_rejected_resolve_check_does_not_leave_empty_transaction(self) -> None:
        fixture = Fixture("playing")
        try:
            with self.assertRaisesRegex(ValueError, "expression must use"):
                resolve_check(fixture.root, "00000001", "roll-1", "not-a-roll", "normal", 12)
            self.assertFalse((fixture.root / "transactions" / "00000001").exists())
        finally:
            fixture.close()

    def test_ordinary_render_is_idempotent_and_commits(self) -> None:
        fixture = Fixture("playing")
        try:
            write_intent(fixture, "00000001", mutations=[
                {"op": "hp-delta", "actor": "pc-01", "value": -3},
                {"op": "recent-context-set", "scene": "start", "value": "Герой ранен в первой сцене."},
            ], transition={"kind": "damage", "actor": "pc-01", "summary": "lost-3-hp"})
            first = render(fixture.root, "00000001")
            second = render(fixture.root, "00000001")
            self.assertFalse(first["idempotent"])
            self.assertTrue(second["idempotent"])
            self.assertEqual(first["files"], second["files"])
            self.assert_render_metrics(first, "ordinary", "ordinary-combined")
            folder = fixture.root / "transactions" / "00000001"
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)
            self.assertIn("9 / 12", (fixture.root / "characters" / "pc-01.md").read_text(encoding="utf-8"))
            self.assertEqual(validate(fixture.root)["status"], "PASS")
            session = build_context(fixture.root, "session")
            self.assertEqual(
                session["data"]["player_visible"]["scene"]["recent_context"],
                "Герой ранен в первой сцене.",
            )
            self.assertIn("kind=damage", session["data"]["player_visible"]["last_transition"])
            self.assertNotIn("Currency Events", str(session["data"]))
            self.assertNotIn("Inventory Events", str(session["data"]))
            with self.assertRaisesRegex(ValidationError, "open or rolled"):
                render(fixture.root, "00000001")
        finally:
            fixture.close()

    def test_recent_context_render_boundary(self) -> None:
        fixture = Fixture("playing")
        try:
            write_intent(fixture, "00000001", mutations=[
                {"op": "recent-context-set", "scene": "start", "value": "x" * RECENT_CONTEXT_MAX_CHARS},
            ])
            result = render(fixture.root, "00000001")
            self.assertGreater(result["candidate_bytes"], 0)
            self.assertLess(result["intent_bytes"], result["candidate_bytes"])
        finally:
            fixture.close()

        for mutation in (
            {"op": "recent-context-set", "scene": "start",
             "value": "x" * (RECENT_CONTEXT_MAX_CHARS + 1)},
            {"op": "scene-set", "scene": "start", "field": "Recent context",
             "value": "x" * (RECENT_CONTEXT_MAX_CHARS + 1)},
        ):
            fixture = Fixture("playing")
            try:
                write_intent(fixture, "00000001", mutations=[mutation])
                with self.assertRaisesRegex(
                    ValidationError,
                    rf"Recent context exceeds {RECENT_CONTEXT_MAX_CHARS} characters: SAVE\.md",
                ):
                    render(fixture.root, "00000001")
            finally:
                fixture.close()

    def test_ordinary_mutation_metric_matrix(self) -> None:
        mutations = {
            "scene-set": {"op": "scene-set", "scene": "start", "field": "Location", "value": "новое место"},
            "recent-context-set": {"op": "recent-context-set", "scene": "start", "value": "краткий итог"},
            "hp-delta": {"op": "hp-delta", "actor": "pc-01", "value": -1},
            "temporary-hp-set": {"op": "temporary-hp-set", "actor": "pc-01", "value": 2},
            "character-field-set": {"op": "character-field-set", "actor": "pc-01",
                                    "section": "Abilities and Proficiencies", "field": "Strength", "value": "8"},
            "resource-set": {"op": "resource-set", "actor": "pc-01", "resource": "Тестовый ресурс",
                             "value": "1 / 1"},
            "condition-add": {"op": "condition-add", "actor": "pc-01", "condition": "Тестовое состояние"},
            "condition-remove": {"op": "condition-remove", "actor": "pc-01", "condition": "Тестовое состояние"},
            "active-combat-set": {"op": "active-combat-set", "field": "Status", "value": "inactive"},
            "world-consequence-add": {"op": "world-consequence-add", "value": "Проверочное последствие."},
        }
        for name, mutation in mutations.items():
            with self.subTest(operation=name):
                fixture = Fixture("playing")
                try:
                    if name == "condition-remove":
                        path = fixture.root / "characters" / "pc-01.md"
                        before = path.read_text(encoding="utf-8")
                        after = before.replace(
                            "## Conditions and Effects\n\nnone",
                            "## Conditions and Effects\n\n- Тестовое состояние",
                        )
                        path.write_text(after, encoding="utf-8", newline="\n")
                        save_path = fixture.root / "SAVE.md"
                        save_path.write_text(
                            save_path.read_text(encoding="utf-8").replace(sha(before), sha(after)),
                            encoding="utf-8",
                            newline="\n",
                        )
                    write_intent(fixture, "00000001", mutations=[mutation])
                    result = render(fixture.root, "00000001")
                    self.assert_render_metrics(result, "ordinary", name)
                finally:
                    fixture.close()

    def test_inventory_acquire_and_transfer_are_rendered(self) -> None:
        fixture = Fixture("playing", party=2, included=(1, 2))
        try:
            potion = item_from_card(item_card("healing-potion", 1))
            write_intent(fixture, "00000001", mechanic={"type": "inventory-change", "operations": [
                {"actor": "pc-01", "op": "acquire", "item": "healing-potion", "quantity_change": 3, "peer": None},
            ]}, new_items=[potion])
            folder = fixture.root / "transactions" / "00000001"
            result = render(fixture.root, "00000001")
            self.assert_render_metrics(result, "inventory-change", "inventory-acquire")
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)
            self.assertIn("- Quantity: 3", (fixture.root / "characters" / "pc-01.md").read_text(encoding="utf-8"))

            write_intent(fixture, "00000002", mechanic={"type": "inventory-change", "operations": [
                {"actor": "pc-01", "op": "transfer-out", "item": "healing-potion", "quantity_change": -2, "peer": "pc-02"},
                {"actor": "pc-02", "op": "transfer-in", "item": "healing-potion", "quantity_change": 2, "peer": "pc-01"},
            ]})
            folder = fixture.root / "transactions" / "00000002"
            result = render(fixture.root, "00000002")
            self.assert_render_metrics(result, "inventory-change", "inventory-transfer")
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)
            self.assertIn("- Quantity: 1", (fixture.root / "characters" / "pc-01.md").read_text(encoding="utf-8"))
            self.assertIn("- Quantity: 2", (fixture.root / "characters" / "pc-02.md").read_text(encoding="utf-8"))
            self.assertEqual(validate(fixture.root)["status"], "PASS")
        finally:
            fixture.close()

    @mock.patch("dice.secrets.randbelow", return_value=10)
    def test_identification_success_uses_recorded_roll_and_truth(self, _randbelow) -> None:
        fixture = Fixture("playing")
        try:
            public = item_from_card(item_card("item-0001", stackable=False, equippable=True, slot="ring",
                                              category="accessory", modifiers="hidden",
                                              identification="unidentified", enchanted="unknown"))
            truth = truth_from_card(item_truth_card())
            write_intent(fixture, "00000001", mechanic={"type": "inventory-change", "operations": [
                {"actor": "pc-01", "op": "acquire", "item": "item-0001", "quantity_change": 1, "peer": None},
            ]}, new_items=[public], item_truths=[truth])
            folder = fixture.root / "transactions" / "00000001"
            setup = render(fixture.root, "00000001")
            self.assert_render_metrics(setup, "inventory-change", "inventory-basic-truth")
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)

            roll_once(fixture.root, fixture.root / "transactions" / "00000002", "roll-1", "1d20+3", "normal", 1,
                      None, "pc-01", "r-1", check_type="item-identification")
            write_intent(fixture, "00000002", mechanic={
                "type": "item-identification", "mode": "check", "actor": "pc-01", "item": "item-0001",
                "approach": "arcana-study", "check": "Интеллект (Магия)", "modifier": 3, "dc": 1,
                "outcome": "success", "resolution": "r-1",
            })
            folder = fixture.root / "transactions" / "00000002"
            result = render(fixture.root, "00000002")
            self.assert_render_metrics(
                result, "item-identification", "item-identification-success"
            )
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)
            result = (fixture.root / "characters" / "pc-01.md").read_text(encoding="utf-8")
            self.assertIn("- Identification status: identified", result)
            self.assertIn("op=identify-success", result)
            self.assertEqual(validate(fixture.root)["status"], "PASS")
        finally:
            fixture.close()

    def test_item_effect_and_automatic_curse_removal(self) -> None:
        fixture = Fixture("playing")
        try:
            effect = effect_definition(activates_curse=True)
            public = item_from_card(item_card("item-0001", stackable=False, equippable=True, slot="ring",
                                              category="accessory", modifiers="hidden",
                                              identification="unidentified", enchanted="unknown"))
            truth = truth_from_card(item_truth_card(cursed="yes", binding="equipped", removal_mode="automatic",
                                                    removal_rule="Обряд очищения снимает проклятие.",
                                                    removal_scope="actor", effects=[effect]))
            write_intent(fixture, "00000001", mechanic={"type": "inventory-change", "operations": [
                {"actor": "pc-01", "op": "acquire", "item": "item-0001", "quantity_change": 1, "peer": None},
            ]}, new_items=[public], item_truths=[truth])
            folder = fixture.root / "transactions" / "00000001"
            setup = render(fixture.root, "00000001")
            self.assert_render_metrics(setup, "inventory-change", "inventory-with-truth")
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)

            operation = {"actor": "pc-01", "op": "equip", "item": "item-0001", "quantity_change": 0, "peer": None}
            mechanic = {"type": "item-effect", "actor": "pc-01", "item": "item-0001", "effect": "effect-01",
                        "trigger": "equip", "mode": "automatic", "modifier": None, "outcome": "automatic",
                        "resolution": "none", "application": effect["automatic_effect"],
                        "hint": effect["automatic_hint"], "inventory_operations": [operation]}
            write_intent(fixture, "00000002", mechanic=mechanic, mutations=[
                {"op": "condition-add", "actor": "pc-01", "condition": "Неясный признак: По коже проходит едва заметная дрожь."},
            ])
            folder = fixture.root / "transactions" / "00000002"
            result = render(fixture.root, "00000002")
            self.assert_render_metrics(result, "item-effect", "item-effect")
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)

            removal = {"type": "item-curse-removal", "mode": "automatic", "actor": "pc-01", "item": "item-0001",
                       "outcome": "success", "approach": "cleansing-rite",
                       "automatic_rule": "Обряд очищения снимает проклятие."}
            write_intent(fixture, "00000003", mechanic=removal, mutations=[
                {"op": "condition-remove", "actor": "pc-01", "condition": "Неясный признак: По коже проходит едва заметная дрожь."},
            ])
            folder = fixture.root / "transactions" / "00000003"
            result = render(fixture.root, "00000003")
            self.assert_render_metrics(result, "item-curse-removal", "item-curse-removal")
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)
            self.assertEqual(validate(fixture.root)["status"], "PASS")
        finally:
            fixture.close()

    @mock.patch("dice.secrets.randbelow", return_value=10)
    def test_identification_reroll_preserves_check_and_charges_fee(self, _randbelow) -> None:
        fixture = Fixture("playing")
        try:
            public = item_from_card(item_card("item-0001", stackable=False, equippable=True, slot="ring",
                                              category="accessory", modifiers="hidden",
                                              identification="unidentified", enchanted="unknown"))
            truth = truth_from_card(item_truth_card())
            write_intent(fixture, "00000001", mechanic={"type": "inventory-change", "operations": [
                {"actor": "pc-01", "op": "acquire", "item": "item-0001", "quantity_change": 1, "peer": None},
            ]}, new_items=[public], item_truths=[truth])
            folder = fixture.root / "transactions" / "00000001"
            render(fixture.root, "00000001")
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)

            roll_once(fixture.root, fixture.root / "transactions" / "00000002", "roll-1", "1d20+3", "normal", 100,
                      None, "pc-01", "r-1", check_type="item-identification")
            write_intent(fixture, "00000002", mechanic={
                "type": "item-identification", "mode": "check", "actor": "pc-01", "item": "item-0001",
                "approach": "arcana-study", "check": "Интеллект (Магия)", "modifier": 3, "dc": 100,
                "outcome": "failure", "resolution": "r-1",
            })
            folder = fixture.root / "transactions" / "00000002"
            identification = render(fixture.root, "00000002")
            self.assert_render_metrics(
                identification, "item-identification", "item-identification"
            )
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)

            roll_once(fixture.root, fixture.root / "transactions" / "00000003", "roll-2", "1d20+3", "normal", 100,
                      "00000002", "pc-01", "r-1")
            write_intent(fixture, "00000003", mechanic={
                "type": "item-identification-reroll", "origin_transaction": "00000002", "actor": "pc-01",
                "item": "item-0001", "resolution": "r-1", "outcome": "failure",
            })
            folder = fixture.root / "transactions" / "00000003"
            result = render(fixture.root, "00000003")
            self.assert_render_metrics(
                result, "item-identification-reroll", "item-identification-reroll"
            )
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)
            sheet = (fixture.root / "characters" / "pc-01.md").read_text(encoding="utf-8")
            self.assertIn("kind=reroll-fee; gp=-10", sheet)
            self.assertIn("reroll-of=00000002", (fixture.root / "SAVE.md").read_text(encoding="utf-8"))
            self.assertEqual(validate(fixture.root)["status"], "PASS")
        finally:
            fixture.close()

    @mock.patch("dice.secrets.randbelow", return_value=10)
    def test_paid_reroll_and_adventure_close(self, _randbelow) -> None:
        fixture = Fixture("playing")
        try:
            origin_resolution(fixture, income=12)
            roll_once(fixture.root, fixture.root / "transactions" / "00000002", "roll-2", "1d20", "normal", 12,
                      "00000001", "pc-01", "r-1")
            write_intent(fixture, "00000002", mechanic={
                "type": "paid-reroll", "origin_transaction": "00000001", "actor": "pc-01",
                "resolution": "r-1", "new_outcome_gp_effect": 0, "new_outcome_gp_reason": "no income",
            })
            folder = fixture.root / "transactions" / "00000002"
            result = render(fixture.root, "00000002")
            self.assert_render_metrics(result, "paid-reroll", "paid-reroll")
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)
            sheet = (fixture.root / "characters" / "pc-01.md").read_text(encoding="utf-8")
            self.assertIn("kind=origin-reversal; gp=-12", sheet)
            self.assertIn("kind=reroll-fee; gp=-10", sheet)
        finally:
            fixture.close()

        fixture = Fixture("playing")
        try:
            adventure_path = fixture.root / "adventures" / "0001.md"
            adventure = adventure_path.read_text(encoding="utf-8")
            adventure = adventure.replace("items=none | markers=none", "items=healing-potion:2 | markers=reward-one", 1)
            adventure = adventure.replace("## Reward Items\n\nnone",
                                          "## Reward Items\n\n" + reward_item_card("healing-potion"))
            adventure_path.write_text(adventure, encoding="utf-8", newline="\n")
            save_path = fixture.root / "SAVE.md"
            save = save_path.read_text(encoding="utf-8")
            save_path.write_text(save.replace(
                re.findall(r"(?m)^- Active adventure sha256: ([0-9a-f]{64})$", save)[0], sha(adventure)),
                encoding="utf-8", newline="\n")
            write_intent(fixture, "00000001", mechanic={
                "type": "adventure-close", "adventure_id": "0001", "result": "success",
            }, mutations=[{"op": "workflow-stage-set", "value": "between-adventures"}])
            folder = fixture.root / "transactions" / "00000001"
            result = render(fixture.root, "00000001")
            self.assert_render_metrics(result, "adventure-close", "adventure-close")
            prepare(fixture.root, folder)
            apply_or_recover(fixture.root, folder)
            result = validate(fixture.root)
            self.assertEqual(result["workflow_stage"], "between-adventures")
            self.assertEqual(result["completed_adventures"], 1)
            sheet = (fixture.root / "characters" / "pc-01.md").read_text(encoding="utf-8")
            self.assertIn("- Quantity: 2", sheet)
            self.assertIn("- Reward marker ID: reward-one", sheet)
        finally:
            fixture.close()

    def test_stale_context_and_manual_render_edits_fail_closed(self) -> None:
        fixture = Fixture("playing")
        try:
            write_intent(fixture, "00000001", mutations=[
                {"op": "hp-delta", "actor": "pc-01", "value": -1},
            ])
            intent_path = fixture.root / "transactions" / "00000001" / "intent.json"
            intent = json.loads(intent_path.read_text(encoding="utf-8"))
            intent["expected_save_revision"] -= 1
            intent_path.write_text(json.dumps(intent, ensure_ascii=False), encoding="utf-8", newline="\n")
            with self.assertRaisesRegex(ValidationError, "stale context"):
                render(fixture.root, "00000001")
            write_intent(fixture, "00000001", mutations=[
                {"op": "hp-delta", "actor": "pc-01", "value": -1},
            ])
            render(fixture.root, "00000001")
            proposal = fixture.root / "transactions" / "00000001" / "proposal.json"
            proposal.write_bytes(proposal.read_bytes() + b" ")
            with self.assertRaisesRegex(ValidationError, "changed manually"):
                render(fixture.root, "00000001")
        finally:
            fixture.close()

    def test_nested_intent_fields_and_mechanic_fields_are_exact(self) -> None:
        fixture = Fixture("playing")
        try:
            item = item_from_card(item_card("item-0001", 1))
            item["raw_patch"] = "forbidden"
            mechanic = {"type": "inventory-change", "operations": [
                {"actor": "pc-01", "op": "acquire", "item": "item-0001", "quantity_change": 1, "peer": None},
            ]}
            write_intent(fixture, "00000001", mechanic=mechanic, new_items=[item])
            with self.assertRaisesRegex(ValidationError, "Invalid or duplicate new item"):
                render(fixture.root, "00000001")

            item.pop("raw_patch")
            mechanic["raw_patch"] = "forbidden"
            write_intent(fixture, "00000001", mechanic=mechanic, new_items=[item])
            with self.assertRaisesRegex(ValidationError, "Invalid inventory-change mechanic fields"):
                render(fixture.root, "00000001")
        finally:
            fixture.close()


if __name__ == "__main__":
    unittest.main()

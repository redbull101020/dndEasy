"""Regression coverage for sealed checks, retry and paid reroll eligibility."""
from __future__ import annotations

from contextlib import closing
import json
import unittest
from unittest import mock

import state_commit as commit
from state_render import render
from test_state_render import write_intent
from test_validate_runtime import Fixture, acquire_unknown_item, line, sha, transaction
from v4_core import ValidationError


class DurableRollTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture("playing")
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        self.package = self.root / "transactions" / "00000001"
        self.sheet = self.root / "characters" / "pc-01.md"

    def first(self, **kwargs):
        return commit.resolve_check(self.root, "00000001", "roll-1", "1d20+2", "normal", 14, **kwargs)

    def scene(self, **kwargs):
        roll = self.first(**kwargs)
        write_intent(self.fixture, "00000001", transition={"kind": "test"}, mutations=[
            {"op": "recent-context-set", "scene": "start", "value": "След пропадает на камнях."}])
        commit.commit_intent(self.root, "00000001")
        return roll

    def reroll(self, **overrides):
        params = dict(expression="1d20+2", mode="normal", dc=14, actor="pc-01", resolution="r-1",
                      reroll_origin="00000001", check_type="paid-reroll")
        return commit.resolve_check(self.root, "00000002", "roll-2", **{**params, **overrides})

    def fee(self):
        return {"type": "paid-reroll", "origin_transaction": "00000001", "actor": "pc-01",
                "resolution": "r-1", "new_outcome_gp_effect": 0, "new_outcome_gp_reason": "Без дохода"}

    def test_first_roll_never_takes_an_existing_request_or_temporary_file(self):
        for index, name in enumerate(("intent.json", "proposal.json", "intent.json.tmp-v4", "new/SAVE.md",
                                      "render-pending.json.tmp-v4", "render.json"), 1):
            with self.subTest(name=name), closing(Fixture("playing")) as game:
                tx = f"{index:08d}"
                commit.begin(game.root, tx)
                folder = game.root / "transactions" / tx
                path = folder / name
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b"{}")
                with mock.patch("state_commit.dice_roll", side_effect=AssertionError("unexpected draw")):
                    with self.assertRaisesRegex(ValidationError, "conflict"):
                        commit.resolve_check(game.root, tx, "roll-1", "1d20", "normal", 12, actor="pc-01")
                    with self.assertRaisesRegex(ValidationError, "conflict"):
                        commit.roll_once(game.root, folder, "roll-1", "1d20", "normal", 12, None, "pc-01", "r-1")
                self.assertEqual(path.read_bytes(), b"{}")
                self.assertFalse((folder / "roll-01.json").exists())

    def test_reserved_empty_package_allows_draw_and_retry_after_intent(self):
        commit.begin(self.root, "00000001")
        result = self.first()
        write_intent(self.fixture, "00000001")
        with mock.patch("state_commit.dice_roll", side_effect=AssertionError("redraw")):
            self.assertEqual(self.first(), result)
        self.assertEqual(commit.commit_intent(self.root, "00000001")["status"], "PASS")

    def test_paid_check_cannot_capture_interrupted_render(self):
        from test_v43_recovery import interrupt_before_replace

        self.scene()
        tx = "00000002"
        folder = self.root / "transactions" / tx
        commit.begin(self.root, tx)
        write_intent(self.fixture, tx, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        with interrupt_before_replace(folder / "proposal.json"):
            commit.commit_intent(self.root, tx)
        before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
        with mock.patch("state_commit.dice_roll", side_effect=AssertionError("paid draw")):
            with self.assertRaisesRegex(ValidationError, "conflict"):
                self.reroll()
        self.assertEqual({p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}, before)
        self.assertEqual(commit.commit_intent(self.root, tx)["save_revision"], 7)
        self.assertEqual(commit.gp(self.sheet.read_bytes()), 20)

    def test_legacy_paid_collision_reports_inspection_without_writing(self):
        from diagnostics import diagnose
        from test_v43_recovery import interrupt_before_replace

        self.scene()
        tx = "00000002"
        folder = self.root / "transactions" / tx
        write_intent(self.fixture, tx, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        with interrupt_before_replace(folder / "proposal.json"):
            commit.commit_intent(self.root, tx)
        # Recreate the old writer's mixed package with real sealed dice.
        draft = {p: p.read_bytes() for p in folder.iterdir()}
        for path in draft:
            path.unlink()
        result = self.reroll()
        for path, data in draft.items():
            path.write_bytes(data)
        before = {p: p.read_bytes() for p in folder.iterdir()}
        report = diagnose(self.root)
        self.assertEqual((report["action"], report["code"]), ("inspect-receipt", "CONFLICT"))
        self.assertFalse(report["can_continue"])
        self.assertEqual(self.reroll(), result)
        self.assertEqual({p: p.read_bytes() for p in folder.iterdir()}, before)
        with self.assertRaises(ValidationError):
            commit.abort(self.root, folder, "Отмена")

    def test_paid_result_cannot_be_aborted_or_drawn_again(self):
        self.scene()
        result = self.reroll()
        folder = self.package.with_name("00000002")
        receipt = (folder / "roll-01.json").read_bytes()
        with self.assertRaisesRegex(ValidationError, "reroll"):
            commit.abort(self.root, folder, "Отмена")
        self.assertFalse((folder / "abort.json").exists())
        with mock.patch("state_commit.dice_roll", side_effect=AssertionError("second draw")):
            with self.assertRaises(ValidationError):
                commit.resolve_check(self.root, "00000003", "roll-3", "1d20+2", "normal", 14,
                                     "00000001", "pc-01", "r-1")
            self.assertEqual(self.reroll(), result)
            write_intent(self.fixture, folder.name, mechanic=self.fee())
            commit.commit_intent(self.root, folder.name)
            self.assertTrue(commit.commit_intent(self.root, folder.name)["replayed"])
        self.assertEqual((folder / "roll-01.json").read_bytes(), receipt)
        self.assertEqual(self.sheet.read_bytes().count(b"kind=reroll-fee; gp=-10"), 1)

    def test_identification_reroll_must_finish_with_its_original_dice(self):
        acquire_unknown_item(self.fixture)
        commit.resolve_check(self.root, "00000002", "roll-1", "1d20+3", "normal", 100, actor="pc-01",
                             resolution="r-1", check_type="item-identification")
        write_intent(self.fixture, "00000002", mechanic={
            "type": "item-identification", "mode": "check", "actor": "pc-01", "item": "item-0001",
            "approach": "arcana-study", "check": "Интеллект (Магия)", "modifier": 3, "dc": 100,
            "outcome": "failure", "resolution": "r-1"})
        commit.commit_intent(self.root, "00000002")
        folder = self.package.with_name("00000003")
        args = (self.root, folder.name, "roll-2", "1d20+3", "normal", 100, "00000002", "pc-01", "r-1")
        roll = commit.resolve_check(*args)
        with self.assertRaisesRegex(ValidationError, "reroll"):
            commit.abort(self.root, folder, "Отмена")
        self.assertEqual(commit.resolve_check(*args), roll)
        write_intent(self.fixture, folder.name, mechanic={
            "type": "item-identification-reroll", "origin_transaction": "00000002", "actor": "pc-01",
            "item": "item-0001", "resolution": "r-1", "outcome": "failure"})
        commit.commit_intent(self.root, folder.name)
        self.assertEqual(commit.gp(self.sheet.read_bytes()), 10)

    def test_status_whitespace_cannot_enable_new_dice_for_either_entry(self):
        for stage, status in (("playing", "paused"), ("complete", "ended")):
            for raw in (status, " " + status, status + " ", "\t" + status):
                game = Fixture(stage)
                self.addCleanup(game.close)
                save = game.root / "SAVE.md"
                with self.subTest(raw=raw), mock.patch("state_commit.dice_roll", side_effect=AssertionError("draw")):
                    save.write_bytes(line(save.read_text("utf-8"), "Campaign status", raw).encode())
                    self.assertEqual(commit.validate(game.root)["campaign_status"], status)
                    folder = game.root / "transactions/00000001"
                    with self.assertRaisesRegex(ValidationError, status):
                        commit.resolve_check(game.root, folder.name, "roll-1", "1d20", "normal", 10)
                    with self.assertRaisesRegex(ValidationError, status):
                        commit.roll_once(game.root, folder, "roll-1", "1d20", "normal", 10, None, "pc-01", "r-1")
                    self.assertFalse(folder.exists())

    def test_original_receipt_still_readable_during_pause(self):
        roll = self.scene()
        write_intent(self.fixture, "00000002", mutations=[{"op": "campaign-pause"}])
        commit.commit_intent(self.root, "00000002")
        with mock.patch("state_commit.dice_roll", side_effect=AssertionError("redraw during pause")):
            self.assertEqual(self.first(), roll)

    def test_scene_only_roll_and_paid_reroll_have_verified_audit(self):
        original = self.sheet.read_bytes()
        first = self.scene(actor="pc-01")
        self.assertEqual(original, self.sheet.read_bytes())
        self.assertFalse((self.package / "old" / "characters" / "pc-01.md").exists())
        last = commit.transition((self.root / "SAVE.md").read_bytes())
        expected = {"actor": "pc-01", "roll": "roll-1", "resolution": "r-1", "origin-tx": "00000001",
                    "paid-reroll": "available", "result": "success" if first["total"] >= 14 else "failure",
                    "raw": str(first["rolls"][0]), "modifier": "+2", "total": str(first["total"]), "dc": "14"}
        self.assertEqual({k: last[k] for k in expected}, expected)
        second = self.reroll()
        write_intent(self.fixture, "00000002", mechanic=self.fee())
        commit.commit_intent(self.root, "00000002")
        self.assertEqual(commit.gp(self.sheet.read_bytes()), 10)
        self.assertEqual(commit.transition((self.root / "SAVE.md").read_bytes())["total"], str(second["total"]))
        with mock.patch("state_commit.dice_roll", side_effect=AssertionError("repeat charged twice")):
            self.assertEqual(self.first(), first)
            self.assertEqual(self.reroll(), second)

    def test_public_npc_check_in_solo_party_has_no_payer(self):
        self.scene(actor="none")
        last = commit.transition((self.root / "SAVE.md").read_bytes())
        self.assertEqual(last["actor"], "none")
        self.assertEqual(last["paid-reroll"], "unavailable")
        with mock.patch("state_commit.dice_roll", side_effect=AssertionError("NPC reroll")):
            with self.assertRaises(ValidationError):
                self.reroll()

    def test_different_parameters_are_rejected_before_dice(self):
        self.scene()
        with mock.patch("state_commit.dice_roll", side_effect=AssertionError("reroll called")):
            for change in ({"expression": "1d20+7"}, {"dc": 6}, {"mode": "advantage"}, {"visibility": "dm"},
                           {"check_type": "item-identification-reroll"}, {"actor": "pc-02"}, {"resolution": "r-2"}):
                with self.subTest(change=change), self.assertRaises(ValidationError):
                    self.reroll(**change)
        self.assertFalse((self.root / "transactions" / "00000002").exists())

    def test_character_creation_without_currency_can_roll_but_not_buy_a_reroll(self):
        setup = Fixture("await-characters")
        self.addCleanup(setup.close)
        hero = line(setup.character(1), "Character status", "creating")
        hero = hero.replace("- CP: 0\n- SP: 0\n- EP: 0\n- GP: 20\n- PP: 0", "none")
        setup.update("characters/pc-01.md", hero)
        save = (setup.root / "SAVE.md").read_text(encoding="utf-8")
        setup.update("SAVE.md", save.replace("## Player Characters\n\nnone",
                     f"## Player Characters\n\n- Character: pc-01 | revision: 1 | sha256: {sha(hero)}"))
        args = (setup.root, "00000001", "roll-1", "3d6", "normal", 0)
        roll = commit.resolve_check(*args, actor="pc-01")
        self.assertEqual(roll, commit.resolve_check(*args, actor="pc-01"))
        record = commit.recorded_rolls(setup.root, setup.root / "transactions" / "00000001")
        self.assertEqual(commit.roll_audit(record, "00000001")["paid-reroll"], "unavailable")

    def test_hidden_and_special_checks_cannot_use_general_reroll(self):
        self.scene(visibility="dm")
        with mock.patch("state_commit.dice_roll", side_effect=AssertionError("hidden reroll")):
            with self.assertRaises(ValidationError):
                self.reroll()
        acquire_unknown_item(self.fixture, transaction_id="00000002")
        commit.resolve_check(self.root, "00000003", "roll-3", "1d20+3", "normal", 100, actor="pc-01",
                             resolution="r-3", check_type="item-identification")
        write_intent(self.fixture, "00000003", mechanic={
            "type": "item-identification", "mode": "check", "actor": "pc-01", "item": "item-0001",
            "approach": "arcana-study", "check": "Интеллект (Магия)", "modifier": 3, "dc": 100,
            "outcome": "failure", "resolution": "r-3"})
        commit.commit_intent(self.root, "00000003")
        params = (self.root, "00000004", "roll-4", "1d20+3", "normal", 100, "00000003", "pc-01", "r-3")
        with mock.patch("state_commit.dice_roll", side_effect=AssertionError("wrong reroll type")):
            with self.assertRaisesRegex(ValidationError, "type differs"):
                commit.resolve_check(*params, check_type="paid-reroll")
        commit.resolve_check(*params)
        write_intent(self.fixture, "00000004", mechanic={**self.fee(), "origin_transaction": "00000003", "resolution": "r-3"})
        with self.assertRaisesRegex(ValidationError, "recorded check type"):
            commit.commit_intent(self.root, "00000004")

    def test_legacy_commit_rechecks_reroll_parameters(self):
        self.scene()
        save = line((self.root / "SAVE.md").read_text(encoding="utf-8"), "Save revision", "7")
        save = line(save, "Last transition", "origin-tx=00000001; resolution=r-1; old-roll=roll-1; "
                    "roll=roll-2; paid-reroll=used; reroll-cost=10 GP")
        wrong = {"id": "roll-2", "expression": "1d20+7", "mode": "normal", "rolls": [12], "total": 19, "dc": 14}
        folder = transaction(self.fixture, "00000002", {"SAVE.md": save}, "invalid reroll", self.fee(), [wrong])
        with self.assertRaisesRegex(ValidationError, "same expression"):
            commit.prepare(self.root, folder)

    def test_retry_detects_arithmetic_and_consistent_replacement_before_return(self):
        first = self.first()
        path = self.package / "rolls.json"
        raw = path.read_bytes()
        for total_only in (True, False):
            data = json.loads(raw)
            other = first["rolls"][0] % 20 + 1
            if not total_only:
                data["rolls"][0]["rolls"] = [other]
            data["rolls"][0]["total"] = other + 2
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(total_only=total_only), self.assertRaises(ValidationError):
                self.first()
            write_intent(self.fixture, "00000001")
            with self.assertRaises(ValidationError):
                commit.commit_intent(self.root, "00000001")

    def test_replay_binds_attribution_and_open_revision(self):
        self.first()
        with self.assertRaises(ValidationError):
            self.first(resolution="r-19")
        with self.assertRaises(ValidationError):
            self.first(check_type="item-identification")
        with self.assertRaises(ValidationError):
            self.first(actor="pc-02")
        save = (self.root / "SAVE.md").read_text(encoding="utf-8")
        self.fixture.update("SAVE.md", line(save, "Save revision", "6"))
        with self.assertRaisesRegex(ValidationError, "baseline"):
            self.first()

    def test_manual_transition_cannot_replace_roll_audit(self):
        self.first()
        write_intent(self.fixture, "00000001", transition={"kind": "test", "dc": 6})
        with self.assertRaisesRegex(ValidationError, "conflicts"):
            commit.commit_intent(self.root, "00000001")
        write_intent(self.fixture, "00000001")
        render(self.root, "00000001")
        candidate = self.package / "new" / "SAVE.md"
        candidate.write_text(line(candidate.read_text(encoding="utf-8"), "Last transition", "kind=test"),
                             encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ValidationError, "durable roll audit"):
            commit.check_mechanic(self.root, self.package, commit.load_proposal(self.root, self.package),
                                  {"SAVE.md": candidate.read_bytes()})
        with self.assertRaisesRegex(ValidationError, "outputs changed"):
            commit.prepare(self.root, self.package)

    def test_interrupted_aggregate_resumes_same_receipt_and_no_second_roll(self):
        original = commit.write_durable

        def interrupted(path, data, **kwargs):
            if path.name == "rolls.json":
                path.with_name(path.name + ".tmp-v4").write_bytes(data)
                raise OSError("interrupted")
            original(path, data, **kwargs)

        with mock.patch("state_commit.write_durable", side_effect=interrupted), self.assertRaises(OSError):
            self.first()
        saved = json.loads((self.package / "roll-01.json").read_bytes())["event"]["roll"]
        with mock.patch("state_commit.dice_roll", side_effect=AssertionError("silent repeat")):
            self.assertEqual(self.first(), saved)
        self.assertEqual((self.package / "status").read_bytes(), b"rolled\n")

    def test_multi_roll_package_replays_original_dice_and_audits_each(self):
        first = self.first()
        second = commit.resolve_check(self.root, "00000001", "roll-2", "2d6", "normal", 0)
        self.assertEqual(self.first(), first)
        write_intent(self.fixture, "00000001")
        commit.commit_intent(self.root, "00000001")
        last = commit.transition((self.root / "SAVE.md").read_bytes())
        self.assertEqual(last["roll2-total"], str(second["total"]))
        self.assertEqual(last["paid-reroll"], "unavailable")
        self.assertEqual(self.first(), first)

    def test_completed_retry_uses_committed_receipt(self):
        self.scene()
        path = self.package / "rolls.json"
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValidationError, "after preparation"):
            self.first()


if __name__ == "__main__":
    unittest.main()

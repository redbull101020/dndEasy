"""Integrity of the campaign's historical receipts during transfer and replay."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from runtime_model import ValidationError, WriterBusy
import snapshot
from diagnostics import diagnose
from state_commit import _manifest_bytes, abort, apply_or_recover, begin, commit_intent, prepare, resolve_check
from state_render import render
from test_state_render import write_intent
from test_v43_recovery import interrupt_before_replace
from test_v432_workshops import adventure, hero, initial, intent, lore, settings, story
from test_validate_runtime import Fixture, ROOT, change_character_and_save, line, sha, transaction
import transaction_store
from v4_core import validate
from workshop_render import preview, submit


class TransferIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture("playing")
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.destination = Path(temp.name) / "snapshot"

    def commit(self, identifier):
        write_intent(self.fixture, identifier, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        commit_intent(self.root, identifier)
        return self.root / "transactions" / identifier

    def template(self):
        clean = Fixture()
        self.addCleanup(clean.close)
        for name in snapshot.PACKAGE_FILES:
            target = clean.root / name
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((ROOT / name).read_bytes())
        return clean.root

    def round_trip(self):
        restored = self.destination.with_name("restored")
        snapshot.create_snapshot(self.root, self.destination)
        snapshot.restore_snapshot(self.template(), self.destination, restored)
        self.assertEqual(validate(self.root), validate(restored))
        self.assertFalse(list(restored.rglob("*.tmp-v4")))
        return restored

    def interrupted(self, tx, name):
        folder = self.root / "transactions" / tx
        write_intent(self.fixture, tx, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        with interrupt_before_replace(folder / name):
            commit_intent(self.root, tx)
        return folder, folder / (name + ".tmp-v4")

    def test_old_cancelled_paid_repeat_blocks_new_draw_even_after_transfer(self):
        tx, repeat = "00000001", "00000002"
        resolve_check(self.root, tx, "roll-1", "1d20", "normal", 12, actor="pc-01")
        write_intent(self.fixture, tx)
        commit_intent(self.root, tx)
        result = resolve_check(self.root, repeat, "roll-2", "1d20", "normal", 12, tx, "pc-01", "r-1")
        folder = self.root / "transactions" / repeat
        # Simulate a V4.2.2 cancellation whose status publication was interrupted.
        with interrupt_before_replace(folder / "status"):
            transaction_store.write_abort(self.root, folder, {"reason": "Отмена", "rolls": [result]})
        self.assertEqual(diagnose(self.root)["action"], "retry-abort")
        abort(self.root, folder, "Отмена")
        for root in (self.root, self.round_trip()):
            self.assertTrue(abort(root, root / "transactions" / repeat, "Отмена")["replayed"])
            with patch("state_commit.dice_roll", side_effect=AssertionError("extra paid draw")):
                with self.assertRaisesRegex(ValidationError, "reroll"):
                    resolve_check(root, "00000003", "roll-3", "1d20", "normal", 12, tx, "pc-01", "r-1")
            self.assertFalse((root / "transactions/00000003").exists())
            self.assertEqual(validate(root)["save_revision"], 6)

    def legacy_sheet(self, *, separator=" ", status="ready", features=None):
        sheet = self.root / "characters/pc-01.md"
        raw = sheet.read_text("utf-8")
        changed = raw.replace("- Character revision: 1", "- Character revision:" + separator + "1")
        changed = changed.replace("- Character status: ready", "- Character status:" + separator + status)
        if status == "dead":
            changed = line(changed, "HP (current / max)", "0 / 12")
        if features:
            changed = changed.replace("## Features\n", "## Features\n\n" + features + "\n")
        sheet.write_bytes(changed.encode())
        save = self.root / "SAVE.md"
        save.write_bytes(save.read_bytes().replace(sha(raw).encode(), sha(changed).encode()))
        self.assertEqual(validate(self.root)["save_revision"], 5)
        return changed

    def test_legacy_character_revision_must_advance_exactly_once(self):
        old = self.legacy_sheet(separator="")
        canonical = old.replace("- Character revision:1", "- Character revision: 1")
        for revision in (1, 3, 2):
            tx = f"{revision:08d}"
            changed = line(line(canonical, "Character revision", str(revision)), "HP (current / max)", "11 / 12")
            pair = change_character_and_save(self.fixture, "pc-01", changed)
            folder = transaction(self.fixture, tx, pair, "Изменение здоровья")
            if revision != 2:
                with self.assertRaisesRegex(ValidationError, "Character revision"):
                    prepare(self.root, folder)
                abort(self.root, folder, "Неверная ревизия")
            else:
                prepare(self.root, folder)
                self.assertEqual(apply_or_recover(self.root, folder)["save_revision"], 6)

    def test_paid_recovery_after_transfer_uses_only_character_metadata_and_currency(self):
        prose = "- GP: 123\n- Character revision: 99\n- Character status: dead"
        old = self.legacy_sheet(separator="\t", features=prose)
        root = self.round_trip()
        game = SimpleNamespace(root=root)
        first, repeat = "00000001", "00000002"
        sheet = root / "characters/pc-01.md"
        resolve_check(root, first, "roll-1", "1d20", "normal", 12, actor="pc-01")
        write_intent(game, first)
        commit_intent(root, first)
        folder = root / "transactions" / repeat
        args = (root, repeat, "roll-2", "1d20", "normal", 12, first, "pc-01", "r-1")
        with interrupt_before_replace(folder / "rolls.json"):
            resolve_check(*args)
        self.assertEqual(diagnose(root)["action"], "recover-roll")
        self.assertEqual(apply_or_recover(root, folder)["status"], "rolled")
        result = resolve_check(*args)
        write_intent(game, repeat, mechanic={"type": "paid-reroll", "origin_transaction": first,
                     "actor": "pc-01", "resolution": "r-1", "new_outcome_gp_effect": 0,
                     "new_outcome_gp_reason": "Без дохода"})
        with interrupt_before_replace(sheet):
            commit_intent(root, repeat)
        self.assertEqual(apply_or_recover(root, folder)["save_revision"], 7)
        self.assertTrue(commit_intent(root, repeat)["replayed"])
        self.assertEqual(resolve_check(*args), result)
        self.assertEqual((folder / "old/characters/pc-01.md").read_bytes(), old.encode())
        updated = sheet.read_text("utf-8")
        self.assertIn(prose, updated)
        self.assertIn("- Character revision: 2\n", updated)
        self.assertIn("- GP: 10\n", updated)
        self.assertEqual(updated.count("kind=reroll-fee; gp=-10"), 1)

    def test_shadowed_dead_character_cannot_draw_after_transfer(self):
        self.legacy_sheet(separator="", status="dead", features="- Character status: ready")
        root = self.round_trip()
        with patch("state_commit.dice_roll", side_effect=AssertionError("dead character rolled")):
            with self.assertRaisesRegex(ValidationError, "ready"):
                resolve_check(root, "00000001", "roll-1", "1d20", "normal", 12, actor="pc-01")
        self.assertFalse((root / "transactions/00000001").exists())

    def test_ready_character_with_extra_spaces_can_recover_the_same_roll(self):
        self.legacy_sheet(separator="  ", status="ready ")
        tx = "00000001"
        folder = self.root / "transactions" / tx
        args = (self.root, tx, "roll-1", "1d20", "normal", 10)
        with interrupt_before_replace(folder / "roll-01.json"):
            resolve_check(*args, actor="pc-01")
        with patch("state_commit.dice_roll", side_effect=AssertionError("second draw")):
            self.assertEqual(apply_or_recover(self.root, folder)["status"], "rolled")
            first = resolve_check(*args, actor="pc-01")
            self.assertEqual(first, resolve_check(*args, actor="pc-01"))
        self.commit(tx)

    def status_change(self, root, op, status):
        tx = "00000001"
        begin(root, tx)
        write_intent(SimpleNamespace(root=root), tx, mutations=[{"op": op}])
        self.assertEqual(commit_intent(root, tx)["campaign_status"], status)
        self.assertTrue(commit_intent(root, tx)["replayed"])
        self.assertEqual(validate(root)["save_revision"], 6)

    def test_pause_after_transfer_accepts_unspaced_save_revision(self):
        save = self.root / "SAVE.md"
        save.write_bytes(save.read_bytes().replace(b"- Save revision: 5", b"- Save revision:5"))
        self.status_change(self.round_trip(), "campaign-pause", "paused")

    def test_resume_after_transfer_accepts_tab_before_status(self):
        save = self.root / "SAVE.md"
        save.write_bytes(save.read_bytes().replace(b"- Campaign status: active", b"- Campaign status:\tpaused"))
        self.status_change(self.round_trip(), "campaign-resume", "active")

    def test_pause_does_not_mask_same_named_lines_outside_metadata(self):
        save = self.root / "SAVE.md"
        old = save.read_text("utf-8").replace("## Active World State\n", "## Active World State\n\n- Updated at: было\n")
        save.write_bytes(old.encode())
        self.assertEqual(validate(self.root)["campaign_status"], "active")
        changed = line(line(line(old, "Save revision", "6"), "Campaign status", "paused"),
                       "Last transition", "kind=campaign-pause").replace("Updated at: было", "Updated at: стало")
        tx = transaction(self.fixture, "00000002", {"SAVE.md": changed}, "Пауза")
        with self.assertRaisesRegex(ValidationError, "cannot modify gameplay"):
            prepare(self.root, tx)
        abort(self.root, tx, "Лишнее изменение")
        self.status_change(self.root, "campaign-pause", "paused")
        self.assertIn("- Updated at: было\n", save.read_text("utf-8"))

    def test_legacy_save_spacing_supports_roll_recovery_and_commit_after_transfer(self):
        original = (self.root / "SAVE.md").read_text("utf-8")
        legacy = line(original, "Save revision", "6").replace("- Save revision: 6", "- Save revision:6")
        legacy = legacy.replace("- Campaign configuration revision: 2", "- Campaign configuration revision:\t2")
        folder = transaction(self.fixture, "00000001", {"SAVE.md": legacy}, "Старый формат")
        prepare(self.root, folder)
        apply_or_recover(self.root, folder)
        restored = self.round_trip()
        self.assertEqual((restored / "SAVE.md").read_bytes(), legacy.encode())
        for root in (self.root, restored):
            tx = "00000002"
            folder = root / "transactions" / tx
            result = resolve_check(root, tx, "roll-1", "1d20", "normal", 10, actor="pc-01")
            self.assertEqual(apply_or_recover(root, folder)["status"], "rolled")
            self.assertEqual(resolve_check(root, tx, "roll-1", "1d20", "normal", 10, actor="pc-01"), result)
            write_intent(SimpleNamespace(root=root), tx, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
            self.assertEqual(commit_intent(root, tx)["save_revision"], 7)
            self.assertTrue(apply_or_recover(root, folder)["replayed"])
            self.assertEqual((folder / "old/SAVE.md").read_bytes(), legacy.encode())

    def cancelled_check(self, tx="00000001"):
        folder = self.root / "transactions" / tx
        resolve_check(self.root, tx, "roll-1", "1d20", "normal", 12, actor="pc-01")
        abort(self.root, folder, "Отмена")
        return folder

    def test_cancelled_roll_binds_current_save_on_replay_and_export(self):
        folder = self.cancelled_check()
        path = self.root / "SAVE.md"
        path.write_bytes(line(path.read_text("utf-8"), "Location", "Новая пристань").encode())
        self.assertEqual(validate(self.root)["save_revision"], 5)
        self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
        with self.assertRaises(ValidationError):
            abort(self.root, folder, "Отмена")
        self.reject("SAVE.md")

    def test_cancelled_roll_binds_save_even_with_matching_snapshot_index(self):
        self.cancelled_check()
        snapshot.create_snapshot(self.root, self.destination)
        save = self.destination / "SAVE.md"
        text = line(save.read_text("utf-8"), "Location", "Чужая сцена")
        save.write_bytes(text.encode())
        index = self.destination / snapshot.INDEX
        data = json.loads(index.read_bytes())
        data["sha256"]["SAVE.md"] = sha(text)
        index.write_bytes(json.dumps(data).encode())
        restored = self.destination.with_name("restored")
        with self.assertRaises(ValidationError):
            snapshot.restore_snapshot(self.template(), self.destination, restored)
        self.assertFalse(restored.exists())

    def test_cancelled_roll_and_later_commit_must_agree_on_older_save(self):
        for tx in ("00000001", "00000003"):
            with self.subTest(tx=tx):
                self.fixture = Fixture("playing")
                self.addCleanup(self.fixture.close)
                self.root = self.fixture.root
                cancelled = self.cancelled_check(tx)
                save = self.root / "SAVE.md"
                save.write_bytes(line(save.read_text("utf-8"), "Location", "Чужая сцена").encode())
                self.commit("00000002")
                self.assertEqual(validate(self.root)["save_revision"], 6)
                self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
                with self.assertRaises(ValidationError):
                    abort(self.root, cancelled, "Отмена")
                self.reject("history")

    def test_cancelled_roll_accepts_partial_apply_and_unrelated_later_roll(self):
        cancelled = self.cancelled_check()
        tx = "00000002"
        write_intent(self.fixture, tx, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        with interrupt_before_replace(self.root / "characters/pc-01.md"):
            commit_intent(self.root, tx)
        self.assertEqual(diagnose(self.root)["action"], "recover")
        self.assertTrue(abort(self.root, cancelled, "Отмена")["replayed"])
        self.assertEqual(apply_or_recover(self.root, cancelled.with_name(tx))["save_revision"], 6)
        self.cancelled_check("00000003")
        self.assertTrue(diagnose(self.round_trip())["can_continue"])

    def test_empty_cancelled_intent_survives_locally_and_preserves_rolls_on_transfer(self):
        for index in range(1, 4):
            tx = f"{index:08d}"
            folder = self.root / "transactions" / tx
            if index == 3:
                roll = resolve_check(self.root, tx, "roll-1", "1d20", "normal", 10, actor="pc-01")
            else:
                begin(self.root, tx)
            (folder / "intent.json").touch(exist_ok=False)
            if index == 2:  # Simulate an existing pre-RC 5 cancellation.
                transaction_store.write_abort(self.root, folder, {"reason": "Отмена", "rolls": []})
            else:
                abort(self.root, folder, "Отмена")
            self.assertTrue(diagnose(self.root)["can_continue"])
        self.commit("00000004")
        restored = self.round_trip()
        self.assertEqual(validate(restored)["save_revision"], 6)
        for index in range(1, 4):
            relative = f"transactions/{index:08d}"
            self.assertEqual((self.root / relative / "intent.json").read_bytes(), b"")
            self.assertFalse((restored / relative / "intent.json").exists())
            replay = abort(restored, restored / relative, "Отмена")
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["rolls"], [roll] if index == 3 else [])
        self.assertEqual((restored / relative / "roll-01.json").read_bytes(),
                         (self.root / relative / "roll-01.json").read_bytes())

    def test_empty_second_draft_can_unblock_recovery_and_transfer(self):
        tx = "00000001"
        write_intent(self.fixture, tx, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        with interrupt_before_replace(self.root / "characters/pc-01.md"):
            commit_intent(self.root, tx)
        other = self.root / "transactions/00000002"
        other.mkdir()
        (other / "intent.json").touch()
        abort(self.root, other, "Отмена")
        self.assertEqual(diagnose(self.root)["action"], "recover")
        self.assertEqual(apply_or_recover(self.root, other.with_name(tx))["save_revision"], 6)
        restored = self.round_trip()
        self.assertTrue(commit_intent(restored, tx)["replayed"])
        self.assertTrue(abort(restored, restored / "transactions" / other.name, "Отмена")["replayed"])
        self.assertEqual(validate(restored)["save_revision"], 6)

    def test_empty_cancelled_request_does_not_hide_an_empty_roll_receipt(self):
        tx = "00000001"
        folder = self.root / "transactions" / tx
        resolve_check(self.root, tx, "roll-1", "1d20", "normal", 10, actor="pc-01")
        (folder / "intent.json").touch()
        abort(self.root, folder, "Отмена")
        (folder / "roll-01.json").write_bytes(b"")
        self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
        with self.assertRaises(ValidationError):
            abort(self.root, folder, "Отмена")
        with self.assertRaises(ValidationError):
            snapshot.create_snapshot(self.root, self.destination)
        self.assertFalse(self.destination.exists())

    def test_empty_file_exemption_is_limited_to_an_unrendered_cancelled_intent(self):
        folder = self.commit("00000001")
        path = folder / "intent.json"
        original = path.read_bytes()
        path.write_bytes(b"")
        with self.assertRaises(ValidationError):
            snapshot.create_snapshot(self.root, self.destination)
        path.write_bytes(original)
        draft = folder.with_name("00000002")
        write_intent(self.fixture, draft.name, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        render(self.root, draft.name)
        abort(self.root, draft, "Отмена")
        (draft / "intent.json").write_bytes(b"")
        self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
        self.assertTrue((draft / "render.json").exists())
        with self.assertRaises(ValidationError):
            snapshot.create_snapshot(self.root, self.destination)

    def test_injected_empty_intent_is_rejected_on_import_even_with_matching_index(self):
        begin(self.root, "00000001")
        folder = self.root / "transactions/00000001"
        abort(self.root, folder, "Отмена")
        snapshot.create_snapshot(self.root, self.destination)
        relative = "transactions/00000001/intent.json"
        (self.destination / relative).touch()
        index = self.destination / snapshot.INDEX
        metadata = json.loads(index.read_bytes())
        metadata["sha256"][relative] = sha("")
        index.write_bytes(json.dumps(metadata).encode())
        restored = self.destination.with_name("restored")
        with self.assertRaises(ValidationError):
            snapshot.restore_snapshot(self.template(), self.destination, restored)
        self.assertFalse(restored.exists())

    def rendered_draft(self, tx):
        write_intent(self.fixture, tx, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        render(self.root, tx)
        return self.root / "transactions" / tx

    def test_rendered_outputs_checked_before_and_after_cancellation(self):
        for index, name in enumerate(("new/SAVE.md", "new/characters/pc-01.md", "proposal.json"), 1):
            with self.subTest(output=name):
                folder = self.rendered_draft(f"{index:08d}")
                path = folder / name
                raw = path.read_bytes()
                for cancelled in (False, True):
                    if cancelled:
                        abort(self.root, folder, "Отмена")
                    path.write_bytes(raw + b" ")
                    with self.assertRaises(ValidationError):
                        abort(self.root, folder, "Отмена")
                    self.assertEqual((folder / "abort.json").exists(), cancelled)
                    self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
                    with self.assertRaises(ValidationError):
                        snapshot.create_snapshot(self.root, self.destination)
                    self.assertFalse(self.destination.exists())
                    self.assertEqual(path.read_bytes(), raw + b" ")
                    path.write_bytes(raw)
                self.assertTrue(abort(self.root, folder, "Отмена")["replayed"])
        restored = self.round_trip()
        self.assertTrue(diagnose(restored)["can_continue"])

    def test_cancelled_render_rejects_damaged_output_on_restore_with_matching_index(self):
        folder = self.rendered_draft("00000001")
        abort(self.root, folder, "Отмена")
        snapshot.create_snapshot(self.root, self.destination)
        name = "transactions/00000001/new/SAVE.md"
        path = self.destination / name
        path.write_bytes(path.read_bytes() + b" ")
        index = self.destination / snapshot.INDEX
        metadata = json.loads(index.read_bytes())
        metadata["sha256"][name] = sha(path.read_text(encoding="utf-8"))
        index.write_bytes(json.dumps(metadata).encode())
        restored = self.destination.with_name("restored")
        with self.assertRaises(ValidationError):
            snapshot.restore_snapshot(self.template(), self.destination, restored)
        self.assertFalse(restored.exists())

    def test_pending_render_checks_published_outputs_alongside_unfinished_write(self):
        folder, temp = self.interrupted("00000001", "new/characters/pc-01.md")
        proposal = folder / "proposal.json"
        raw = proposal.read_bytes()
        proposal.write_bytes(raw + b" ")
        with self.assertRaises(ValidationError):
            abort(self.root, folder, "Отмена")
        self.assertTrue(temp.exists())
        proposal.write_bytes(raw)
        abort(self.root, folder, "Отмена")
        restored = self.round_trip()
        self.assertTrue(abort(restored, restored / "transactions" / folder.name, "Отмена")["replayed"])

    def test_interrupted_rerender_can_cancel_with_both_old_and_planned_outputs(self):
        tx = "00000001"
        folder = self.rendered_draft(tx)
        request = folder / "intent.json"
        data = json.loads(request.read_bytes())
        data["mutations"][0]["value"] = -2
        request.write_bytes(json.dumps(data).encode())
        with interrupt_before_replace(folder / "new/characters/pc-01.md"):
            render(self.root, tx)
        abort(self.root, folder, "Отмена")
        self.assertTrue(diagnose(self.root)["can_continue"])
        restored = self.round_trip()
        self.assertTrue(abort(restored, restored / "transactions" / tx, "Отмена")["replayed"])

    def test_cancelled_draft_temporaries_survive_locally_and_do_not_trap_snapshots(self):
        before = (self.root / "SAVE.md").read_bytes()
        evidence = {}
        for index, name in enumerate(("render-pending.json", "proposal.json", "new/SAVE.md",
                                      "new/characters/pc-01.md", "render.json", "old/SAVE.md",
                                      "old/characters/pc-01.md", "manifest.json"), 1):
            tx = f"{index:08d}"
            with self.subTest(name=name):
                folder, temp = self.interrupted(tx, name)
                evidence[temp] = temp.read_bytes()
                if name == "old/SAVE.md":
                    # A V4.2.2 package may already be cancelled at upgrade time.
                    transaction_store.write_abort(self.root, folder, {"reason": "Отмена", "rolls": []})
                else:
                    self.assertEqual(abort(self.root, folder, "Отмена")["status"], "aborted")
                self.assertTrue(abort(self.root, folder, "Отмена")["replayed"])
        self.assertEqual((self.root / "SAVE.md").read_bytes(), before)
        self.assertTrue(diagnose(self.root)["can_continue"])
        write_intent(self.fixture, "00000010", mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        with interrupt_before_replace(self.root / "characters/pc-01.md"):
            commit_intent(self.root, "00000010")
        self.assertEqual(diagnose(self.root)["action"], "recover")
        self.assertEqual(commit_intent(self.root, "00000010")["save_revision"], 6)
        restored = self.round_trip()
        self.assertEqual({p: p.read_bytes() for p in evidence}, evidence)
        for temp in evidence:
            tx = temp.relative_to(self.root).parts[1]
            self.assertTrue(abort(restored, restored / "transactions" / tx, "Отмена")["replayed"])
        self.assertTrue(commit_intent(restored, "00000010")["replayed"])

    def test_cancelled_workshop_before_publication_and_interrupted_abort(self):
        game = Fixture()
        self.addCleanup(game.close)
        self.root = game.root
        tx = "00000001"
        folder = self.root / "transactions" / tx
        with interrupt_before_replace(folder / "intent.json"):
            submit(self.root, tx, intent(validate(self.root), "campaign-initialize", initial()))
        for name in ("abort.json", "status"):
            with interrupt_before_replace(folder / name):
                abort(self.root, folder, "Отмена")
            self.assertEqual(diagnose(self.root)["action"], "retry-abort")
        abort(self.root, folder, "Отмена")
        self.assertEqual(validate(self.round_trip())["save_revision"], 0)
        self.assertTrue((folder / "intent.json.tmp-v4").exists())

    def test_changed_draft_temp_blocks_abort_and_legacy_export_without_deletion(self):
        for index, name in enumerate(("new/SAVE.md", "old/SAVE.md", "manifest.json"), 1):
            with self.subTest(name=name):
                folder, temp = self.interrupted(f"{index:08d}", name)
                original = temp.read_bytes()
                temp.write_bytes(original + b" ")
                with self.assertRaises(ValidationError):
                    abort(self.root, folder, "Отмена")
                self.assertFalse((folder / "abort.json").exists())
                transaction_store.write_abort(self.root, folder, {"reason": "Отмена", "rolls": []})
                self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
                with self.assertRaises(ValidationError):
                    snapshot.create_snapshot(self.root, self.destination)
                self.assertFalse(self.destination.exists())
                self.assertEqual(temp.read_bytes(), original + b" ")
                temp.write_bytes(original)

    def test_unknown_and_conflicting_temps_are_preserved_and_block_cancellation(self):
        folder, temp = self.interrupted("00000001", "new/SAVE.md")
        for name in ("unexpected", "intent.json", "roll-01.json", "old/SAVE.md"):
            with self.subTest(name=name):
                extra = folder / (name + ".tmp-v4")
                extra.parent.mkdir(exist_ok=True)
                extra.write_bytes(b"{}")
                with self.assertRaises(ValidationError):
                    abort(self.root, folder, "Отмена")
                self.assertTrue(temp.exists())
                self.assertEqual(extra.read_bytes(), b"{}")
                extra.unlink()

    def test_cancelled_roll_is_preserved_across_interrupted_render_and_transfer(self):
        tx = "00000001"
        roll = resolve_check(self.root, tx, "roll-1", "1d20", "normal", 10, actor="pc-01")
        folder, _ = self.interrupted(tx, "new/SAVE.md")
        original = (folder / "roll-01.json").read_bytes()
        self.assertEqual(abort(self.root, folder, "Отмена")["rolls"], [roll])
        restored = self.round_trip()
        copy = restored / "transactions" / tx
        self.assertEqual((copy / "roll-01.json").read_bytes(), original)
        self.assertEqual(abort(restored, copy, "Отмена")["rolls"], [roll])

    def test_import_rejects_even_a_valid_cancelled_temp_in_a_matching_index(self):
        folder, temp = self.interrupted("00000001", "new/SAVE.md")
        abort(self.root, folder, "Отмена")
        snapshot.create_snapshot(self.root, self.destination)
        name = temp.relative_to(self.root).as_posix()
        path = self.destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(temp.read_bytes())
        index = self.destination / snapshot.INDEX
        data = json.loads(index.read_bytes())
        data["sha256"][name] = sha(temp.read_text(encoding="utf-8"))
        index.write_bytes(json.dumps(data).encode())
        restored = self.destination.with_name("restored")
        with self.assertRaisesRegex(ValidationError, "Unexpected transaction entry"):
            snapshot.restore_snapshot(self.template(), self.destination, restored)
        self.assertFalse(restored.exists())

    def reject(self, reason):
        with self.assertRaisesRegex(ValidationError, reason):
            snapshot.create_snapshot(self.root, self.destination)
        self.assertFalse(self.destination.exists())

    def check_invalid_history(self, relative, changes):
        """An index matching the damaged file must not authorize a restore."""
        clean = self.template()
        archive = self.destination.with_name("archive")
        snapshot.create_snapshot(self.root, archive)
        index = archive / snapshot.INDEX
        metadata = json.loads(index.read_bytes())
        for change in changes:
            with self.subTest(relative=relative, change=change):
                raw = json.dumps(change)
                (self.root / relative).write_bytes(raw.encode())
                (archive / relative).write_bytes(raw.encode())
                metadata["sha256"][relative] = sha(raw)
                index.write_bytes(json.dumps(metadata).encode())
                with self.assertRaises(ValidationError):
                    snapshot.create_snapshot(self.root, self.destination)
                self.assertFalse(self.destination.exists())
                with self.assertRaises(ValidationError):
                    snapshot.restore_snapshot(clean, archive, self.destination)
                self.assertFalse(self.destination.exists())

    def test_snapshots_reject_changed_proposal_even_with_consistent_index(self):
        folder = self.commit("00000001")
        path = folder / "proposal.json"
        self.check_invalid_history(path.relative_to(self.root).as_posix(),
                                   [{**json.loads(path.read_bytes()), "reason": "Other"}])

    def test_snapshots_reject_invalid_cancellation_even_with_consistent_index(self):
        begin(self.root, "00000001")
        folder = self.root / "transactions/00000001"
        abort(self.root, folder, "Отмена")
        self.check_invalid_history("transactions/00000001/abort.json", [
            {"reason": " ", "rolls": []}, {"reason": 1, "rolls": []},
            {"reason": "Отмена", "rolls": [], "extra": True},
        ])

    def test_abort_retry_rejects_conflicting_publication(self):
        begin(self.root, "00000001")
        folder = self.root / "transactions/00000001"
        abort(self.root, folder, "Отмена")
        for name in ("abort.json", "status"):
            pending = folder / (name + ".tmp-v4")
            raw = (folder / name).read_bytes()
            pending.write_bytes(raw)
            with self.assertRaises(ValidationError):
                abort(self.root, folder, "Отмена")
            self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
            self.assertEqual(pending.read_bytes(), raw)
            pending.unlink()
        self.assertTrue(abort(self.root, folder, "Отмена")["replayed"])

    def test_final_workshop_prose_cannot_shadow_configuration_metadata(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.root = self.fixture.root
        final = settings()
        final["house_rules"] = "- Configuration revision: 2"
        final["rulings"] = "- Configuration revision: архив"
        for index, (op, data) in enumerate((
                ("campaign-initialize", initial(1)), ("lore-approve", lore()),
                ("characters-approve", {"heroes": [hero("pc-01", "Астра")]}),
                ("story-approve", story()), ("adventure-approve", adventure("pc-01")),
                ("settings-finalize", final)), 1):
            state = validate(self.root)
            tx = f"{index:08d}"
            request = intent(state, op, data)
            self.assertEqual(preview(self.root, intent(state, op, data, False))["save_revision"], index)
            self.assertEqual(submit(self.root, tx, request)["save_revision"], index)
        self.assertEqual(validate(self.root)["workflow_stage"], "playable")
        self.assertTrue(submit(self.root, tx, request)["replayed"])
        self.assertTrue(diagnose(self.root)["can_continue"])
        restored = self.round_trip()
        self.assertTrue(submit(restored, tx, request)["replayed"])
        self.assertEqual((restored / "CAMPAIGN.md").read_bytes(), (self.root / "CAMPAIGN.md").read_bytes())

    def test_metadata_spacing_is_preserved_across_settings_changes_and_transfer(self):
        for i, spacing in enumerate(("3", "  4", " 5 ", "\t6"), 1):
            with self.subTest(spacing=spacing):
                tx = f"{i:08d}"
                self.change_settings(tx, spacing)
                self.assertTrue(diagnose(self.root)["can_continue"])
                self.assertTrue(apply_or_recover(self.root, self.root / "transactions" / tx)["replayed"])
        restored = self.round_trip()
        for i in range(1, 5):
            relative = Path("transactions") / f"{i:08d}"
            self.assertTrue(apply_or_recover(restored, restored / relative)["replayed"])
            for version in ("old", "new"):
                name = relative / version / "CAMPAIGN.md"
                self.assertEqual((restored / name).read_bytes(), (self.root / name).read_bytes())

    def test_duplicate_configuration_revision_inside_metadata_still_fails(self):
        path = self.root / "CAMPAIGN.md"
        key = b"- Configuration revision: 2"
        path.write_bytes(path.read_bytes().replace(key, key + b"\n" + key))
        with self.assertRaisesRegex(ValidationError, "Configuration revision"):
            validate(self.root)
        self.assertFalse(diagnose(self.root)["can_continue"])
        self.reject("Configuration revision")

    def change_settings(self, tx, spacing=None):
        state = validate(self.root)
        revision = str(state["configuration_revision"] + 1)
        text = (self.root / "CAMPAIGN.md").read_text(encoding="utf-8")
        save = (self.root / "SAVE.md").read_text(encoding="utf-8")
        key = "- Configuration revision:"
        previous = next(row for row in text.splitlines() if row.startswith(key))
        number = spacing if spacing is not None else " " + revision
        self.assertEqual(number.strip(), revision)
        campaign = line(text.replace(previous, key + number, 1), "Difficulty", "Высокая")
        folder = transaction(self.fixture, tx, {
            "CAMPAIGN.md": campaign,
            "SAVE.md": line(line(save, "Save revision", str(state["save_revision"] + 1)),
                            "Campaign configuration revision", revision),
        }, "Смена сложности")
        prepare(self.root, folder)
        return apply_or_recover(self.root, folder)

    def change_baseline(self, path):
        receipt = json.loads(path.read_bytes())
        old = receipt["baseline"]["CAMPAIGN.md"]
        receipt["baseline"]["CAMPAIGN.md"] = ("1" if old[0] == "0" else "0") + old[1:]
        raw = _manifest_bytes(receipt)
        self.assertEqual(sum(a != b for a, b in zip(raw, path.read_bytes(), strict=True)), 1)
        path.write_bytes(raw)
        return receipt

    def test_changed_temporary_settings_digest_blocks_abort_and_cancelled_export(self):
        folder, temp = self.interrupted("00000001", "manifest.json")
        original = temp.read_bytes()
        self.change_baseline(temp)
        self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
        with self.assertRaises(ValidationError):
            abort(self.root, folder, "Отмена")
        self.assertFalse((folder / "abort.json").exists())
        temp.write_bytes(original)
        abort(self.root, folder, "Отмена")
        self.change_baseline(temp)
        self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
        with self.assertRaises(ValidationError):
            abort(self.root, folder, "Отмена")
        self.reject("Campaign baseline")
        self.assertTrue(temp.exists())

    def test_settings_baseline_is_verified_for_latest_and_older_receipts(self):
        tx = "00000009"
        folder = self.commit(tx)
        path = folder / "manifest.json"
        original = path.read_bytes()
        for later in (False, True):
            if later:
                self.commit("00000001")
            with self.subTest(later=later):
                self.change_baseline(path)
                self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
                with self.assertRaises(ValidationError):
                    apply_or_recover(self.root, folder)
                with self.assertRaises(ValidationError):
                    commit_intent(self.root, tx)
                self.reject("Campaign baseline")
                path.write_bytes(original)
        changed = self.change_baseline(path)
        path.write_bytes(original)
        self.check_invalid_history(path.relative_to(self.root).as_posix(), [changed])

    def test_settings_history_survives_revision_change_and_rejects_wrong_old_digest(self):
        cancelled, temp = self.interrupted("00000007", "manifest.json")
        abort(self.root, cancelled, "Отмена")
        folder = self.commit("00000009")
        self.change_settings("00000002")
        self.commit("00000001")
        self.assertTrue(diagnose(self.root)["can_continue"])
        self.assertTrue(abort(self.root, cancelled, "Отмена")["replayed"])
        restored = self.round_trip()
        self.assertTrue(commit_intent(restored, folder.name)["replayed"])
        self.assertTrue(abort(restored, restored / "transactions" / cancelled.name, "Отмена")["replayed"])
        self.destination = self.destination.with_name("second")
        for path in (folder / "manifest.json", temp):
            with self.subTest(file=path.name):
                original = path.read_bytes()
                self.change_baseline(path)
                self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
                with self.assertRaises(ValidationError):
                    if path == temp:
                        abort(self.root, cancelled, "Отмена")
                    else:
                        commit_intent(self.root, folder.name)
                self.reject("Campaign baseline")
                path.write_bytes(original)

    def test_partial_settings_change_checks_old_and_new_revisions_during_recovery(self):
        previous = self.commit("00000009")
        tx = "00000002"
        folder = previous.with_name(tx)
        with interrupt_before_replace(self.root / "CAMPAIGN.md"):
            self.change_settings(tx)
        self.assertEqual(diagnose(self.root)["action"], "recover")
        with interrupt_before_replace(folder / "status"):
            apply_or_recover(self.root, folder)
        self.assertEqual(diagnose(self.root)["action"], "recover")
        path = previous / "manifest.json"
        original = path.read_bytes()
        self.change_baseline(path)
        self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
        path.write_bytes(original)
        self.assertEqual(apply_or_recover(self.root, folder)["save_revision"], 7)
        restored = self.round_trip()
        self.assertTrue(commit_intent(restored, previous.name)["replayed"])

    def check_cancelled_evidence_across_gap(self, tx):
        cancelled = self.root / "transactions" / tx
        abort(self.root, cancelled, "Отмена")
        history = self.commit("00000002")
        self.change_settings("00000003")
        # The only independent record of revision 2 is in a cancelled package.
        shutil.rmtree(self.root / "transactions/00000003")
        self.assertTrue(diagnose(self.root)["can_continue"])
        self.assertTrue(abort(self.root, cancelled, "Отмена")["replayed"])
        self.assertTrue(commit_intent(self.root, history.name)["replayed"])
        path = history / "manifest.json"
        raw = path.read_bytes()
        self.change_baseline(path)
        with self.assertRaisesRegex(ValidationError, "Campaign baseline"):
            apply_or_recover(self.root, history)
        with self.assertRaisesRegex(ValidationError, "Campaign baseline"):
            commit_intent(self.root, history.name)
        with self.assertRaisesRegex(ValidationError, "Campaign baseline"):
            abort(self.root, cancelled, "Отмена")
        self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
        self.reject("Campaign baseline")
        path.write_bytes(raw)
        restored = self.round_trip()
        self.assertTrue(commit_intent(restored, history.name)["replayed"])
        self.assertTrue(abort(restored, restored / "transactions" / tx, "Отмена")["replayed"])

    def test_cancelled_roll_remains_evidence_across_legacy_gap(self):
        tx = "00000001"
        resolve_check(self.root, tx, "roll-1", "1d20", "normal", 10, actor="pc-01")
        self.check_cancelled_evidence_across_gap(tx)

    def test_cancelled_manifest_remains_evidence_across_legacy_gap(self):
        tx = "00000009"  # Also exercise the opposite directory order.
        self.interrupted(tx, "manifest.json")
        self.check_cancelled_evidence_across_gap(tx)

    def test_cancelled_roll_conflicts_with_unrevisioned_settings_change(self):
        tx = "00000001"
        folder = self.root / "transactions" / tx
        resolve_check(self.root, tx, "roll-1", "1d20", "normal", 10, actor="pc-01")
        abort(self.root, folder, "Отмена")
        path = self.root / "CAMPAIGN.md"
        path.write_bytes(line(path.read_text(encoding="utf-8"), "Difficulty", "Высокая").encode())
        self.assertEqual(diagnose(self.root)["action"], "inspect-receipt")
        with self.assertRaisesRegex(ValidationError, "Campaign baseline"):
            abort(self.root, folder, "Отмена")
        self.reject("Campaign baseline")

    def test_legacy_gap_does_not_bind_old_receipt_to_current_settings(self):
        folder = self.commit("00000001")
        self.change_settings("00000002")
        # History can have gaps. No copy of configuration 2 remains.
        shutil.rmtree(self.root / "transactions/00000002")
        self.commit("00000003")
        self.assertTrue(diagnose(self.root)["can_continue"])
        restored = self.round_trip()
        self.assertTrue(commit_intent(restored, folder.name)["replayed"])

    def test_old_receipt_must_match_its_own_save_not_the_current_one(self):
        folder = self.commit("00000002")
        self.commit("00000001")
        path = folder / "manifest.json"
        raw = path.read_bytes()
        for key, wrong in (("campaign_status", "paused"), ("active_adventure", "0002"),
                           ("character_count", 2), ("completed_adventures", 1),
                           ("configuration_status", "setup-required")):
            with self.subTest(key=key):
                manifest = json.loads(raw)
                manifest["candidate"][key] = wrong
                path.write_text(json.dumps(manifest), encoding="utf-8")
                self.reject("differs? from SAVE.md")
                with self.assertRaises(ValidationError):
                    commit_intent(self.root, folder.name)
        path.write_bytes(raw)
        self.assertEqual(snapshot.create_snapshot(self.root, self.destination)["save_revision"], 7)
        self.assertEqual(commit_intent(self.root, folder.name)["save_revision"], 6)

    def test_duplicate_committed_revision_is_rejected(self):
        folder = self.commit("00000001")
        second = shutil.copytree(folder, folder.with_name("00000002"))
        # Make either package valid on its own, regardless of filesystem iteration order.
        path = second / "render.json"
        data = json.loads(path.read_bytes())
        data["transaction"] = second.name
        path.write_bytes(json.dumps(data).encode())
        self.reject("Duplicate committed save revision")

    def test_missing_intent_digest_must_not_turn_a_request_into_a_legacy_proposal(self):
        path = self.commit("00000001") / "manifest.json"
        manifest = json.loads(path.read_bytes())
        del manifest["intent_sha256"]
        path.write_text(json.dumps(manifest), encoding="utf-8")
        self.reject("Changed transaction intent")

    def test_adjacent_receipts_must_agree_on_the_intermediate_save(self):
        self.commit("00000001")
        folder = self.commit("00000002")
        path = folder / "old/SAVE.md"
        changed = line(path.read_text(encoding="utf-8"), "Last transition", "kind=ordinary")
        path.write_bytes(changed.encode())
        receipt = folder / "manifest.json"
        manifest = json.loads(receipt.read_bytes())
        manifest["baseline"]["SAVE.md"] = manifest["files"]["SAVE.md"]["old"] = sha(changed)
        receipt.write_text(json.dumps(manifest), encoding="utf-8")
        self.reject("Inconsistent transaction history")

    def test_missing_legacy_history_is_not_a_conflict(self):
        self.commit("00000001")
        text = (self.root / "SAVE.md").read_text(encoding="utf-8")
        self.fixture.update("SAVE.md", line(text, "Save revision", "7"))
        self.commit("00000003")
        self.assertEqual(snapshot.create_snapshot(self.root, self.destination)["save_revision"], 8)

    def test_current_save_cannot_diverge_at_same_revision(self):
        self.commit("00000001")
        text = (self.root / "SAVE.md").read_text(encoding="utf-8")
        self.fixture.update("SAVE.md", line(text, "Last transition", "kind=ordinary"))
        self.reject("Latest transaction differs")
        with self.assertRaisesRegex(ValidationError, "Invalid transaction receipt"):
            commit_intent(self.root, "00000001")

    def test_snapshot_waits_for_the_campaign_writer_before_reading(self):
        with (transaction_store.writer_lock(self.root), patch.object(transaction_store, "WRITER_TIMEOUT", 0),
              ThreadPoolExecutor(max_workers=1) as worker, patch.object(snapshot, "_state") as read):
            pending = worker.submit(snapshot.create_snapshot, self.root, self.destination)
            with self.assertRaises(WriterBusy):
                pending.result(timeout=10)
            read.assert_not_called()
        self.assertFalse(self.destination.exists())
        self.assertEqual(snapshot.create_snapshot(self.root, self.destination)["save_revision"], 5)

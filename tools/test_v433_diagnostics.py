"""The diagnostic command never publishes an interrupted request or exposes its contents."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import sys
import unittest
from unittest.mock import patch

from diagnostics import diagnose
from runtime_model import ValidationError, WriterBusy
from state_commit import abort, apply_or_recover, begin, commit_intent, main, prepare, resolve_check
from state_render import render
from test_state_render import write_intent
from test_v43_recovery import interrupt_before_replace
from test_v432_workshops import initial, intent
from test_validate_runtime import Fixture
from v4_core import validate
from workshop_render import submit


TX = "00000001"
SECRET = "СкрытаяПричина"


class DiagnosisTests(unittest.TestCase):
    def start(self, stage="playing"):
        self.game = Fixture(stage)
        self.addCleanup(self.game.close)
        self.root = self.game.root
        self.folder = self.root / "transactions" / TX

    def tree(self):
        return {p.relative_to(self.root): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.root.rglob("*")}

    def check(self, action, tx=TX, *, code=None, select=None):
        initial_tree = self.tree()
        denied = AssertionError("Diagnostic changed the campaign")
        with (patch("state_commit.write_durable", side_effect=denied),
              patch("transaction_store.write_durable", side_effect=denied),
              patch("transaction_rules.write_durable", side_effect=denied),
              patch("state_commit.dice_roll", side_effect=denied),
              patch("dice.secrets.randbelow", side_effect=denied)):
            result = diagnose(self.root, select)
        self.assertEqual(initial_tree, self.tree())
        self.assertEqual(result["action"], action, result)
        self.assertEqual(result["can_continue"], action == "bootstrap")
        self.assertEqual(result["transaction"], tx)
        self.assertEqual(result["code"], code)
        self.assertEqual(set(result), {"status", "workflow_stage", "save_revision", "configuration_revision",
                                       "transaction", "transaction_status", "code", "action", "message", "can_continue"})
        encoded = json.dumps(result, ensure_ascii=False)
        for secret in (SECRET, "pc-01", "1d20", "roll-1", "visibility", str(self.root)):
            self.assertNotIn(secret, encoded)
        return result

    def hidden_check(self):
        return resolve_check(self.root, TX, "roll-1", "1d20+2", "normal", 13, actor="pc-01", visibility="dm")

    def test_new_between_paused_and_complete_have_different_guidance(self):
        for stage, revision in (("new", 0), ("between-adventures", 6), ("complete", 6)):
            self.start(stage)
            result = self.check("read-only" if stage == "complete" else "bootstrap", None)
            self.assertEqual((stage, revision), (result["workflow_stage"], result["save_revision"]))
        self.start()
        write_intent(self.game, TX, mutations=[{"op": "campaign-pause"}])
        commit_intent(self.root, TX)
        self.check("resume", None, code="PAUSED")

    def test_incomplete_publication_of_receipt_aggregate_or_status(self):
        self.start()
        for name in ("roll-01.json", "rolls.json", "status"):
            with self.subTest(name=name):
                with interrupt_before_replace(self.folder / name):
                    if name.startswith("roll-"):
                        self.hidden_check()
                    else:
                        apply_or_recover(self.root, self.folder)
                result = self.check("recover-roll")
                self.assertEqual((result["save_revision"], result["configuration_revision"]), (5, 2))
        apply_or_recover(self.root, self.folder)
        self.check("retry-same-request")

    def test_empty_reservation_and_changed_receipt_are_blocked(self):
        self.start()
        with interrupt_before_replace(self.folder / "roll-01.json"):
            self.hidden_check()
        path = self.folder / "roll-01.json.tmp-v4"
        changed = json.loads(path.read_bytes())
        changed["sha256"] = "0" * 64
        for data in (b"", json.dumps(changed).encode(), SECRET.encode()):
            path.write_bytes(data)
            self.check("inspect-receipt", code="RECOVERY_BLOCKED")

    def test_publication_requires_the_exact_pending_aggregate(self):
        self.start()
        with interrupt_before_replace(self.folder / "rolls.json"):
            self.hidden_check()
        (self.folder / "rolls.json.tmp-v4").write_bytes(b"{}")
        self.check("inspect-receipt", code="RECOVERY_BLOCKED")

    def test_cancellation_never_returns_reason_or_hidden_roll(self):
        self.start()
        self.hidden_check()
        for name in ("abort.json", "status"):
            with interrupt_before_replace(self.folder / name):
                abort(self.root, self.folder, SECRET)
            self.check("retry-abort")
        abort(self.root, self.folder, SECRET)
        self.check("bootstrap", select=TX)
        original = json.loads((self.folder / "abort.json").read_bytes())
        original["rolls"] = []
        (self.folder / "abort.json").write_bytes(json.dumps(original).encode())
        self.check("inspect-receipt", code="RECOVERY_BLOCKED")

    def test_resume_prepare_and_partial_apply_when_the_current_tree_is_mixed(self):
        self.start()
        write_intent(self.game, TX, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        render(self.root, TX)
        for name in ("status", "old/SAVE.md", "manifest.json", "status"):
            with interrupt_before_replace(self.folder / name):
                prepare(self.root, self.folder)
            self.check("recover")
        prepare(self.root, self.folder)
        self.check("recover")
        sheet = self.root / "characters/pc-01.md"
        with interrupt_before_replace(sheet):
            apply_or_recover(self.root, self.folder)
        report = self.check("recover")
        self.assertEqual(report["save_revision"], 6)
        self.assertEqual(report["transaction_status"], "prepared")
        sheet.with_name("pc-01.md.tmp-v4").write_bytes(SECRET.encode())
        self.check("inspect-receipt", code="RECOVERY_BLOCKED")

    def test_request_mismatch_blocks_diagnosis_recovery_and_replay(self):
        self.start()
        write_intent(self.game, TX, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -1}])
        render(self.root, TX)
        prepare(self.root, self.folder)
        for phase in ("prepared", "committed"):
            for name in ("intent.json", "render.json", "proposal.json", "old/SAVE.md", "new/characters/pc-01.md"):
                with self.subTest(phase=phase, name=name):
                    path = self.folder / name
                    original = path.read_bytes()
                    path.write_bytes(b"{}" if name == "render.json" else original + b" ")
                    before = self.tree()
                    self.check("inspect-receipt", code="RECOVERY_BLOCKED")
                    for recovery in (True, False):
                        with self.assertRaises(ValidationError):
                            apply_or_recover(self.root, self.folder, recovery=recovery)
                    with self.assertRaises(ValidationError):
                        commit_intent(self.root, TX)
                    self.assertEqual(self.tree(), before)
                    path.write_bytes(original)
            result = apply_or_recover(self.root, self.folder)
            self.assertEqual(result["save_revision"], 6)
            self.assertEqual(result.get("replayed", False), phase == "committed")
        self.check("bootstrap", None)

    def test_legacy_proposal_without_intent_digest_is_still_bound_to_manifest(self):
        self.start()
        write_intent(self.game, TX)
        render(self.root, TX)
        for name in ("render.json", "intent.json"):
            (self.folder / name).unlink()
        prepare(self.root, self.folder)
        path = self.folder / "manifest.json"
        manifest = json.loads(path.read_bytes())
        self.assertIsNone(manifest.pop("intent_sha256"))
        path.write_bytes(json.dumps(manifest).encode())
        proposal = self.folder / "proposal.json"
        original = proposal.read_bytes()
        for phase in ("prepared", "committed"):
            proposal.write_bytes(json.dumps({**json.loads(original), "reason": SECRET}).encode())
            self.check("inspect-receipt", code="RECOVERY_BLOCKED")
            with self.assertRaisesRegex(ValidationError, "proposal changed"):
                apply_or_recover(self.root, self.folder)
            proposal.write_bytes(original)
            result = apply_or_recover(self.root, self.folder)
            self.assertEqual(result["save_revision"], 6)
            self.assertEqual(result.get("replayed", False), phase == "committed")
        self.check("bootstrap", None)

    def test_changed_committed_receipt_is_found_without_explicit_id(self):
        self.start()
        self.hidden_check()
        write_intent(self.game, TX)
        commit_intent(self.root, TX)
        second = "00000002"
        write_intent(self.game, second)
        commit_intent(self.root, second)
        self.check("bootstrap", None)
        self.assertEqual(self.check("bootstrap", select=TX)["save_revision"], 7)
        (self.folder / "roll-01.json").write_bytes(SECRET.encode())
        self.check("inspect-receipt", code="RECOVERY_BLOCKED")
        self.check("inspect-receipt", code="RECOVERY_BLOCKED", select=TX)

    def test_changed_manifest_is_not_reported_as_recoverable(self):
        self.start()
        write_intent(self.game, TX)
        render(self.root, TX)
        prepare(self.root, self.folder)
        (self.folder / "manifest.json").write_bytes(SECRET.encode())
        self.check("inspect-receipt", code="RECOVERY_BLOCKED")

    def test_workshop_interrupted_before_intent_and_before_render_publication(self):
        self.start("new")
        request = intent(validate(self.root), "campaign-initialize", initial())
        with interrupt_before_replace(self.folder / "intent.json"):
            submit(self.root, TX, request)
        self.check("retry-same-request")
        with interrupt_before_replace(self.folder / "new/CAMPAIGN.md"):
            submit(self.root, TX, request)
        self.check("commit-intent")
        (self.folder / "new/CAMPAIGN.md.tmp-v4").write_bytes(SECRET.encode())
        self.check("inspect-receipt", code="RECOVERY_BLOCKED")

    def test_stale_draft_writer_contention_and_multiple_unfinished_operations(self):
        self.start()
        with patch("diagnostics.writer_lock", side_effect=WriterBusy(SECRET)):
            self.check("retry-same-request", None, code="WRITER_BUSY")
        begin(self.root, TX)
        self.check("inspect")
        write_intent(self.game, TX)
        path = self.folder / "intent.json"
        request = json.loads(path.read_bytes())
        request["expected_save_revision"] += 1
        path.write_bytes(json.dumps(request).encode())
        self.check("inspect", code="STALE_REVISION")
        (self.root / "transactions/00000002").mkdir()
        self.check("inspect", None, code="CONFLICT")

    def test_cli_accepts_optional_id_only_for_diagnose(self):
        self.start()
        self.hidden_check()
        for command, exit_code in ((["diagnose"], 0), (["diagnose", TX], 0), (["diagnose", SECRET], 1),
                                   (["recover"], 2)):
            with self.subTest(command=command):
                stdout, stderr = io.StringIO(), io.StringIO()
                before = self.tree()
                with (patch.object(sys, "argv", ["state_commit", *command, "--root", str(self.root)]),
                      redirect_stdout(stdout), redirect_stderr(stderr)):
                    if exit_code == 2:
                        with self.assertRaises(SystemExit) as exc:
                            main()
                        self.assertEqual(exc.exception.code, exit_code)
                    else:
                        self.assertEqual(main(), exit_code)
                self.assertEqual(before, self.tree())
                response = stdout.getvalue() + stderr.getvalue()
                self.assertNotIn(SECRET, response)
                self.assertNotIn("1d20", response)
                self.assertEqual(json.loads(response)["status"], "FAIL" if exit_code else "PASS")


if __name__ == "__main__":
    unittest.main()

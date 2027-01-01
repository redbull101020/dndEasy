"""Recoverable, revision-checked multi-document commit for a single v4 writer.

Usage: state_commit.py diagnose [00000001];
       state_commit.py begin 00000001;
       state_commit.py resolve-check 00000001 --roll-id roll-1 --expression 1d20 --dc 12;
       state_commit.py commit-intent 00000001;
       state_commit.py roll 00000001 --roll-id roll-1 --expression 1d20 --dc 12;
       state_commit.py prepare 00000001; state_commit.py apply 00000001;
       state_commit.py recover 00000001; state_commit.py abort 00000001 --reason ...
Roll writes durable rolls.json before output. Recovery never makes a new roll.
commit-intent consumes transactions/ID/intent.json; low-level prepare consumes
proposal.json and new/<target> produced by the renderer or legacy flow.
"""

from __future__ import annotations

if __name__ == "__main__":
    # Compatibility entry. The supported command starts trusted.py directly.
    import subprocess
    import sys
    from pathlib import Path
    raise SystemExit(subprocess.call([sys.executable, "-I", "-B", "-S", "-X", "utf8",
                                    str(Path(__file__).resolve().parents[1] / "trusted.py"),
                                    "state_commit", *sys.argv[1:]]))

from cli_errors import Parser, failure
import json
import os  # Kept for compatibility with tests that interrupt os.replace.
import re
import sys
from collections.abc import Callable
from pathlib import Path

from dice import parse_expression, roll as dice_roll
from transaction_checks import REROLL_TYPES, validate_rolls
from transaction_rules import (
    _check_roll_baseline, _receipt, _reroll_context, _roll_bytes, _roll_gp, _roll_params,
    assert_recorded_rolls, check_curse_projection, check_mechanic, check_receipt_save, gp, recorded_rolls,
    roll_audit, save_field, save_item_effects, save_number, save_sections, save_truths, sheet_events, sheet_sections,
    transition, value,
)
from transaction_store import (
    ABORT_LIMIT, CHECK_TYPES, JSON_LIMIT, MANIFEST_LIMIT, STATUS_LIMIT, canonical_path, digest,
    draft_temporary, iter_transaction_statuses, load_proposal,
    operation_status, pending_write, prepared_manifest, read_bounded, read_existing, read_json, read_status,
    serialized_writer, target_list, transaction_folder, tx_path, unfinished_transaction, write_abort, write_durable,
)
from runtime_model import check_pause_transition, check_stage_step, require
from v4_core import ValidationError, field, inventory_events, item_truth_definition, parse_campaign, validate


def _require_single_writer(root: Path, folder: Path) -> None:
    conflict = unfinished_transaction(root, folder)
    if conflict is not None:
        raise ValidationError(f"Another unfinished transaction: {conflict}")


@serialized_writer
def begin(root: Path, identifier: str, *, validate_state: bool = True) -> dict[str, object]:
    if re.fullmatch(r"[0-9]{8}", identifier) is None:
        raise ValidationError("Transaction ID must contain exactly eight digits")
    state = validate(root, check_transactions=False) if validate_state else None
    folder = transaction_folder(root, identifier, missing=True)
    _require_single_writer(root, folder)
    if folder.exists() and not folder.is_dir():
        raise ValidationError("Transaction path is not a directory")
    if not folder.exists():
        status = state["campaign_status"] if state else save_field(read_existing(root, "SAVE.md"), "Campaign status")
        if status == "ended":
            raise ValidationError("Campaign has ended; no new transactions allowed")
        folder.mkdir()
    return {"status": operation_status(root, folder) or "open", "transaction": identifier}


def _persist_roll(root: Path, folder: Path, record: dict, *, draw: Callable[[], dict] | None = None) -> None:
    """Reserve the receipt before drawing. Even an empty reservation blocks a second draw."""
    index = len(record["rolls"]) if draw is not None else len(record["rolls"]) - 1
    receipt = tx_path(root, folder, f"roll-{index + 1:02d}.json")
    if receipt.exists():
        raise ValidationError("Roll receipt already exists; retry the same Roll ID")
    pending = tx_path(root, folder, receipt.name + ".tmp-v4")
    # A fresh check can arrive without a separate begin. Clean up only the
    # directory we created, and only if reservation left no recovery evidence.
    created = not folder.exists()
    if created:
        folder.mkdir()
    try:
        stream = pending.open("xb")
    except OSError:
        if created and not any(folder.iterdir()):
            folder.rmdir()
        raise
    with stream:
        if draw is not None:
            os.fsync(stream.fileno())
            record["rolls"].append(draw())
        stream.write(_roll_bytes(_receipt(folder, record, index)))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(pending, receipt)
    write_durable(tx_path(root, folder, "rolls.json"), _roll_bytes(record))
    write_durable(tx_path(root, folder, "status"), b"rolled\n")


def _require_roll_allowed(status: str) -> None:
    if status == "paused":
        raise ValidationError("Campaign is paused; resume before rolling")
    if status == "ended":
        raise ValidationError("Campaign has ended; no new rolls allowed")


def _check_roll_recovery(root: Path, folder: Path, record: dict) -> None:
    """The chain and its pre-roll hashes were checked before this callback."""
    _require_single_writer(root, folder)
    state = validate(root, check_transactions=False)
    # Older releases allowed checks after the campaign ended. A matching,
    # already generated result can still be recovered and then cancelled.
    if state["campaign_status"] == "paused":
        raise ValidationError("Campaign is paused; cannot publish a new roll")
    save = read_existing(root, "SAVE.md")
    roster = re.findall(r"(?m)^- Character: (pc-[a-z0-9-]+) \|", save_sections(save)["Player Characters"])
    for roll, check in zip(record["rolls"], record["checks"]):
        actor = check["actor"]
        if actor is not None:
            if actor not in roster:
                raise ValidationError("Recorded actor is not on the roster")
            if state["workflow_stage"] in {"playable", "playing"}:
                sheet = read_existing(root, f"characters/{actor}.md")
                if value(sheet, "Character status") != "ready":
                    raise ValidationError("Only a ready character may make an active check")
        parsed = parse_expression(roll["expression"])
        if parsed.normalized != roll["expression"] or (
                check["type"].startswith("item-") and (parsed.count, parsed.sides) != (1, 20)):
            raise ValidationError("Invalid expression in interrupted check")
        if check["origin_transaction"]:
            _reroll_context(root, check["origin_transaction"], actor, check["resolution"],
                            check["type"], _roll_params(roll))


@serialized_writer
def roll_once(root: Path, folder: Path, roll_id: str, expression: str, mode: str, dc: int,
              reroll_origin: str | None, actor: str | None, resolution: str | None,
              visibility: str = "public", check_type: str | None = None, *,
              check_replay_writer: bool = False) -> dict:
    if re.fullmatch(r"roll-[1-9][0-9]{0,62}", roll_id) is None or type(dc) is not int or not 0 <= dc <= 100000:
        raise ValidationError("Invalid roll ID/DC")
    parsed = parse_expression(expression)
    if mode not in {"normal", "advantage", "disadvantage"} or visibility not in {"public", "dm"}:
        raise ValidationError("Invalid dice mode or visibility")
    if mode != "normal" and (parsed.count, parsed.sides) != (1, 20):
        raise ValidationError("Advantage/disadvantage require 1d20")
    if resolution is not None and re.fullmatch(r"r-[1-9][0-9]{0,62}", resolution) is None:
        raise ValidationError("Invalid roll resolution")
    params = (parsed.normalized, mode, dc, visibility)
    no_pc = actor == "none"
    if no_pc:
        if reroll_origin is not None or check_type not in {None, "check"}:
            raise ValidationError("This check requires a player character")
        actor = None
    status = operation_status(root, folder)
    if status == "aborted":
        raise ValidationError("An aborted roll cannot be reused")

    def check_request(previous: dict, check: dict) -> None:
        if (previous["id"] != roll_id or _roll_params(previous) != params or
                check["origin_transaction"] != reroll_origin or
                ((actor is not None or no_pc) and actor != check["actor"]) or
                (resolution is not None and resolution != check["resolution"]) or
                (check_type is not None and check_type != check["type"])):
            raise ValidationError("Roll ID was already used with other parameters or another roll is pending")

    resumed = False

    def retry(pending: dict) -> None:
        nonlocal resumed
        check_request(pending["rolls"][-1], pending["checks"][-1])
        _check_roll_recovery(root, folder, pending)
        resumed = True  # recovery has already checked for competing packages

    record = recorded_rolls(root, folder, resume=retry)
    if any(tx_path(root, folder, name).exists() for name in ("rolls.json.tmp-v4", "status.tmp-v4")):
        raise ValidationError("Interrupted durable roll write requires inspection; never silently reroll")
    if record is not None:
        if status not in {"prepared", "committed"}:
            _check_roll_baseline(root, record)
        for previous, check in zip(record["rolls"], record["checks"]):
            if previous["id"] == roll_id:
                if check_replay_writer and not resumed:
                    _require_single_writer(root, folder)
                check_request(previous, check)
                return previous
    if status not in {None, "rolled"}:
        raise ValidationError("Dice roll cannot be added to this package status")
    if reroll_origin is None:
        _require_single_writer(root, folder)
    else:
        _check_reroll_history(root, folder, reroll_origin)
    current_save = read_existing(root, "SAVE.md")
    assert current_save is not None
    fast = save_field(current_save, "Workflow stage") in {"playable", "playing"}
    baseline = validate(root, turn=fast, check_transactions=False)
    _require_roll_allowed(baseline["campaign_status"])
    if record is None:
        record = {"baseline": {name: digest(read_existing(root, name)) for name in ("CAMPAIGN.md", "SAVE.md")},
                  "configuration_revision": baseline["configuration_revision"],
                  "save_revision": baseline["save_revision"], "rolls": [], "checks": []}
    if len(record["rolls"]) >= 24:
        raise ValidationError("Too many rolls in package")
    if reroll_origin is not None:
        *_, check_type = _reroll_context(root, reroll_origin, actor, resolution, check_type, params)
    else:
        check_type = "check" if check_type is None else check_type
        if check_type not in CHECK_TYPES:
            raise ValidationError("Invalid check type or missing reroll origin")
        resolution = resolution or "r-" + roll_id.removeprefix("roll-")
    if record["rolls"] and (check_type != "check" or record["checks"][0]["type"] != "check"):
        raise ValidationError("Special checks require their own roll package")
    if check_type == "item-effect" and visibility != "dm":
        raise ValidationError("Hidden item-effect roll requires DM visibility")
    if check_type not in {"check", "item-effect"} and visibility != "public":
        raise ValidationError("This check requires public visibility")
    if check_type.startswith("item-") and (parsed.count, parsed.sides) != (1, 20):
        raise ValidationError("Item checks require 1d20")
    roster = re.findall(r"(?m)^- Character: (pc-[a-z0-9-]+) \|", save_sections(current_save)["Player Characters"])
    if not no_pc and actor is None and fast and len(roster) == 1:
        actor = roster[0]
    if (actor is not None and actor not in roster) or (actor is None and check_type != "check"):
        raise ValidationError("Missing or invalid actor for this check")
    sheet = read_existing(root, f"characters/{actor}.md") if actor else None
    if sheet is not None and fast and value(sheet, "Character status") != "ready":
        raise ValidationError("Only a ready character may make an active check")
    check = {"type": check_type, "actor": actor, "resolution": resolution, "origin_transaction": reroll_origin,
             "sheet_sha256": digest(sheet), "gp": _roll_gp(sheet)}

    def draw() -> dict:
        result = dice_roll(parsed, mode)
        item = {"id": roll_id, "expression": result.expression, "mode": result.mode,
                "rolls": result.rolls, "total": result.total, "dc": dc}
        if visibility == "dm":
            item["visibility"] = "dm"
        return item

    record["checks"].append(check)
    _persist_roll(root, folder, record, draw=draw)
    return record["rolls"][-1]


def _check_reroll_history(root: Path, current: Path, origin: str) -> None:
    """Check competing writers and legacy paid cancellations in the same pass."""
    for folder, status in iter_transaction_statuses(root):
        if folder != current and status not in {"committed", "aborted"}:
            raise ValidationError(f"Another unfinished transaction: {folder.name}")
        if status == "aborted":
            _, record = _cancellation_receipt(root, folder)
            if record and any(check["origin_transaction"] == origin for check in record["checks"]):
                raise ValidationError("A paid reroll was already issued for this origin")


def _draft_blocking_recovery(root: Path, folder: Path) -> bool:
    """A second, unstarted intent may block an already partial multi-file apply."""
    names = {p.name for p in folder.iterdir()}
    if names - {"intent.json", "abort.json", "abort.json.tmp-v4", "status.tmp-v4"}:
        return False
    for name in names:
        tx_path(root, folder, name)
    pending = [(other, status) for other, status in iter_transaction_statuses(root)
               if other != folder and status not in {"committed", "aborted"}]
    if len(pending) != 1 or pending[0][1] != "prepared":
        return False
    prepared_manifest(root, pending[0][0])
    return True


def _old_copy_digest(root: Path, target: str, revision: int) -> str | None:
    """The first later write kept the bytes that were current at cancellation."""
    current = read_existing(root, "SAVE.md")
    latest = save_number(current, "Save revision")
    require(revision <= latest, "Future cancelled transaction")
    expected = digest(current if target == "SAVE.md" else read_existing(root, target))
    if revision < latest:
        for other, status in iter_transaction_statuses(root):
            # A later apply can already have replaced SAVE.md while it still
            # holds the prepared status. Its old files are sealed by then.
            if status in {"prepared", "committed"}:
                receipt = prepared_manifest(root, other)
                changed = receipt["candidate"]["save_revision"]
                if revision < changed <= latest and target in receipt["files"]:
                    latest = changed - 1
                    expected = receipt["files"][target]["old"]
                    if latest == revision:
                        break
    return expected


class ReceiptHistory:
    """Index independent evidence by document and revision during one audit."""

    def __init__(self, root: Path):
        current = read_bounded(canonical_path(root, "CAMPAIGN.md"))
        _, self.latest = parse_campaign(current.decode("utf-8"))
        self.hashes = {self.latest: digest(current)}
        save = read_bounded(canonical_path(root, "SAVE.md"))
        self.latest_save = save_number(save, "Save revision")
        self.saves = {self.latest_save: digest(save)}
        self.committed: set[int] = set()

    def _record(self, revision: int, expected: str) -> None:
        require(revision <= self.latest and self.hashes.setdefault(revision, expected) == expected,
                "Campaign baseline differs from configuration history")

    def _record_save(self, revision: int, expected: str) -> None:
        require(revision <= self.latest_save, "Future SAVE.md revision")
        if self.saves.setdefault(revision, expected) != expected:
            if revision == self.latest_save:
                raise ValidationError("Latest transaction differs from SAVE.md")
            raise ValidationError(f"Inconsistent transaction history at save revision: {revision}")

    def check(self, manifest: dict, *, committed: bool) -> None:
        revision = manifest["proposal"]["expected_configuration_revision"]
        save_revision = manifest["proposal"]["expected_save_revision"]
        self._record(revision, manifest["baseline"]["CAMPAIGN.md"])
        self._record_save(save_revision, manifest["baseline"]["SAVE.md"])
        # Prepared or abandoned candidates only attest to their baseline.
        if committed:
            require(save_revision + 1 not in self.committed,
                    f"Duplicate committed save revision: {save_revision + 1}")
            self.committed.add(save_revision + 1)
            self._record_save(save_revision + 1, manifest["files"]["SAVE.md"]["new"])
            if "CAMPAIGN.md" in manifest["files"]:
                self._record(revision + 1, manifest["files"]["CAMPAIGN.md"]["new"])

    def check_cancelled_roll(self, record: dict) -> None:
        self._record(record["configuration_revision"], record["baseline"]["CAMPAIGN.md"])
        self._record_save(record["save_revision"], record["baseline"]["SAVE.md"])

    @classmethod
    def for_replay(cls, root: Path, selected: Path, revision: int, save_revision: int) -> ReceiptHistory:
        """Single receipt lookup. Full audits already visit every receipt once."""
        history = cls(root)
        if revision == history.latest and save_revision == history.latest_save:
            return history
        for folder, status in iter_transaction_statuses(root):
            if folder == selected:
                continue
            if status == "aborted":
                # Pass the same accumulator so cancellation never starts another scan.
                _verified_cancellation(root, folder, history)
                continue
            if status not in {"committed", "prepared"}:
                continue
            other = prepared_manifest(root, folder)
            before = other["proposal"]["expected_configuration_revision"]
            if before == revision:
                history._record(before, other["baseline"]["CAMPAIGN.md"])
            if "CAMPAIGN.md" in other["files"] and revision in (before, before + 1):
                version = "old" if revision == before else "new"
                copy = read_bounded(tx_path(root, folder, f"{version}/CAMPAIGN.md"))
                _, copy_revision = parse_campaign(copy.decode("utf-8"))
                require(digest(copy) == other["files"]["CAMPAIGN.md"][version] and copy_revision == revision,
                        "Campaign baseline differs from historical settings copy")
                history._record(revision, digest(copy))
            # A gap in legacy history is allowed. A known neighbour, including
            # the old copy of a partial apply, must agree byte for byte.
            prior = other["proposal"]["expected_save_revision"]
            if prior == save_revision or (status == "committed" and prior + 1 == save_revision):
                version = "old" if prior == save_revision else "new"
                copy = read_bounded(tx_path(root, folder, f"{version}/SAVE.md"))
                require(digest(copy) == other["files"]["SAVE.md"][version] and
                        save_number(copy, "Save revision") == save_revision,
                        "SAVE.md baseline differs from historical copy")
                history._record_save(save_revision, digest(copy))
        return history


def _check_cancelled_render(root: Path, folder: Path, temporary: str | None) -> None:
    """Verify completed outputs and any published part of a replacement render."""
    from state_render import check_output, compact_json, load_intent, render_history

    records = {"render.json", "render-pending.json"}
    if temporary is None and not any(tx_path(root, folder, key).exists() for key in records):
        # Older proposals have neither a request nor a render record.
        require(not (tx_path(root, folder, "intent.json").exists() and
                     tx_path(root, folder, "proposal.json").exists()), "Missing render record")
        return
    _, raw = load_intent(root, folder)
    # render_history checks every file of the completed render. During a
    # rerender the remaining files may still contain the previous bytes.
    prior, plan = render_history(root, folder, digest(raw))
    if plan is not None:
        for output, expected in plan["files"].items():
            path = check_output(root, folder, output, prior, plan)
            if temporary == "render.json":
                # Publication of the final receipt starts after all outputs.
                require(path.exists() and digest(read_bounded(path)) == expected,
                        "Unfinished output at render publication")
    if temporary is None:
        return
    require(plan is not None, "Missing interrupted render plan")
    if temporary in records:
        require(pending_write(tx_path(root, folder, temporary), compact_json(plan)),
                "Changed temporary render record")
    else:
        require(temporary in plan["files"], "Unowned temporary render output")


def _check_cancelled_draft(root: Path, folder: Path, status: str | None,
                           history: ReceiptHistory | None = None) -> None:
    """Only a verified unpublished draft can stay behind after cancellation.

    Never unlink evidence, publish a candidate, or waive a pending dice write.
    Older installations may have already cancelled and advanced the campaign.
    """
    name = draft_temporary(root, folder)
    request = tx_path(root, folder, "intent.json")
    if request.exists() and request.lstat().st_size == 0:
        # A writer may have reserved the request but never written a byte.
        # A rendered package, on the other hand, has lost its original input.
        allowed = {"intent.json", "status", "abort.json", "status.tmp-v4", "abort.json.tmp-v4", "rolls.json"}
        require(status in {None, "rolled", "aborted"} and name is None and
                all(p.name in allowed or p.name.startswith("roll-") for p in folder.iterdir()),
                "Empty intent conflicts with an existing draft")
    if name is None:
        _check_cancelled_render(root, folder, None)
        return
    path = tx_path(root, folder, name)
    temp = tx_path(root, folder, name + ".tmp-v4")
    if name.startswith("old/") or name == "manifest.json":
        require(status in {"preparing", "aborted"} and not path.exists(), "Unexpected preparation file")
        if name == "manifest.json":
            manifest = prepared_manifest(root, folder, pending=True)
            require(pending_write(path, _manifest_bytes(manifest)), "Missing pending manifest")
            # An unpublished manifest cannot be checked by recorded_rolls,
            # which binds rolls to a manifest only after preparation.
            rolls = recorded_rolls(root, folder)
            require(manifest["roll_sha256"] == digest(read_existing(root, f"transactions/{folder.name}/rolls.json"))
                    and manifest["proposal"]["rolls"] == (rolls["rolls"] if rolls else []),
                    "Temporary manifest differs from recorded rolls")
            _verify_package_contents(root, folder, manifest)
            if status == "aborted":
                revision = manifest["proposal"]["expected_configuration_revision"]
                history = history or ReceiptHistory.for_replay(
                    root, folder, revision, manifest["proposal"]["expected_save_revision"])
                history.check(manifest, committed=False)
            else:
                current = ReceiptHistory(root)
                require(manifest["proposal"]["expected_configuration_revision"] == current.latest,
                        "Campaign baseline revision changed during preparation")
                current.check(manifest, committed=False)
        else:
            _check_cancelled_render(root, folder, None)
            proposal = load_proposal(root, folder)
            target = name[4:]
            require(target in target_list(proposal), "Unexpected temporary backup")
            expected = _old_copy_digest(root, target, proposal["expected_save_revision"])
            require(digest(read_bounded(temp)) == expected, "Temporary backup differs from the original")
        return

    if name == "intent.json":
        from protocol import validate_intent
        from state_render import compact_json
        from workshop_render import workshop
        allowed = {temp.name, "status", "abort.json", "abort.json.tmp-v4", "status.tmp-v4"}
        require(status in {None, "aborted"} and all(p.name in allowed for p in folder.iterdir()),
                "Conflicting workshop draft")
        intent = read_json(temp, JSON_LIMIT)
        validate_intent(intent)
        require(workshop(intent) and pending_write(path, compact_json(intent)), "Invalid workshop draft")
        return
    require(status in {None, "rolled", "aborted"}, "Unexpected render file")
    _check_cancelled_render(root, folder, name)


def _cancellation_receipt(root: Path, folder: Path) -> tuple[dict, dict | None]:
    if any(tx_path(root, folder, name).exists() for name in
           ("manifest.json", "abort.json.tmp-v4", "status.tmp-v4")):
        raise ValidationError("Conflicting cancellation records")
    record = recorded_rolls(root, folder)
    original = read_json(tx_path(root, folder, "abort.json"), ABORT_LIMIT)
    validate_rolls(original.get("rolls"))
    reason = original.get("reason")
    if (not isinstance(reason, str) or not reason.strip() or len(reason) > 1000 or
            original != {"reason": reason, "rolls": record["rolls"] if record else []}):
        raise ValidationError("Inconsistent cancellation record")
    return original, record


def _verified_cancellation(root: Path, folder: Path, history: ReceiptHistory | None = None) -> dict:
    """Verify the original cancellation, including any unpublished draft."""
    original, record = _cancellation_receipt(root, folder)
    if record is not None:
        if history is None:
            history = ReceiptHistory.for_replay(root, folder, record["configuration_revision"],
                                                record["save_revision"])
        history.check_cancelled_roll(record)
    _check_cancelled_draft(root, folder, "aborted", history)
    return original


@serialized_writer
def abort(root: Path, folder: Path, reason: str) -> dict:
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
        raise ValidationError("Abort requires a concrete reason")
    current = read_status(root, folder)
    if current == "aborted":
        original = _verified_cancellation(root, folder)
        if reason != original["reason"]:
            raise ValidationError("Abort record conflicts with the original cancellation")
        return {"status": "aborted", **original, "replayed": True}
    cancellation = _cancellation_plan(root, folder, current, reason)
    write_abort(root, folder, cancellation)
    return {"status": "aborted", **cancellation}


def _cancellation_plan(root: Path, folder: Path, current: str | None, reason: str) -> dict:
    if current not in {None, "rolled", "preparing"}:
        raise ValidationError("Prepared or partially written package can only recover forward")
    if tx_path(root, folder, "manifest.json").exists():
        raise ValidationError("Manifest already prepared; package can only recover forward")
    if current is not None or not _draft_blocking_recovery(root, folder):
        validate(root, check_transactions=False)
    record = recorded_rolls(root, folder)
    if record is not None:
        # A legacy writer may have already started publishing a cancellation.
        # In that case write_abort still requires its exact original bytes.
        if any(check["type"] in REROLL_TYPES for check in record["checks"]):
            require(any(tx_path(root, folder, name).exists() for name in ("abort.json", "abort.json.tmp-v4")),
                    "A paid reroll must finish with the recorded dice; retry the original transaction")
        if record["baseline"] != {name: digest(read_existing(root, name)) for name in ("CAMPAIGN.md", "SAVE.md")}:
            raise ValidationError("Game files changed since recorded roll")
    proposal_path = tx_path(root, folder, "proposal.json")
    if proposal_path.is_file():
        for target in target_list(load_proposal(root, folder)):
            copy = tx_path(root, folder, f"old/{target}")
            if copy.is_file() and digest(read_bounded(copy)) != digest(read_existing(root, target)):
                raise ValidationError("Game file already changed; abort forbidden")
    _check_cancelled_draft(root, folder, current)
    return {"reason": reason, "rolls": record["rolls"] if record else []}


def check_adventure_transition(old: bytes, new: bytes, mechanic: dict, targets: list[str]) -> None:
    """Lifecycle invariants also apply when a legacy proposal omits the mechanic."""
    previous, current = save_sections(old), save_sections(new)
    before, after = previous["Adventure Ledger"], current["Adventure Ledger"]
    old_meta, new_meta = previous["Metadata"], current["Metadata"]
    active = field(old_meta, "Active adventure", "SAVE.md")
    following = field(new_meta, "Active adventure", "SAVE.md")
    active_hash = field(old_meta, "Active adventure sha256", "SAVE.md")
    closing = mechanic.get("type") == "adventure-close"
    if active != "none" and f"adventures/{active}.md" in targets:
        raise ValidationError("The approved active adventure is immutable")
    if not closing:
        if after != before:
            raise ValidationError("Adventure ledger can only change during adventure-close")
        if active != "none" and (active != following or
                                 active_hash != field(new_meta, "Active adventure sha256", "SAVE.md")):
            raise ValidationError("Active adventure change requires adventure-close")
        if active == "none" and following != "none" and (
                following != field(old_meta, "Adventure candidate", "SAVE.md") or
                field(new_meta, "Active adventure sha256", "SAVE.md") !=
                field(old_meta, "Adventure candidate sha256", "SAVE.md")):
            raise ValidationError("Activation requires the approved adventure candidate")
        return
    if (active == "none" or following != "none" or mechanic.get("adventure_id") != active or
            field(new_meta, "Adventure candidate", "SAVE.md") != "none"):
        raise ValidationError("Only the active adventure can be closed")
    entry = (f"- Adventure: {active} | result: {mechanic.get('result')} | reward: granted | "
             f"save-revision: {field(new_meta, 'Save revision', 'SAVE.md')} | sha256: {active_hash}")
    if after != (entry if before == "none" else before + "\n" + entry):
        raise ValidationError("Adventure closure must append exactly one matching ledger entry")


def request_digest(root: Path, folder: Path, targets: list[str]) -> str | None:
    """Associate a rendered candidate with its actual input. Legacy is always full."""
    record = tx_path(root, folder, "render.json")
    intent = tx_path(root, folder, "intent.json")
    if not record.exists() and not intent.exists():
        return None
    if (not record.is_file() or not intent.is_file() or record.stat().st_size > 64 * 1024 or
            intent.stat().st_size > 1024 * 1024):
        raise ValidationError("Incomplete or oversized render request")
    rendered = read_json(record, 64 * 1024)
    actual = digest(read_bounded(intent, JSON_LIMIT))
    if (rendered.get("transaction") != folder.name or
            set(rendered) - {"campaign_id"} != {"transaction", "intent_sha256", "rendered_at", "files"} or
            ("campaign_id" in rendered and ("CAMPAIGN.md" not in targets or
             rendered["campaign_id"] != save_field(read_bounded(tx_path(root, folder, "new/SAVE.md")), "Campaign ID"))) or
            not isinstance(rendered["rendered_at"], str) or rendered["intent_sha256"] != actual):
        raise ValidationError("Transaction intent changed after render")
    names = ["proposal.json"] + [f"new/{target}" for target in targets]
    if rendered.get("files") != {name: digest(read_existing(root, f"transactions/{folder.name}/{name}"))
                                 for name in names}:
        raise ValidationError("Rendered transaction outputs changed")
    return actual


def ordinary_turn(old: bytes, new: bytes, targets: list[str], mechanic: dict) -> bool:
    before, after = save_sections(old), save_sections(new)
    if (field(before["Metadata"], "Workflow stage", "SAVE.md") not in {"playable", "playing"} or
            mechanic.get("type") not in {None, "paid-reroll"} or
            any(t != "SAVE.md" and not t.startswith("characters/") for t in targets)):
        return False

    def structural(section: str) -> list[str]:
        return [line for line in section.splitlines()
                if not line.startswith(("- Save revision:", "- Updated at:", "- Last transition:", "- Campaign time:"))]
    return (structural(before["Metadata"]) == structural(after["Metadata"]) and
            before["Adventure Ledger"] == after["Adventure Ledger"] and
            re.findall(r"(?m)^- Character: (\S+) ", before["Player Characters"]) ==
            re.findall(r"(?m)^- Character: (\S+) ", after["Player Characters"]))


def _preparation_plan(root: Path, folder: Path) -> tuple[str | None, dict]:
    present_status = operation_status(root, folder)
    if present_status not in {None, "rolled", "preparing"}:
        raise ValidationError("Transaction is already prepared")
    _require_single_writer(root, folder)
    proposal = load_proposal(root, folder)
    assert_recorded_rolls(root, folder, proposal)
    targets = target_list(proposal)
    old_save = read_existing(root, "SAVE.md")
    assert old_save is not None
    candidate_save = read_bounded(tx_path(root, folder, "new/SAVE.md"))
    intent_sha = request_digest(root, folder, targets)
    mechanic = proposal.get("mechanic", {})
    fast = intent_sha is not None and ordinary_turn(old_save, candidate_save, targets, mechanic)
    check_pause_transition(old_save, candidate_save, proposal)
    check_adventure_transition(old_save, candidate_save, mechanic, targets)
    overlays: dict[str, bytes] = {}
    files: dict[str, dict[str, str | None]] = {}
    for target in targets:
        new_path = tx_path(root, folder, f"new/{target}")
        new_data = read_bounded(new_path)
        old_data = read_existing(root, target)
        if not new_data or new_data == old_data:
            raise ValidationError(f"Missing change: {target}")
        if fast and target.startswith("characters/"):
            if old_data is None:
                fast = False
            else:
                before = sheet_sections(old_data, target)
                after = sheet_sections(new_data, target)
                if any(before[key] != after[key] for key in ("Identity", "Awards", "Base Statistics")) or (
                        field(before["Metadata"], "Character status", target) !=
                        field(after["Metadata"], "Character status", target)):
                    fast = False
        if old_data is not None:
            old_path = tx_path(root, folder, f"old/{target}")
            if old_path.is_file() and read_bounded(old_path) != old_data:
                raise ValidationError(f"Existing pre-write copy no longer matches state: {target}")
        overlays[target] = new_data
        files[target] = {"old": digest(old_data), "new": digest(new_data)}
    baseline = validate(root, turn=fast, check_transactions=False)
    if baseline["configuration_revision"] != proposal["expected_configuration_revision"] or baseline["save_revision"] != proposal["expected_save_revision"]:
        raise ValidationError("Stale expected campaign/save revision")
    mechanic_type = mechanic.get("type")
    before_truths = save_truths(old_save)
    after_truths = save_truths(overlays["SAVE.md"])
    before_item_effects = save_item_effects(old_save)
    after_item_effects = save_item_effects(overlays["SAVE.md"])
    for item_id in set(before_truths) & set(after_truths):
        if item_truth_definition(before_truths[item_id]) != item_truth_definition(after_truths[item_id]):
            raise ValidationError(f"Prior Item Truth was rewritten: {item_id}")
        old_attempts, new_attempts = before_truths[item_id]["attempts"], after_truths[item_id]["attempts"]
        if new_attempts[:len(old_attempts)] != old_attempts:
            raise ValidationError(f"Prior identification attempts were rewritten: {item_id}")
    if before_truths != after_truths and mechanic_type not in {
            "inventory-change", "item-effect", "item-identification", "item-identification-reroll", "adventure-close"}:
        raise ValidationError("Item Truth Registry change requires an explicit mechanic")
    if before_item_effects != after_item_effects and mechanic_type not in {"item-effect", "item-curse-removal"}:
        raise ValidationError("Item Effect Ledger change requires an explicit mechanic")
    advancing = save_field(candidate_save, "Last transition").split(";", 1)[0] == "kind=character-level-up"
    for target, new_data in overlays.items():
        if not target.startswith("characters/"):
            continue
        old_data = read_existing(root, target)
        if old_data is None:
            continue
        before_sections = sheet_sections(old_data, target)
        after_sections = sheet_sections(new_data, target)
        old_status = field(before_sections["Metadata"], "Character status", target)
        if old_status != "creating" and field(after_sections["Metadata"], "Character status", target) == "creating":
            raise ValidationError("An existing character cannot return to creation")
        if old_status != "creating" and before_sections["Identity"] != after_sections["Identity"]:
            advancing |= (field(before_sections["Identity"], "Class and level", target).split()[-1] !=
                          field(after_sections["Identity"], "Class and level", target).split()[-1])
        if mechanic_type != "adventure-close" and before_sections["Awards"] != after_sections["Awards"]:
            raise ValidationError("Prior Awards cannot change outside adventure-close")
        before_item_events = inventory_events(before_sections["Inventory Events"], target)
        after_item_events = inventory_events(after_sections["Inventory Events"], target)
        if after_item_events[:len(before_item_events)] != before_item_events:
            raise ValidationError(f"Prior Inventory Events were rewritten: {target}")
        inventory_changed = any(before_sections[name] != after_sections[name]
                                for name in ("Equipment", "Inventory", "Inventory Events"))
        if inventory_changed and mechanic_type == "item-curse-removal":
            item_id = proposal["mechanic"].get("item")
            if not isinstance(item_id, str) or item_id not in before_truths:
                raise ValidationError("Curse removal requires an existing Item Truth")
            check_curse_projection(target, old_data, new_data, item_id, before_truths[item_id], after_item_effects)
        elif inventory_changed and mechanic_type not in {
                "inventory-change", "item-effect", "adventure-close", "item-identification", "item-identification-reroll"}:
            raise ValidationError(f"Inventory change requires an explicit mechanic: {target}")
    if advancing:
        from level_up import check_approval
        check_approval(root, folder, baseline, proposal, overlays)
    check_mechanic(root, folder, proposal, overlays)
    candidate = validate(root, turn=fast, overrides=overlays, check_transactions=False)
    check_stage_step(baseline["workflow_stage"], candidate["workflow_stage"])
    if candidate["save_revision"] != baseline["save_revision"] + 1:
        raise ValidationError("SAVE revision must increase exactly once")
    config_step = 1 if "CAMPAIGN.md" in targets else 0
    if candidate["configuration_revision"] != baseline["configuration_revision"] + config_step:
        raise ValidationError("Configuration revision change is invalid")
    for target in targets:
        if not target.startswith("characters/"):
            continue
        old = read_existing(root, target)
        before = re.search(rb"(?m)^- Character revision: ([0-9]+)$", old) if old else None
        after = re.search(rb"(?m)^- Character revision: ([0-9]+)$", overlays[target])
        if not after or int(after.group(1)) != (int(before.group(1)) + 1 if before else 1):
            raise ValidationError(f"Character revision must increase exactly once: {target}")
        relative = target
        if old is not None:
            old_opening, old_events = sheet_events(old, relative)
            new_opening, new_events = sheet_events(overlays[target], relative)
            if old_opening != new_opening or new_events[:len(old_events)] != old_events:
                raise ValidationError(f"Opening GP or prior currency events were rewritten: {target}")
            if any(event[0] != folder.name for event in new_events[len(old_events):]):
                raise ValidationError(f"New currency events require current transaction ID: {target}")
    from turn_context import assert_bootstrap_available
    assert_bootstrap_available(root, candidate, overlays)
    manifest = {"proposal": proposal, "files": files, "candidate": candidate,
                "intent_sha256": intent_sha,
                "roll_sha256": digest(read_existing(root, f"transactions/{folder.name}/rolls.json")),
                "baseline": {"CAMPAIGN.md": digest(read_existing(root, "CAMPAIGN.md")),
                             "SAVE.md": digest(read_existing(root, "SAVE.md"))}}
    return present_status, manifest


def _manifest_bytes(manifest: dict) -> bytes:
    data = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(data) > MANIFEST_LIMIT:
        raise ValidationError("Oversized prepared manifest")
    return data


@serialized_writer
def prepare(root: Path, folder: Path) -> dict:
    status = tx_path(root, folder, "status")
    present_status, manifest = _preparation_plan(root, folder)
    targets = target_list(manifest["proposal"])
    if present_status in {None, "rolled"}:
        write_durable(status, b"preparing\n", resume=True)
    for target in targets:
        old_data = read_existing(root, target)
        if old_data is not None:
            old_path = tx_path(root, folder, f"old/{target}")
            if not old_path.is_file():
                write_durable(old_path, old_data, resume=True)
    manifest_path = tx_path(root, folder, "manifest.json")
    manifest_bytes = _manifest_bytes(manifest)
    if manifest_path.is_file():
        if read_bounded(manifest_path, MANIFEST_LIMIT) != manifest_bytes:
            raise ValidationError("Already prepared manifest differs from resumed candidate")
    else:
        write_durable(manifest_path, manifest_bytes, resume=True)
    write_durable(status, b"prepared\n", resume=True)
    return manifest["candidate"]


def _verify_prepared_rolls(root: Path, folder: Path, manifest: dict) -> None:
    # recorded_rolls validates every receipt, the aggregate hash and proposal.
    # During recovery some canonical files may already contain the new state.
    record = recorded_rolls(root, folder)
    if record is None:
        if manifest["roll_sha256"] is not None:
            raise ValidationError("Prepared transaction lost its durable roll record")
        return
    proposal = manifest["proposal"]
    if (record["baseline"] != manifest["baseline"] or
            record["configuration_revision"] != proposal["expected_configuration_revision"] or
            record["save_revision"] != proposal["expected_save_revision"]):
        raise ValidationError("Roll record differs from the prepared baseline")


def _verify_prepared_package(root: Path, folder: Path, manifest: dict) -> None:
    """Check the original request before applying or acknowledging its result."""
    _verify_prepared_rolls(root, folder, manifest)
    if load_proposal(root, folder) != manifest["proposal"]:
        raise ValidationError("Prepared proposal changed")
    # Legacy proposals have neither renderer metadata nor an intent digest.
    if request_digest(root, folder, list(manifest["files"])) != manifest.get("intent_sha256"):
        raise ValidationError("Prepared request changed")


def _verify_committed_package(root: Path, folder: Path, manifest: dict) -> None:
    if any(tx_path(root, folder, name).exists() for name in ("abort.json", "abort.json.tmp-v4", "status.tmp-v4")):
        raise ValidationError("Conflicting transaction status")
    _verify_package_contents(root, folder, manifest)


def _verify_package_contents(root: Path, folder: Path, manifest: dict) -> None:
    _verify_prepared_package(root, folder, manifest)
    check_receipt_save(root, folder, manifest)
    for target, versions in manifest["files"].items():
        for version, expected in versions.items():
            raw = read_existing(root, f"transactions/{folder.name}/{version}/{target}")
            if digest(raw) != expected:
                raise ValidationError(f"Changed transaction copy: {folder.name}/{version}/{target}")


def _replay_receipt(root: Path, folder: Path, manifest: dict) -> dict:
    _verify_committed_package(root, folder, manifest)
    revision = manifest["proposal"]["expected_configuration_revision"]
    current = validate(root)
    receipt = manifest["candidate"]
    if (receipt["campaign_id"] != current["campaign_id"] or
            receipt["configuration_revision"] > current["configuration_revision"] or
            receipt["save_revision"] > current["save_revision"] or
            (receipt["save_revision"] == current["save_revision"] and
             manifest["files"]["SAVE.md"]["new"] != digest(read_existing(root, "SAVE.md")))):
        raise ValidationError("Invalid transaction receipt")
    history = ReceiptHistory.for_replay(root, folder, revision, receipt["save_revision"])
    history.check(manifest, committed=True)
    return {**receipt, "transaction": folder.name, "replayed": True,
            "current_save_revision": current["save_revision"]}


@serialized_writer
def apply_or_recover(root: Path, folder: Path, *, recovery: bool = True) -> dict:
    status = operation_status(root, folder)
    if status in {None, "rolled"}:
        temp = tx_path(root, folder, "status.tmp-v4")
        if temp.exists() and read_bounded(temp, STATUS_LIMIT) == b"preparing\n":
            status = "preparing"
        elif recovery:
            # Finish only the dice publication. There is no approved candidate
            # to apply yet, and returning a check result here could leak DM dice.
            record = recorded_rolls(root, folder, recover_receipt=True,
                                    resume=lambda data: _check_roll_recovery(root, folder, data))
            if record is not None:
                return {"status": "rolled", "transaction": folder.name, "roll_id": record["rolls"][-1]["id"]}
    if status == "preparing":
        prepare(root, folder)
        recovery = True
        status = "prepared"
    if status == "committed":
        return _replay_receipt(root, folder, prepared_manifest(root, folder))
    if status != "prepared":
        raise ValidationError("Transaction status is not prepared")
    overlays, candidate, fast = _application_plan(root, folder, recovery=recovery)
    for target, data in overlays.items():
        target_path = canonical_path(root, target)
        if read_existing(root, target) != data or pending_write(target_path, data):
            write_durable(target_path, data, resume=True)
    verified = validate(root, turn=fast, check_transactions=False)
    if verified != candidate:
        raise ValidationError("Written state failed verification; recover before play")
    write_durable(tx_path(root, folder, "status"), b"committed\n", resume=True)
    return validate(root, turn=fast)


def _application_plan(root: Path, folder: Path, *, recovery: bool) -> tuple[dict[str, bytes], dict, bool]:
    status_path = tx_path(root, folder, "status")
    _require_single_writer(root, folder)
    manifest = prepared_manifest(root, folder)
    _verify_prepared_package(root, folder, manifest)
    files = manifest["files"]
    targets = target_list(manifest["proposal"])
    fast = manifest["candidate"].get("scope") == "turn" and not recovery
    if "CAMPAIGN.md" not in targets and digest(read_existing(root, "CAMPAIGN.md")) != manifest["baseline"]["CAMPAIGN.md"]:
        raise ValidationError("Campaign settings changed after transaction preparation")
    if set(files) != set(targets):
        raise ValidationError("Prepared manifest target mismatch")
    overlays: dict[str, bytes] = {}
    if pending_write(status_path, b"committed\n"):
        fast = False
    for target in targets:
        new_path = tx_path(root, folder, f"new/{target}")
        new_data = read_bounded(new_path)
        old_data = read_existing(root, target)
        if digest(new_data) != files[target]["new"]:
            raise ValidationError(f"Prepared new copy changed: {target}")
        if digest(old_data) not in {files[target]["old"], files[target]["new"]}:
            raise ValidationError(f"Target changed outside transaction: {target}")
        target_path = canonical_path(root, target)
        if pending_write(target_path, new_data) or digest(old_data) == files[target]["new"]:
            fast = False
        if files[target]["old"] is not None:
            copy = read_bounded(tx_path(root, folder, f"old/{target}"))
            if digest(copy) != files[target]["old"]:
                raise ValidationError(f"Recoverable old copy changed: {target}")
        overlays[target] = new_data
    candidate = validate(root, turn=fast, overrides=overlays, check_transactions=False)
    check_pause_transition(read_bounded(tx_path(root, folder, "old/SAVE.md")), overlays["SAVE.md"],
                           manifest["proposal"])
    expected = dict(manifest["candidate"])
    if not fast and expected.get("scope") == "turn":
        expected.update(scope="full", local_reference_hashes_verified=True)
    if candidate != expected:
        raise ValidationError("Prepared candidate no longer validates identically")
    if not fast:
        from turn_context import assert_bootstrap_available
        assert_bootstrap_available(root, candidate, overlays)
    return overlays, candidate, fast


@serialized_writer
def resolve_check(root: Path, identifier: str, roll_id: str, expression: str, mode: str, dc: int,
                  reroll_origin: str | None = None, actor: str | None = None,
                  resolution: str | None = None, visibility: str = "public",
                  check_type: str | None = None) -> dict:
    """Open a transaction and persist its first model-facing check in one call."""
    if re.fullmatch(r"[0-9]{8}", identifier) is None:
        raise ValidationError("Transaction ID must contain exactly eight digits")
    folder = transaction_folder(root, identifier, missing=True)
    if not folder.exists():
        _require_roll_allowed(save_field(read_existing(root, "SAVE.md"), "Campaign status"))
    # Check history once under the same lock, including on a replay. The
    # low-level roll command still permits reading an existing receipt.
    # _persist_roll creates the folder and reserves its receipt before drawing.
    return roll_once(root, folder, roll_id, expression, mode, dc, reroll_origin, actor,
                     resolution, visibility, check_type, check_replay_writer=True)


def commit_intent(root: Path, identifier: str, *, expected_intent_sha256: str | None = None) -> dict:
    """Bind the request before waiting so a competing draft cannot replace it."""
    folder = transaction_folder(root, identifier)
    request = tx_path(root, folder, "intent.json")
    if not request.is_file():
        raise ValidationError("Transaction ID conflict: the original intent is unavailable")
    original = digest(read_bounded(request, JSON_LIMIT))
    if expected_intent_sha256 is not None and original != expected_intent_sha256:
        raise ValidationError("Transaction ID conflict: unexpected intent SHA-256")
    return _commit_bound_intent(root, identifier, original)


@serialized_writer
def _commit_bound_intent(root: Path, identifier: str, original: str) -> dict:
    folder = transaction_folder(root, identifier)
    request = tx_path(root, folder, "intent.json")
    status = operation_status(root, folder)
    recovery = status in {"preparing", "prepared"}
    if status in {None, "rolled"}:
        from state_render import render
        render(root, identifier, expected_intent_sha256=original)
        prepare(root, folder)
    elif status == "preparing":
        if digest(read_bounded(request, JSON_LIMIT)) != original:
            raise ValidationError("Transaction ID conflict: changed intent during preparation")
        prepare(root, folder)
    elif status not in {"prepared", "committed"}:
        raise ValidationError("Transaction cannot be committed from its current status")
    manifest = prepared_manifest(root, folder)
    if original != manifest.get("intent_sha256") or digest(read_bounded(request, JSON_LIMIT)) != original:
        raise ValidationError("Transaction ID conflict: the original intent differs or is unavailable")
    if status == "committed":
        return _replay_receipt(root, folder, manifest)
    result = apply_or_recover(root, folder, recovery=recovery)
    return {**result, "transaction": identifier, "replayed": False}


def main() -> int:
    parser = Parser(description=__doc__)
    parser.add_argument("operation", choices=(
        "begin", "resolve-check", "commit-intent", "submit-workshop", "roll", "prepare", "apply", "recover", "abort",
        "diagnose",
    ))
    parser.add_argument("transaction_id", nargs="?")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--roll-id")
    parser.add_argument("--expression")
    parser.add_argument("--mode", default="normal")
    parser.add_argument("--dc", type=int)
    parser.add_argument("--reroll-origin")
    parser.add_argument("--actor")
    parser.add_argument("--resolution")
    parser.add_argument("--visibility", choices=("public", "dm"), default="public")
    parser.add_argument("--check-type", choices=("check", "item-identification", "item-effect",
                                                 "item-curse-removal", "paid-reroll", "item-identification-reroll"))
    parser.add_argument("--reason")
    parser.add_argument("--intent-sha256", type=str.lower, help="Expected SHA-256 of the exact intent.json bytes")
    arguments = parser.parse_args()
    if arguments.operation != "diagnose" and arguments.transaction_id is None:
        parser.error("A transaction ID is required")
    try:
        root = arguments.root.resolve(strict=True)
        if arguments.intent_sha256 is not None and arguments.operation != "commit-intent":
            raise ValidationError("--intent-sha256 requires commit-intent")
        if arguments.operation == "diagnose":
            from diagnostics import diagnose
            result = diagnose(root, arguments.transaction_id)
        elif arguments.operation == "submit-workshop":
            from workshop_render import read_request, submit
            result = submit(root, arguments.transaction_id, read_request(sys.stdin.buffer))
        elif arguments.operation == "begin":
            result = begin(root, arguments.transaction_id)
        elif arguments.operation != "resolve-check":
            folder = transaction_folder(root, arguments.transaction_id)
        if arguments.operation in {"begin", "submit-workshop", "diagnose"}:
            pass
        elif arguments.operation in {"roll", "resolve-check"}:
            if arguments.roll_id is None or arguments.expression is None or arguments.dc is None:
                raise ValidationError("Roll requires --roll-id, --expression and --dc")
            if arguments.operation == "resolve-check":
                result = resolve_check(root, arguments.transaction_id, arguments.roll_id,
                                       arguments.expression, arguments.mode, arguments.dc,
                                       arguments.reroll_origin, arguments.actor, arguments.resolution,
                                       arguments.visibility, arguments.check_type)
            else:
                result = roll_once(root, folder, arguments.roll_id, arguments.expression, arguments.mode,
                                   arguments.dc, arguments.reroll_origin, arguments.actor,
                                   arguments.resolution, arguments.visibility, arguments.check_type)
        elif arguments.operation == "commit-intent":
            result = commit_intent(root, arguments.transaction_id, expected_intent_sha256=arguments.intent_sha256)
        elif arguments.operation == "abort":
            result = abort(root, folder, arguments.reason or "")
        elif arguments.operation == "prepare":
            result = prepare(root, folder)
        else:
            result = apply_or_recover(root, folder, recovery=arguments.operation == "recover")
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 0
    except (ValidationError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            OverflowError, RecursionError) as error:
        return failure(error, tx=arguments.transaction_id, operation=arguments.operation)

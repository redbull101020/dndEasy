"""Read-only recovery advice. Never include campaign text, errors or roll data in replies."""
from __future__ import annotations

import json
from pathlib import Path

from runtime_model import (STAGES, ValidationError, WriterBusy, canonical_number, field,
                           pause_action, require)
from state_commit import (ReceiptHistory, _application_plan, _cancellation_plan, _check_roll_recovery,
                          _manifest_bytes, _preparation_plan, _verified_cancellation, _verify_committed_package)
from transaction_checks import REROLL_TYPES, TX_ID, validate_rolls
from transaction_rules import roll_publication_plan, save_sections
from transaction_store import (ABORT_LIMIT, JSON_LIMIT, MANIFEST_LIMIT, STATUS_LIMIT, digest,
                               load_json, pending_write, prepared_manifest, read_bounded,
                               read_existing, read_json, read_status, transaction_folder,
                               tx_path, writer_lock)
from v4_core import _safe_path, validate


def _advice(action: str, text: str, code: str | None = None) -> dict:
    return {"can_continue": action == "bootstrap", "action": action, "message": text, "code": code}


def _position(root: Path) -> tuple[dict, dict]:
    # A partial apply may have replaced SAVE before the linked sheets. Only
    # expose checked identifiers and counters, even if full validation fails.
    save = read_existing(root, "SAVE.md")
    meta = save_sections(save)["Metadata"]
    stage = field(meta, "Workflow stage", "SAVE.md")
    require(stage in STAGES, "Invalid stage")

    def number(key):
        return canonical_number(field(meta, key, "SAVE.md"), key, "SAVE.md")

    public = {"workflow_stage": stage, "save_revision": number("Save revision"),
              "configuration_revision": number("Campaign configuration revision")}
    return public, {**public, "campaign_id": field(meta, "Campaign ID", "SAVE.md")}


def _check_pending_cancel(root: Path, folder: Path, status: str | None) -> None:
    path = tx_path(root, folder, "abort.json")
    temp = tx_path(root, folder, "abort.json.tmp-v4")
    require(path.exists() != temp.exists() and not tx_path(root, folder, "manifest.json").exists(),
            "Conflicting cancellation records")
    raw = read_bounded(path if path.exists() else temp, ABORT_LIMIT)
    cancellation = load_json(raw, "abort.json")
    validate_rolls(cancellation.get("rolls"))
    reason = cancellation.get("reason")
    require(isinstance(reason, str) and reason.strip() and len(reason) <= 1000, "Bad cancellation")
    expected = _cancellation_plan(root, folder, status, reason)
    require(raw == (json.dumps(expected, ensure_ascii=False, sort_keys=True) + "\n").encode(),
            "Incomplete cancellation")
    if pending_write(tx_path(root, folder, "status"), b"aborted\n"):
        require(path.exists(), "Missing cancellation")


def _check_commit(root: Path, folder: Path, position: dict, history: ReceiptHistory) -> None:
    # This optional audit is deliberately stricter than a normal turn. Verify
    # receipts against their own saved revisions, not the most recent sheet.
    manifest = prepared_manifest(root, folder)
    _verify_committed_package(root, folder, manifest)
    history.check(manifest, committed=True)
    receipt = manifest["candidate"]
    require(receipt["configuration_revision"] <= position["configuration_revision"] and
            receipt["campaign_id"] == position["campaign_id"], "Unrelated receipt")


def _check_preparing(root: Path, folder: Path) -> None:
    status, plan = _preparation_plan(root, folder)
    pending_write(tx_path(root, folder, "status"), b"prepared\n" if status == "preparing" else b"preparing\n")
    for target, pair in plan["files"].items():
        if pair["old"]:
            pending_write(tx_path(root, folder, f"old/{target}"), read_existing(root, target))
    manifest = tx_path(root, folder, "manifest.json")
    data = _manifest_bytes(plan)
    if manifest.exists():
        require(read_bounded(manifest, MANIFEST_LIMIT) == data, "Changed preparation")
    pending_write(manifest, data)


def _draft(root: Path, folder: Path, state: dict, record: dict | None) -> dict:
    from state_render import check_output, compact_json, load_intent, render_history
    from workshop_render import preview, workshop

    rolled = record is not None
    intent_path = tx_path(root, folder, "intent.json")
    temp = tx_path(root, folder, "intent.json.tmp-v4")
    if temp.exists():
        intent = read_json(temp, JSON_LIMIT)
        require(not intent_path.exists() and not rolled and workshop(intent) and
                pending_write(intent_path, compact_json(intent)) and all(p == temp for p in folder.iterdir()),
                "Invalid workshop draft")
        preview(root, intent, current=folder)
        return _advice("retry-same-request", "Повторите submit-workshop с исходным номером и утверждёнными данными.")
    if intent_path.exists():
        intent, raw = load_intent(root, folder)
        prior, plan = render_history(root, folder, digest(raw))
        # Older writers could add paid dice to a different, interrupted request.
        # Neither replacing its pinned intent nor cancelling the dice is valid.
        if plan and record and record["checks"][0]["type"] in REROLL_TYPES:
            check = record["checks"][0]
            mechanic = intent.get("mechanic", {})
            if any(mechanic.get(key) != check[key] for key in ("type", "actor", "resolution", "origin_transaction")):
                return _advice("inspect-receipt", "Платный переброс и прерванная заявка относятся к разным "
                               "действиям. Сохраните пакет для проверки. Не повторяйте бросок.", "CONFLICT")
        if any(intent["expected_" + key] != state[key] for key in ("save_revision", "configuration_revision")):
            return _advice("inspect", "Ревизия устарела. Проверьте черновик и возможность отмены.", "STALE_REVISION")
        pause_action(intent, state["campaign_status"], state["workflow_stage"], rolled)
        if workshop(intent):
            require(not rolled, "Unexpected roll")
            preview(root, intent, current=folder)
        if plan:
            for name in plan["files"]:
                check_output(root, folder, name, prior, plan)
        return _advice("commit-intent", "Сверьте исходный запрос и повторите commit-intent с тем же номером.")
    require(not any(tx_path(root, folder, name).exists() for name in
                    ("render.json", "render.json.tmp-v4", "render-pending.json", "render-pending.json.tmp-v4")),
            "Lost original intent")
    if tx_path(root, folder, "proposal.json").exists():
        _check_preparing(root, folder)
        return _advice("prepare", "Продолжите подготовку исходного пакета через prepare с тем же номером.")
    if rolled:
        return _advice("retry-same-request", "Получите уже сохранённый результат через roll с теми же "
                       "параметрами. Завершите исходный ход без нового броска.")
    return _advice("inspect", "Проверьте незавершённый черновик. Продолжите исходную заявку или согласуйте отмену.")


def _pending(root: Path, folder: Path, status: str | None, state: dict | None) -> dict:
    if any(tx_path(root, folder, name).exists() for name in ("abort.json", "abort.json.tmp-v4")):
        _check_pending_cancel(root, folder, status)
        return _advice("retry-abort", "Повторите abort с тем же номером и первоначальной причиной.")
    temp = tx_path(root, folder, "status.tmp-v4")
    writing = read_bounded(temp, STATUS_LIMIT) if temp.exists() else None
    if status == "prepared":
        _application_plan(root, folder, recovery=True)
    elif status == "preparing" or writing == b"preparing\n":
        _check_preparing(root, folder)
    else:
        require(not tx_path(root, folder, "manifest.json").exists() and writing in {None, b"rolled\n"},
                "Inconsistent pending operation")
        record, writes = roll_publication_plan(
            root, folder, recover_receipt=True, resume=lambda data: _check_roll_recovery(root, folder, data))
        if writes:
            return _advice("recover-roll", "Вызовите recover с тем же номером для публикации сохранённых костей. "
                           "Получите их через roll с прежними параметрами. Новый бросок запрещён.")
        require(record or not writing, "Missing roll data")
        return _draft(root, folder, state, record)
    return _advice("recover", "Завершите запись через recover с тем же номером. Не меняйте пакет и не отменяйте его.")


def _inspect(root: Path, identifier: str | None, report: dict) -> dict:
    counters, position = _position(root)
    report.update(counters)
    directory = _safe_path(root, "transactions", directory=True)
    pending = []
    history = ReceiptHistory(root)
    selected = None
    for path in directory.iterdir():
        if not TX_ID.fullmatch(path.name):
            continue
        report.update(transaction=path.name, transaction_status=None)
        folder = transaction_folder(root, path.name)
        status = read_status(root, folder)
        report["transaction_status"] = status or "open"
        if path.name == identifier:
            selected = status or "open"
        if status == "committed":
            _check_commit(root, folder, position, history)
        elif status == "aborted":
            _verified_cancellation(root, folder, history)
        else:
            pending.append((folder, status))
    report.update(transaction=identifier, transaction_status=selected)
    if len(pending) > 1:
        return _advice("inspect", "Несколько незавершённых операций. Остановите запись и проверьте пакеты.", "CONFLICT")
    if pending:
        folder, status = pending[0]
        report.update(transaction=folder.name, transaction_status=status or "open")
        if identifier and identifier != folder.name:
            return _advice("inspect", "Сначала проверьте указанную незавершённую операцию.", "CONFLICT")
        # During apply a mixed canonical tree is expected. Validate its exact
        # proposed overlay and each old/new file in _application_plan instead.
        state = None if status == "prepared" else validate(root, check_transactions=False)
        if status == "prepared":
            # The new settings may already be in place during partial apply.
            history.check(prepared_manifest(root, folder), committed=False)
        return _pending(root, folder, status, state)
    if identifier and not selected:
        return _advice("inspect", "Операция с этим номером не найдена. Проверьте номер.", "VALIDATION")
    state = validate(root, check_transactions=False)
    from turn_context import assert_bootstrap_available
    assert_bootstrap_available(root, state, {})
    if state["campaign_status"] == "paused":
        return _advice("resume", "Игра на паузе. Возобновление возможно только по явной просьбе.", "PAUSED")
    if state["campaign_status"] == "ended":
        return _advice("read-only", "Кампания завершена. Доступны чтение и прежние квитанции.")
    return _advice("bootstrap", "Получите актуальный контекст через turn_context bootstrap.")


def diagnose(root: Path, identifier: str | None = None) -> dict:
    """PASS describes the diagnosis, not permission to play or a committed turn."""
    require(identifier is None or isinstance(identifier, str) and TX_ID.fullmatch(identifier),
            "Transaction ID must contain exactly eight digits")
    report = {"status": "PASS", "transaction": identifier, "transaction_status": None,
              "workflow_stage": None, "save_revision": None, "configuration_revision": None}
    try:
        with writer_lock(root):
            advice = _inspect(root, identifier, report)
    except WriterBusy:
        advice = _advice("retry-same-request", "Дождитесь завершения записи и повторите диагностику.", "WRITER_BUSY")
    except (ValidationError, OSError, KeyError, ValueError, TypeError, IndexError, AttributeError,
            OverflowError, RecursionError):
        # Exception text may contain campaign values, secret names or paths.
        if report["transaction"]:
            advice = _advice("inspect-receipt", "Остановите запись. Сохраните пакет и временные файлы для проверки. "
                             "Не повторяйте бросок.", "RECOVERY_BLOCKED")
        else:
            advice = _advice("inspect", "Проверьте целостность кампании до продолжения.", "VALIDATION")
    return {**report, **advice}

"""Stable diagnostics for commands that process user-provided data."""
from __future__ import annotations
import argparse
import json
import re
import sys

from runtime_model import WriterBusy


def failure(error: Exception, *, tx: str | None = None, operation: str = "read",
            code: str | None = None, field: str | None = None) -> int:
    message = str(error)
    tx = tx if isinstance(tx, str) and re.fullmatch(r"[0-9]{8}", tx) else None
    action = "inspect"
    if code == "USAGE":
        action = "check-arguments"
    elif isinstance(error, WriterBusy):
        code, field, action = "WRITER_BUSY", "transaction", "retry-same-request"
    elif getattr(error, "field", None):
        code, field, action = "INVALID_INPUT", error.field, "correct-input"
    elif "paused" in message.lower():
        code, field, action = "PAUSED", "campaign_status", "resume"
    elif "stale" in message.lower():
        code, field, action = "STALE_REVISION", "save_revision", "bootstrap"
    elif "conflict" in message.lower():
        code, field, action = "CONFLICT", "transaction", "inspect-receipt"
    elif isinstance(error, OSError):
        code, field = "IO_ERROR", "path"
    elif operation in {"recover", "apply"}:
        code, field = "RECOVERY_BLOCKED", "transaction"
    elif isinstance(error, (KeyError, IndexError, TypeError, AttributeError, ValueError, RecursionError, OverflowError)):
        code = "INVALID_INPUT"
        if isinstance(error, KeyError):
            field = str(error.args[0])
        if operation in {"commit-intent", "render"}:
            action = "inspect-input"
    result = {"status": "FAIL", "code": code or "VALIDATION", "field": (field or operation)[:160],
              "transaction": tx, "action": action, "message": message[:500]}
    print(json.dumps(result, ensure_ascii=True, sort_keys=True), file=sys.stderr)
    return 2 if code == "USAGE" else 1


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise SystemExit(failure(ValueError(message), code="USAGE", field="arguments"))

"""CLI for v4 campaign validation. Full by default; --turn skips large source hash."""

from __future__ import annotations

if __name__ == "__main__":
    # Compatibility entry. The supported command starts trusted.py directly.
    import subprocess
    import sys
    from pathlib import Path
    raise SystemExit(subprocess.call([sys.executable, "-I", "-B", "-S", "-X", "utf8",
                                    str(Path(__file__).resolve().parents[1] / "trusted.py"),
                                    "validate_runtime", *sys.argv[1:]]))

from cli_errors import Parser, failure
import json
import sys
from pathlib import Path

from transaction_store import writer_lock
from v4_core import ValidationError, validate


def main() -> int:
    parser = Parser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--turn", action="store_true")
    arguments = parser.parse_args()
    try:
        with writer_lock(arguments.root):
            result = validate(arguments.root, turn=arguments.turn)
    except (ValidationError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            OverflowError, RecursionError) as error:
        return failure(error, operation="validate_runtime")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return 0

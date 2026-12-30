"""Verify a V4.3 Alpha 1 distribution before loading any project module.

Start this independently checked file with python -I -B -S -X utf8.
The release digest or this launcher's digest must come from a trusted channel.
"""
from __future__ import annotations

import hashlib
import importlib.abc
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys

PIN = "2bb9225db781c93f9182656f7b5af778ab89510df599df6d0c9ce10d2fa7c955"
COMMANDS = {"validate_runtime", "turn_context", "state_commit", "state_render", "dice", "build_release", "snapshot"}
MAX_BYTES = 2 * 1024 * 1024


def read_file(root: Path, name: str) -> bytes:
    if not re.fullmatch(r"(?:[a-zA-Z0-9_-]+/)*[.a-zA-Z0-9_-]+\.(?:md|py|json)", name):
        raise ValueError("Invalid manifest path")
    path = root
    for part in name.split("/"):
        path = path / part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Linked distribution path: " + name)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
        raise ValueError("Invalid distribution file: " + name)
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Oversized file: " + name)
    return data


def verify_sources(root: Path) -> dict[str, bytes]:
    raw = read_file(root, "TRUSTED.json")
    if hashlib.sha256(raw).hexdigest() != PIN:
        raise ValueError("Unexpected TRUSTED.json fingerprint")
    files = json.loads(raw)
    required = {"tools/" + cmd + ".py" for cmd in COMMANDS} | {"tools/v4_core.py", "SETUP_GUIDE.md", "AGENTS.md"}
    if not isinstance(files, dict) or not required <= files.keys():
        raise ValueError("Missing trusted files")
    modules = {}
    for name, expected in files.items():
        data = read_file(root, name)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Fingerprint mismatch: " + name)
        if name.startswith("tools/") and name.endswith(".py"):
            modules[Path(name).stem] = data
    return modules


class VerifiedModules(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Compile the verified bytes directly. Never load .pyc from the campaign."""
    def __init__(self, root: Path, sources: dict[str, bytes]):
        self.root, self.sources = root, sources

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.sources:
            return importlib.util.spec_from_loader(fullname, self)
        return None

    def exec_module(self, module):
        name = module.__name__
        module.__file__ = str(self.root / "tools" / (name + ".py"))
        exec(compile(self.sources[name], module.__file__, "exec"), module.__dict__)


def main() -> int:
    if not sys.flags.isolated or not sys.flags.no_site:
        print("Use python -I -B -S -X utf8 trusted.py <command>", file=sys.stderr)
        return 2
    root = Path(__file__).resolve().parent
    try:
        sources = verify_sources(root)
        cmd = sys.argv[1] if len(sys.argv) > 1 else "verify"
        if cmd == "verify":
            print(json.dumps({"status": "PASS", "manifest": PIN, "python": sys.version.split()[0],
                              "executable": sys.executable, "utf8": sys.flags.utf8_mode}))
            return 0
        if cmd not in COMMANDS:
            raise ValueError("Unknown trusted command")
    except (OSError, ValueError) as error:
        print(json.dumps({"status": "FAIL", "code": "INTEGRITY", "field": "distribution",
                          "transaction": None, "action": "restore-trusted-copy", "message": str(error)}), file=sys.stderr)
        return 1
    sys.meta_path.insert(0, VerifiedModules(root, sources))
    sys.argv.pop(0)
    from cli_errors import failure
    from runtime_model import ValidationError
    try:
        return __import__(cmd).main()
    except (ValidationError, OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError,
            AttributeError, RecursionError, OverflowError) as error:
        return failure(error, operation=cmd)


if __name__ == "__main__":
    raise SystemExit(main())

"""Development only. Review the diff and run --test before using --seal on the same tree."""
from pathlib import Path
import argparse
import hashlib
import json
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import build_release
import v4_core


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write(path: Path, text: str) -> None:
    if path.is_symlink() or path.stat().st_nlink != 1:
        raise ValueError("Refusing to modify a linked file")
    path.write_text(text, encoding="utf-8", newline="\n")


def seal(hashes: dict[str, str]) -> None:
    build_release.audit_sources(ROOT)
    if v4_core.validate(ROOT)["workflow_stage"] != "new":
        raise ValueError("Only seal a clean template")
    core = ROOT / "tools/v4_core.py"
    text = core.read_text(encoding="utf-8")
    for name, value in hashes.items():
        text, count = re.subn('"' + re.escape(name) + r'": "[0-9a-f]{64}"',
                              f'"{name}": "{value}"', text)
        if count != 1:
            raise ValueError(f"Missing or duplicate fingerprint: {name}")
    write(core, text)
    names = set(build_release.PACKAGE_FILES) - {"trusted.py", "TRUSTED.json", "CAMPAIGN.md", "SAVE.md"}
    manifest = {name: digest((ROOT / name).read_bytes()) for name in names}
    content = json.dumps(manifest, sort_keys=True, indent=2) + "\n"
    write(ROOT / "TRUSTED.json", content)
    entry = ROOT / "trusted.py"
    text, count = re.subn(r'(?m)^PIN = "[^"]+"$', f'PIN = "{digest(content.encode())}"',
                          entry.read_text(encoding="utf-8"))
    if count != 1:
        raise ValueError("Unexpected launcher pin")
    write(entry, text)
    print("Launcher SHA-256:", digest(entry.read_bytes()))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--seal", action="store_true")
    action.add_argument("--test", action="store_true")
    args = parser.parse_args()
    hashes = {name: digest((ROOT / name).read_bytes()) for name in v4_core.REVIEWED_OPERATIONAL_SHA256}
    v4_core.REVIEWED_OPERATIONAL_SHA256.update(hashes)
    if args.test:
        tests = unittest.defaultTestLoader.discover(str(ROOT / "tools"))
        return int(not unittest.TextTestRunner(verbosity=2).run(tests).wasSuccessful())
    seal(hashes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

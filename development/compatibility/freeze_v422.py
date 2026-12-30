"""Produce a new reference set only from the verified V4.2.2 release. Never used in CI."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import zipfile

RELEASE_SHA256 = "148265a1bcd3c12b7f004aa410a4e1974498df2e9af490b853821dab499e0934"


def cli(root: Path, *args: str) -> dict:
    result = subprocess.run([sys.executable, "-I", "-B", "-S", "-X", "utf8", "trusted.py", *args],
                            cwd=root, encoding="utf-8", stdout=subprocess.PIPE, timeout=90, check=True)
    return json.loads(result.stdout)


def freeze(stable: Path, work: Path) -> dict:
    cli(stable, "verify")
    sys.path.insert(0, str(stable / "tools"))
    from build_release import PACKAGE_FILES
    from test_state_render import write_intent
    from test_validate_runtime import Fixture

    cases = {}

    def commit(root, number, **options):
        identifier = f"{number:08d}"
        write_intent(SimpleNamespace(root=root), identifier, **options)
        return cli(root, "state_commit", "commit-intent", identifier)

    def capture(root, name):
        def original():
            return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

        before = original()
        destination = work / name
        cli(root, "snapshot", "create", str(destination))
        if original() != before:
            raise AssertionError("Snapshot creation changed its V4.2.2 source")
        cases[name] = {p.relative_to(destination).as_posix(): p.read_bytes().decode("utf-8")
                       for p in destination.rglob("*") if p.is_file()}

    fixture = Fixture("playing", party=2, included=(1, 2))
    try:
        root = fixture.root
        for name in PACKAGE_FILES:
            target = root / name
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(stable / name, target)
        args = ["--actor", "pc-01", "--resolution", "r-1", "--expression", "1d20+2", "--dc", "14"]
        cli(root, "state_commit", "resolve-check", "00000001", "--roll-id", "roll-1", *args)
        commit(root, 1, mutations=[{"op": "world-consequence-add", "value": "Прозвенел колокол."}])
        cli(root, "state_commit", "resolve-check", "00000002", "--roll-id", "roll-2", *args,
            "--reroll-origin", "00000001", "--check-type", "paid-reroll")
        commit(root, 2, mechanic={"type": "paid-reroll", "actor": "pc-01", "resolution": "r-1",
                                  "origin_transaction": "00000001", "new_outcome_gp_effect": 0,
                                  "new_outcome_gp_reason": "Без дохода"})
        capture(root, "active")
        commit(root, 3, mutations=[{"op": "campaign-pause"}])
        capture(root, "paused")
        commit(root, 4, mutations=[{"op": "campaign-resume"}])
        for final in (False, True):
            branch = shutil.copytree(root, work / ("end" if final else "next"))
            commit(branch, 5, mechanic={"type": "adventure-close", "adventure_id": "0001", "result": "success"},
                   mutations=[{"op": "workflow-stage-set", "value": "complete"}] if final else [])
            capture(branch, "complete" if final else "between-adventures")
    finally:
        fixture.close()
    return cases


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    archive = args.archive.read_bytes()
    if hashlib.sha256(archive).hexdigest() != RELEASE_SHA256:
        raise SystemExit("Expected the frozen V4.2.2 release")
    with tempfile.TemporaryDirectory(prefix="dnd-freeze-") as temp:
        work = Path(temp)
        stable = work / "stable"
        with zipfile.ZipFile(io.BytesIO(archive)) as package:
            package.extractall(stable)
        raw = json.dumps(freeze(stable, work), ensure_ascii=False, sort_keys=True).encode("utf-8")
    data = gzip.compress(raw, mtime=0)
    with args.output.open("xb") as stream:
        stream.write(data)
    print(hashlib.sha256(data).hexdigest(), args.output.name)


if __name__ == "__main__":
    main()

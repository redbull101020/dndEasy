"""Check upgrades from four frozen V4.2.2 data snapshots on a clean candidate."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
REFERENCE = "a8611eafd259ad1967dcb7a628486f67cc87fd466af1c15f2e730d654eb8dca3"
CASES = {
    "active": ("playing", "active", 7),
    "paused": ("playing", "paused", 8),
    "between-adventures": ("between-adventures", "active", 10),
    "complete": ("complete", "ended", 10),
}


def cli(root: Path, *args: str, reject: bool = False) -> dict:
    result = subprocess.run([sys.executable, "-I", "-B", "-S", "-X", "utf8", "trusted.py", *args],
                            cwd=root, encoding="utf-8", capture_output=True, timeout=90)
    if reject:
        assert result.returncode == 1 and not result.stdout, (args, result)
        error = json.loads(result.stderr)
        assert error["status"] == "FAIL", error
        return error
    assert result.returncode == 0 and not result.stderr, (args, result)
    return json.loads(result.stdout)


def tree(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file() and ".git" not in p.parts}


def materialize(root: Path, files: dict[str, str]) -> None:
    root.mkdir()
    (root / "journal").mkdir()
    for name, content in files.items():
        assert re.fullmatch(r"(?:[a-z0-9-]+/)*(?:[a-zA-Z0-9_-]+\.(?:md|json)|status)", name), name
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(content.encode("utf-8"))


def replay(root: Path, files: dict[str, str], revision: int) -> None:
    args = ["--actor", "pc-01", "--resolution", "r-1", "--expression", "1d20+2", "--dc", "14"]
    for number in (1, 2):
        identifier = f"{number:08d}"
        if number == 2:
            args += ["--reroll-origin", "00000001", "--check-type", "paid-reroll"]
        result = cli(root, "state_commit", "roll", identifier, "--roll-id", f"roll-{number}", *args)
        assert result == json.loads(files[f"transactions/{identifier}/roll-01.json"])["event"]["roll"]
    for number in range(1, revision - 5 + 1):
        identifier = f"{number:08d}"
        original = json.loads(files[f"transactions/{identifier}/manifest.json"])["candidate"]
        receipt = cli(root, "state_commit", "commit-intent", identifier)
        assert receipt == {**original, "transaction": identifier, "replayed": True,
                           "current_save_revision": revision}, receipt


def exercise(template: Path, work: Path, name: str, files: dict[str, str]) -> None:
    source, restored = work / name, work / (name + "-restored")
    materialize(source, files)
    before = tree(source)
    stage, status, revision = CASES[name]
    result = cli(template, "snapshot", "restore", str(source), str(restored))
    assert result["status"] == "PASS" and result["save_revision"] == revision
    # Only launch software copied from the clean candidate, never from the input data.
    for path in ("trusted.py", "TRUSTED.json"):
        assert (restored / path).read_bytes() == (template / path).read_bytes()
    original = tree(restored)
    assert all(original.get(key) == digest for key, digest in before.items() if key != "SNAPSHOT.json")
    for check in (cli(restored, "validate_runtime"), cli(restored, "turn_context", "bootstrap")):
        assert (check["workflow_stage"], check["campaign_status"], check["save_revision"],
                check["configuration_revision"]) == (stage, status, revision, 2)
    replay(restored, files, revision)
    closed = stage in {"between-adventures", "complete"}
    for hero, initial in (("pc-01", 10), ("pc-02", 20)):
        sheet = (restored / "characters" / f"{hero}.md").read_text(encoding="utf-8")
        assert f"- GP: {initial + 10 * closed}" in sheet.splitlines()
        assert sheet.count("kind=reroll-fee; gp=-10") == int(hero == "pc-01")
        assert sheet.count("kind=adventure-reward; gp=+10") == sheet.count("- Award: ") == int(closed)
    assert tree(restored) == original and tree(source) == before, name
    print(f"PASS V4.2.2 {name}, revision {revision}, {revision - 5} receipts and both rolls replayed,"
          " unchanged data", flush=True)


def reject_damage(template: Path, work: Path, files: dict[str, str]) -> None:
    for case in ("sheet", "receipt"):
        broken = dict(files)
        if case == "sheet":
            broken["characters/pc-02.md"] += "\n"
        else:
            # Even a correctly re-indexed old archive cannot contradict its own SAVE.
            path = "transactions/00000002/manifest.json"
            receipt = json.loads(broken[path])
            receipt["candidate"]["campaign_status"] = "paused"
            broken[path] = json.dumps(receipt)
            index = json.loads(broken["SNAPSHOT.json"])
            index["sha256"][path] = hashlib.sha256(broken[path].encode()).hexdigest()
            broken["SNAPSHOT.json"] = json.dumps(index)
        source, output = work / ("broken-" + case), work / ("rejected-" + case)
        materialize(source, broken)
        before = tree(source)
        cli(template, "snapshot", "restore", str(source), str(output), reject=True)
        assert not output.exists() and tree(source) == before
        print(f"PASS V4.2.2 damaged {case} rejected, source unchanged and destination absent", flush=True)


def main() -> None:
    if not __debug__:
        raise SystemExit("Assertions must be enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, required=True)
    template = parser.parse_args().template.resolve(strict=True)
    assert (template / "trusted.py").read_bytes() == (HERE.parents[1] / "trusted.py").read_bytes()
    before = tree(template)
    assert cli(template, "verify")["status"] == "PASS"
    data = (HERE / "v4.2.2.json.gz").read_bytes()
    assert hashlib.sha256(data).hexdigest() == REFERENCE, "Unexpected compatibility fixture"
    cases = json.loads(gzip.decompress(data))
    assert cases.keys() == CASES.keys()
    with tempfile.TemporaryDirectory(prefix="dnd-upgrade-") as temp:
        work = Path(temp)
        for name in CASES:
            exercise(template, work, name, cases[name])
        reject_damage(template, work, cases["active"])
    assert tree(template) == before, "Candidate template changed"
    print("PASS 4 upgrades and 2 damage checks, candidate template unchanged", flush=True)


if __name__ == "__main__":
    main()

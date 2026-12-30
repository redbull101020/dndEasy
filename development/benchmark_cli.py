"""Compare isolated CLI turns across 0, 100 and 1,000 full synthetic transactions."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from hashlib import sha256
import json
import math
from pathlib import Path
import platform
import shutil
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns


PARTIES = (1, 3, 12)
HISTORY = (0, 100, 1000)
REPEATS = 30
STEPS = ("total", "context", "roll", "intent_commit")


def digest(raw):
    return sha256(raw).hexdigest()


def encode(data, *, pretty=False):
    return (json.dumps(data, ensure_ascii=False, sort_keys=True,
                       separators=None if pretty else (",", ":"), indent=2 if pretty else None)
            + "\n").encode("utf-8")


def cli(root, *args):
    process = subprocess.run([sys.executable, "-I", "-B", "-S", "-X", "utf8", "trusted.py", *args],
                             cwd=root, capture_output=True, encoding="utf-8", timeout=600)
    if process.returncode or process.stderr:
        raise RuntimeError((args, process.returncode, process.stderr))
    return json.loads(process.stdout)


def history(root, count):
    """Clone a real scene commit, regenerating all links, metadata and receipts."""
    from test_validate_runtime import NOW, line
    if not count:
        return
    directory = root / "transactions"
    base = directory / "00000001"
    if not base.exists():
        base.mkdir()
        request = {
            "schema_version": 1, "expected_save_revision": 5, "expected_configuration_revision": 2,
            "reason": "Переход сцены", "transition": {"kind": "ordinary"},
            "mutations": [{"op": "scene-set", "scene": "start", "field": "Location", "value": "Зал 1"}],
        }
        (base / "intent.json").write_bytes(encode(request))
        assert cli(root, "state_commit", "commit-intent", base.name)["save_revision"] == 6
        first = 1
        previous = (base / "old/SAVE.md").read_bytes()
    else:
        first = 1 + sum(p.is_dir() for p in directory.iterdir())
        previous = (root / "SAVE.md").read_bytes()
    request = json.loads((base / "intent.json").read_bytes())
    manifest = json.loads((base / "manifest.json").read_bytes())
    render = json.loads((base / "render.json").read_bytes())
    text = (base / "new/SAVE.md").read_text(encoding="utf-8")
    assert text.count("Зал 1") == 1
    for index in range(first, count + 1):
        target = directory / f"{index:08d}"
        if index != 1:
            target.mkdir()
            (target / "old").mkdir()
            (target / "new").mkdir()
        when = (datetime.fromisoformat(NOW) + timedelta(seconds=index)).isoformat()
        updated = line(line(text, "Save revision", str(5 + index)), "Updated at", when)
        updated = updated.replace("Зал 1", f"Зал {index}").encode("utf-8")
        request["expected_save_revision"] = 4 + index
        request["mutations"][0]["value"] = f"Зал {index}"
        intent = encode(request)
        manifest["proposal"]["expected_save_revision"] = 4 + index
        proposal = encode(manifest["proposal"])
        manifest["candidate"]["save_revision"] = 5 + index
        manifest["baseline"]["SAVE.md"] = digest(previous)
        manifest["files"]["SAVE.md"] = {"old": digest(previous), "new": digest(updated)}
        render["intent_sha256"] = manifest["intent_sha256"] = digest(intent)
        render.update(transaction=target.name, rendered_at=when,
                      files={"new/SAVE.md": digest(updated), "proposal.json": digest(proposal)})
        for name, raw in (("old/SAVE.md", previous), ("new/SAVE.md", updated),
                          ("intent.json", intent), ("proposal.json", proposal),
                          ("render.json", encode(render)), ("manifest.json", encode(manifest, pretty=True)),
                          ("status", b"committed\n")):
            (target / name).write_bytes(raw)
        previous = updated
    (root / "SAVE.md").write_bytes(previous)


def measure(root, count):
    directory = root / "transactions" / f"{count + 1:08d}"
    save = root / "SAVE.md"
    sheet = root / "characters/pc-01.md"
    before = save.read_bytes(), sheet.read_bytes()
    assert not directory.exists()
    start = perf_counter_ns()
    context = cli(root, "turn_context", "turn", "--actor", "pc-01", "--known-configuration-revision", "2")
    read = perf_counter_ns()
    roll = cli(root, "state_commit", "resolve-check", directory.name, "--roll-id", "roll-1",
               "--expression", "1d20+2", "--dc", "12", "--actor", "pc-01", "--resolution", "r-1")
    rolled = perf_counter_ns()
    intent = {"schema_version": 1, "reason": "Проверка длительности хода",
              "expected_configuration_revision": context["configuration_revision"],
              "expected_save_revision": context["save_revision"],
              "transition": {"kind": "damage", "actor": "pc-01"},
              "mutations": [{"op": "hp-delta", "actor": "pc-01", "value": -1}]}
    with (directory / "intent.json").open("xb") as stream:
        stream.write(encode(intent))
    result = cli(root, "state_commit", "commit-intent", directory.name)
    end = perf_counter_ns()
    assert result["status"] == "PASS" and result["save_revision"] == 6 + count and not result["replayed"]
    assert json.loads((directory / "rolls.json").read_bytes())["rolls"] == [roll]
    assert b"- HP (current / max): 11 / 12" in sheet.read_bytes()
    # Only the measured transaction and its two documents are reset, outside the timer.
    if directory.resolve(strict=True) != root.resolve(strict=True) / "transactions" / f"{count + 1:08d}":
        raise RuntimeError("Unexpected temporary transaction location")
    shutil.rmtree(directory)
    save.write_bytes(before[0])
    sheet.write_bytes(before[1])
    return {key: duration / 1e6 for key, duration in zip(
        STEPS, (end - start, read - start, rolled - read, end - rolled))}


def make_game(template, party):
    from build_release import PACKAGE_FILES
    from test_validate_runtime import Fixture
    game = Fixture("playing", party=party, included=tuple(range(1, party + 1)))
    for name in PACKAGE_FILES:
        path = game.root / name
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(template / name, path)
    return game


def prepare(root, count):
    history(root, count)
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory) / "data"
        result = cli(root, "snapshot", "create", str(snapshot))
        assert result["status"] == "PASS" and result["save_revision"] == count + 5
        index = json.loads((snapshot / "SNAPSHOT.json").read_bytes())
        assert sum(p.startswith("transactions/") for p in index["sha256"]) == count * 7
        return digest(encode(index))


def summary(samples):
    result = {}
    for step in STEPS:
        durations = sorted(row[step] for row in samples)
        result[step] = {"median": median(durations), "p95": durations[math.ceil(0.95 * len(samples)) - 1]}
    return result


def main():
    if not __debug__:
        raise SystemExit("Assertions must be enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, required=True, help="Verified pristine development copy")
    parser.add_argument("--output", type=Path, required=True, help="New file outside the template")
    parser.add_argument("--baseline", type=Path, help="Compare all groups with this prior run")
    parser.add_argument("--focus", action="store_true", help="One PC in isolation at 0 and 1,000 previous turns")
    args = parser.parse_args()
    source = args.template.resolve(strict=True)
    output = args.output.resolve()
    if source in output.parents or output.exists():
        raise SystemExit("Choose a new output file outside the template")
    parties, histories = ((1,), (0, 1000)) if args.focus else (PARTIES, HISTORY)
    baseline = json.loads(args.baseline.read_bytes()) if args.baseline else None
    check = cli(source, "verify")
    assert check["status"] == "PASS" and cli(source, "turn_context", "bootstrap")["workflow_stage"] == "new"
    sys.path.insert(0, str(source / "tools"))
    report = {"platform": platform.platform(), "python": platform.python_version(), "manifest": check["manifest"],
              "repeats": REPEATS, "workers": len(parties), "units": "ms", "rows": []}
    if baseline:
        for key in ("platform", "python", "workers", "repeats", "units"):
            assert report[key] == baseline[key], key
        assert [(r["party"], r["history"]) for r in baseline["rows"]] == [
            (party, length) for length in histories for party in parties], "Incomplete or mismatched baseline"
        assert all(len(r["samples"]) == REPEATS for r in baseline["rows"]), "Incomplete baseline samples"
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp, ThreadPoolExecutor(len(parties)) as pool:
        tempfile.tempdir = tmp
        games = [make_game(source, n) for n in parties]
        try:
            for length in histories:
                print("Preparing complete history", length, flush=True)
                stamps = list(pool.map(lambda game: prepare(game.root, length), games))
                if baseline:
                    for n, stamp in zip(parties, stamps):
                        assert any(r["party"] == n and r["history"] == length and r["data_sha256"] == stamp
                                   for r in baseline["rows"]), "Different input history"
                print("Validated via snapshot", length, flush=True)
                data = [[] for _ in games]
                for attempt in range(REPEATS + 1):
                    # Only start the next round once all campaigns have finished.
                    samples = pool.map(lambda game: measure(game.root, length), games)
                    for group, sample in zip(data, samples):
                        if attempt:
                            group.append(sample)
                    if attempt % 5 == 0:
                        print(length, "completed", attempt, flush=True)
                for n, stamp, group in zip(parties, stamps, data):
                    row = {"party": n, "history": length, "data_sha256": stamp,
                           "summary": summary(group), "samples": group}
                    if baseline:
                        previous = next(r for r in baseline["rows"] if r["data_sha256"] == stamp)
                        row["median_change_pct"] = 100 * (
                            row["summary"]["total"]["median"] / previous["summary"]["total"]["median"] - 1)
                    report["rows"].append(row)
                    print(n, length, row["summary"], row.get("median_change_pct", ""), flush=True)
                output.write_bytes(encode(report, pretty=True))
        finally:
            for game in games:
                game.close()


if __name__ == "__main__":
    main()

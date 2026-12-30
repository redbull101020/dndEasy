"""Black-box acceptance of two adventures in a disposable synthetic campaign."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path


DIST = Path(__file__).resolve().parent / "runtime"
sys.path.insert(0, str(DIST / "tools"))

from build_release import PACKAGE_FILES
from test_v41_mechanics import MechanicsTests
from test_validate_runtime import Fixture, change_character_and_save, line, sha, transaction
from test_state_render import write_intent


def exercise(f: Fixture, finish: bool) -> None:
    root = f.root
    for name in PACKAGE_FILES:
        target = root / name
        if not target.exists():
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(DIST / name, target)

    calls = 0

    def cli(*args, reject=None):
        nonlocal calls
        calls += 1
        result = subprocess.run([sys.executable, "-I", "-B", "-S", "-X", "utf8", "trusted.py", *args],
                                cwd=root, capture_output=True, encoding="utf-8", timeout=60)
        if reject is not None:
            assert result.returncode == 1 and not result.stdout, (args, result)
            error = json.loads(result.stderr)
            assert error["status"] == "FAIL" and reject in error["message"], (args, error)
            print("EXPECTED FAIL", args[:3], error["message"], flush=True)
            return error
        assert result.returncode == 0 and not result.stderr, (args, result)
        return json.loads(result.stdout)

    def text(name="SAVE.md"):
        return MechanicsTests.text(f, name)

    def check(revision, stage, active, completed, candidate="none"):
        report = cli("validate_runtime")
        boot = cli("turn_context", "bootstrap")
        assert report["status"] == "PASS" and report["scope"] == "full", report
        assert report["save_revision"] == boot["save_revision"] == revision, report
        assert report["workflow_stage"] == boot["workflow_stage"] == stage, report
        assert report["active_adventure"] == active and report["adventure_candidate"] == candidate, report
        assert report["completed_adventures"] == completed, report
        assert report["campaign_status"] == boot["campaign_status"] == ("ended" if stage == "complete" else "active")
        print("PASS", revision, stage, active, candidate, completed, flush=True)

    def intent(index, **data):
        tx = f"{index:08d}"
        write_intent(f, tx, **data)
        output = cli("state_commit", "commit-intent", tx)
        assert output["status"] == "PASS" and output["save_revision"] == index + 5, output
        assert not output["replayed"] and output["transaction"] == tx, output

    def structural(index, changes, reason):
        tx = f"{index:08d}"
        transaction(f, tx, changes, reason)
        for op in ("prepare", "apply"):
            output = cli("state_commit", op, tx)
            assert output["status"] == "PASS" and output["save_revision"] == index + 5, output

    def award(sheet, number, tx):
        assert sheet.count("- Award: ") == sheet.count("kind=adventure-reward") == 1
        assert f"- Award: adventure={number}; result=success; gp=10; xp=0; items=none; markers=none" in sheet
        assert f"- Event: tx={tx}; kind=adventure-reward; gp=+10" in sheet
        assert "- GP: 30" in sheet.splitlines()

    first, second = "characters/pc-01.md", "characters/pc-02.md"
    assert cli("verify")["status"] == "PASS"
    check(5, "playing", "0001", 0)
    intent(1, mutations=[{"op": "hp-delta", "actor": "pc-01", "value": -12}])
    check(6, "playing", "0001", 0)
    assert "- HP (current / max): 0 / 12" in text(first) and "- Character status: ready" in text(first)
    intent(2, mutations=[{"op": "character-death", "actor": "pc-01"}])
    check(7, "playing", "0001", 0)
    assert "- Character status: dead" in text(first)
    cli("state_commit", "resolve-check", "00000090", "--actor", "pc-01", "--roll-id", "roll-1",
        "--resolution", "r-1", "--expression", "1d20", "--dc", "10", reject="ready character")
    assert not (root / "transactions/00000090").exists()
    close = {"type": "adventure-close", "adventure_id": "0001", "result": "success"}
    intent(3, mechanic=close)
    check(8, "between-adventures", "none", 1)
    dead = text(first)
    assert "- Character status: dead" in dead
    award(dead, "0001", "00000003")

    retired = line(line(dead, "Character status", "retired"), "Character revision", "5")
    replacement = f.character(2)
    changes = change_character_and_save(f, "pc-01", retired, transition="kind=party-replacement")
    save = line(changes["SAVE.md"], "Player characters", "pc-02")
    changes["SAVE.md"] = save.replace(sha(retired), sha(retired) +
                                      f"\n- Character: pc-02 | revision: 1 | sha256: {sha(replacement)}")
    changes[second] = replacement
    structural(4, changes, "replace fallen character")
    check(9, "between-adventures", "none", 1)
    assert text(first) == retired and text(second) == replacement
    assert "- Player characters: pc-02" in text().splitlines()

    adventure = f.adventure(2, (2,), 9)
    save = line(line(text(), "Save revision", "10"), "Last transition", "kind=approve-adventure")
    save = line(line(save, "Adventure candidate", "0002"), "Adventure candidate sha256", sha(adventure))
    structural(5, {"adventures/0002.md": adventure, "SAVE.md": save}, "approve adventure 0002")
    check(10, "between-adventures", "none", 1, "0002")
    save = line(line(save, "Adventure candidate", "none"), "Adventure candidate sha256", "none")
    save = line(line(save, "Active adventure", "0002"), "Active adventure sha256", sha(adventure))
    save = line(line(save, "Workflow stage", "playable"), "Save revision", "11")
    structural(6, {"SAVE.md": line(save, "Last transition", "kind=activate-adventure")}, "activate 0002")
    check(11, "playable", "0002", 1)
    assert "- Participants: pc-02" in text("adventures/0002.md").splitlines()
    intent(7, mutations=[{"op": "hp-delta", "actor": "pc-02", "value": -1}])
    check(12, "playing", "0002", 1)
    intent(8, mechanic={**close, "adventure_id": "0002"},
           mutations=[{"op": "workflow-stage-set", "value": "complete"}] if finish else [])
    final = "complete" if finish else "between-adventures"
    check(13, final, "none", 2)
    assert text(first) == retired
    award(text(first), "0001", "00000003")
    award(text(second), "0002", "00000008")
    for number, revision in (("0001", 8), ("0002", 13)):
        assert text().count(f"- Adventure: {number} | result: success | reward: granted | save-revision: {revision} |") == 1
    saved = {file: (root / file).read_bytes() for file in ("SAVE.md", first, second)}
    for tx, rev in (("00000003", 8), ("00000008", 13)):
        output = cli("state_commit", "commit-intent", tx)
        assert output["replayed"] and output["save_revision"] == rev and output["current_save_revision"] == 13
    if finish:
        cli("state_commit", "resolve-check", "00000009", "--actor", "pc-02", "--roll-id", "roll-2",
            "--resolution", "r-2", "--expression", "1d20", "--dc", "10", reject="ended")
        assert not (root / "transactions/00000009").exists()
    else:
        # write_intent assumes active play, so use the already approved request
        # with a fresh ID and the current revision to test duplicate closure.
        request = json.loads((root / "transactions/00000008/intent.json").read_bytes())
        request["expected_save_revision"] = 13
        retry = root / "transactions/00000009"
        retry.mkdir()
        (retry / "intent.json").write_text(json.dumps(request), encoding="utf-8")
        cli("state_commit", "commit-intent", "00000009", reject="active adventure")
        assert cli("state_commit", "abort", "00000009", "--reason", "duplicate closure")["status"] == "aborted"
    assert saved == {file: (root / file).read_bytes() for file in saved}
    assert not list(root.rglob("*.tmp-v4"))
    check(13, final, "none", 2)
    print("PASS", final, calls, "CLI calls, rewards once, 30 GP each, replay 8/13, current 13", flush=True)


if __name__ == "__main__":
    for complete in (False, True):
        fixture = Fixture("playing")
        try:
            exercise(fixture, complete)
        finally:
            fixture.close()

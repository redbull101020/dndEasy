"""CLI recovery advice and one approved level after a real reward, in a disposable campaign."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

RUNTIME = Path(__file__).resolve().parent / "runtime"
sys.path.insert(0, str(RUNTIME / "tools"))
from test_state_render import item_from_card
from test_validate_runtime import item_card
from test_v432_workshops import adventure, hero, initial, intent, lore, settings, story


def exercise(root: Path) -> None:
    calls = 0

    def cli(*args, payload=None, reject=False):
        nonlocal calls
        calls += 1
        raw = json.dumps(payload, ensure_ascii=False).encode() if payload else None
        result = subprocess.run([sys.executable, "-I", "-B", "-S", "-X", "utf8", "trusted.py", *args],
                                input=raw, cwd=root, capture_output=True, timeout=60)
        assert result.returncode == int(reject), (args[:3], result.returncode, result.stderr[:400])
        if reject:
            assert not result.stdout and json.loads(result.stderr)["status"] == "FAIL"
            return json.loads(result.stderr)
        assert not result.stderr
        return json.loads(result.stdout)

    def tree():
        return {p.relative_to(root): sha256(p.read_bytes()).digest() if p.is_file() else None
                for p in root.rglob("*")}

    def diagnose(tx, action, stage, revision, code=None, *, explicit=False):
        before = tree()
        report = cli("state_commit", "diagnose", *([tx] if explicit else []))
        assert tree() == before, "Diagnostics changed the campaign"
        assert report["status"] == "PASS" and report["action"] == action and report["code"] == code
        assert report["transaction"] == tx and report["can_continue"] is (tx is None)
        assert report["workflow_stage"] == stage and report["save_revision"] == revision
        assert report["configuration_revision"] == 2
        rendered = json.dumps(report, ensure_ascii=False)
        for secret in ("ТайнаТумана", "СкрытаяПричина", "1d20+7", "r-9802", "pc-01", '"rolls"', '"total"', '"dc"'):
            assert secret not in rendered, "Private detail in diagnostics"
        print("PASS read-only", action, stage, revision, flush=True)

    assert cli("verify")["status"] == "PASS"
    state = cli("turn_context", "bootstrap")
    pc = hero("pc-01", "Астра")
    pc["sections"] = {
        "Inventory": item_card("ring", stackable=False, equippable=True, slot="ring",
                               category="accessory", modifiers="max-hp=+4"),
        "Equipment": "- Equipped: ring | slot: ring",
    }
    quest = adventure("pc-01")
    arrows = item_from_card(item_card("arrow", 1))
    del arrows["quantity"]
    quest["reward_items"] = [arrows]
    quest["participants"][0]["success"].update(description="Золото, опыт и стрелы", xp=300,
                                              items={"arrow": 3}, markers=["harbor"])
    for number, (op, body) in enumerate([
        ("campaign-initialize", initial(1)), ("lore-approve", lore()), ("characters-approve", {"heroes": [pc]}),
        ("story-approve", story()), ("adventure-approve", quest), ("settings-finalize", settings()),
    ], 1):
        state = cli("state_commit", "submit-workshop", f"{number:08d}", payload=intent(state, op, body))
        assert state["status"] == "PASS" and state["save_revision"] == number

    # Recreate a process interruption after receipt sync but before publication.
    roll_tx = "00000007"
    args = (roll_tx, "--actor", "pc-01", "--roll-id", "roll-1", "--resolution", "r-9802",
            "--expression", "1d20+7", "--dc", "14", "--visibility", "dm")
    original_roll = cli("state_commit", "resolve-check", *args)
    folder = root / "transactions" / roll_tx
    pending = folder / "roll-01.json.tmp-v4"
    (folder / "roll-01.json").rename(pending)
    (folder / "rolls.json").unlink()
    (folder / "status").unlink()
    diagnose(roll_tx, "recover-roll", "playable", 6)
    valid = pending.read_bytes()
    pending.write_bytes(valid[:12])
    diagnose(roll_tx, "inspect-receipt", "playable", 6, "RECOVERY_BLOCKED", explicit=True)
    pending.write_bytes(valid)
    assert cli("state_commit", "recover", roll_tx)["status"] == "rolled"
    assert cli("state_commit", "roll", *args) == original_roll

    cancel = ("state_commit", "abort", roll_tx, "--reason", "СкрытаяПричина")
    assert cli(*cancel)["status"] == "aborted"
    (folder / "status").rename(folder / "status.tmp-v4")
    (folder / "status").write_bytes(b"rolled\n")
    diagnose(roll_tx, "retry-abort", "playable", 6)
    assert cli(*cancel)["status"] == "aborted"
    assert (folder / "roll-01.json").read_bytes() == valid

    def draft(tx, mutations, **extra):
        assert cli("state_commit", "begin", tx)["status"] == "open"
        body = {"schema_version": 1, "reason": "Испытание", "transition": {"kind": "ordinary"},
                "expected_configuration_revision": 2, "expected_save_revision": state["save_revision"],
                "mutations": mutations, **extra}
        with (root / "transactions" / tx / "intent.json").open("xb") as stream:
            stream.write(json.dumps(body, ensure_ascii=False).encode())

    draft("00000008", [{"op": "hp-delta", "actor": "pc-01", "value": -5}])
    assert cli("state_render", "00000008")["status"] == "rendered"
    assert cli("state_commit", "prepare", "00000008")["status"] == "PASS"
    diagnose("00000008", "recover", "playable", 6)
    state = cli("state_commit", "recover", "00000008")
    assert state["save_revision"] == 7
    draft("00000009", [], mechanic={"type": "adventure-close", "adventure_id": "0001", "result": "success"})
    state = cli("state_commit", "commit-intent", "00000009")
    diagnose(None, "bootstrap", "between-adventures", 8)

    sheet = root / "characters/pc-01.md"
    rewarded = sheet.read_text(encoding="utf-8")
    assert "- GP: 30\n" in rewarded and "- XP: 300\n" in rewarded and "- Quantity: 3\n" in rewarded
    assert rewarded.count("- Reward marker ID: harbor") == rewarded.count("- Award: adventure=0001") == 1
    request = intent(state, "character-level-up", {"actor": "pc-01", "target_level": 2, "rules_max_hp": 16}, False)
    submit = ("state_commit", "submit-workshop", "00000010")
    before = tree()
    preview = cli("state_render", "--preview", payload=request)
    assert preview["preview"] and preview["save_revision"] == 9
    keys = ("level", "rules_max_hp", "player_hp_bonus", "base_max_hp", "current_hp", "max_hp", "missing_hp",
            "character_revision")
    assert tuple(preview["level_up"]["before"][k] for k in keys) == (1, 10, 2, 12, 11, 16, 5, 3)
    assert tuple(preview["level_up"]["after"][k] for k in keys) == (2, 16, 4, 20, 19, 24, 5, 4)
    cli(*submit, payload=request, reject=True)
    request["mutations"][0]["approved"] = True
    stale = {**request, "expected_save_revision": 7}
    assert cli(*submit, payload=stale, reject=True)["code"] == "STALE_REVISION"
    assert tree() == before
    state = cli(*submit, payload=request)
    assert state["save_revision"] == 9 and not state["replayed"] and state["workflow_stage"] == "between-adventures"
    leveled = sheet.read_text(encoding="utf-8")
    assert "- HP (current / max): 19 / 24\n" in leveled and "- Class and level: Воин 2\n" in leveled
    assert "- Character revision: 4\n" in leveled and "- Player character HP bonus: 4\n" in leveled
    # All subsequent blocks include inventory, currency, events, awards and markers.
    assert rewarded.split("## Equipment\n", 1)[1] == leveled.split("## Equipment\n", 1)[1]
    assert "- XP: 300\n" in leveled

    second = intent(state, "adventure-approve", adventure("pc-01"))
    assert cli("state_commit", "submit-workshop", "00000011", payload=second)["adventure_candidate"] == "0002"
    assert b"- Participant levels at draft: pc-01=2\n" in (root / "adventures/0002.md").read_bytes()
    before = tree()
    for result, revision in ((cli(*submit, payload=request), 9), (cli("state_commit", "commit-intent", "00000009"), 8)):
        assert result["replayed"] and result["save_revision"] == revision and result["current_save_revision"] == 10
    assert cli("turn_context", "bootstrap")["save_revision"] == 10
    assert tree() == before
    print("PASS", calls, "CLI calls, level 1->2, HP 11/16->19/24, one award, replay after approval 0002", flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="dnd-alpha3-") as work:
        exercise(shutil.copytree(RUNTIME, Path(work) / "campaign"))

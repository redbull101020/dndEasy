"""From an empty ZIP to adventure 0002, using only the public workshop commands."""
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
from test_v432_workshops import adventure, hero, initial, intent, lore, settings, story
from test_validate_runtime import item_card


def exercise(root: Path) -> None:
    calls = rejected = 0

    def cli(*args, payload=None, reject=False):
        nonlocal calls, rejected
        calls += 1
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        result = subprocess.run([sys.executable, "-I", "-B", "-S", "-X", "utf8", "trusted.py", *args],
                                input=data, cwd=root, capture_output=True, timeout=60)
        assert result.returncode == int(reject), (args, result.returncode, result.stderr[:500])
        if reject:
            rejected += 1
            assert not result.stdout
            error = json.loads(result.stderr)
            assert error["status"] == "FAIL", error
            return error
        assert not result.stderr, result.stderr
        return json.loads(result.stdout)

    def tree():
        return {p.relative_to(root): sha256(p.read_bytes()).hexdigest() if p.is_file() else None
                for p in root.rglob("*")}

    def bootstrap(revision, stage):
        state = cli("turn_context", "bootstrap")
        public = state["data"]["player_visible"]
        assert state["save_revision"] == revision and state["workflow_stage"] == stage, state.keys()
        assert state["configuration_revision"] == (0 if not revision else 1 if revision < 6 else 2)
        assert "ТайнаТумана" not in json.dumps(public, ensure_ascii=False), revision
        print("PASS bootstrap", revision, stage, flush=True)
        return state

    assert cli("verify")["status"] == "PASS"
    context = bootstrap(0, "new")

    def request(kind, mutations, **extra):
        return {"schema_version": 1, "reason": "Проверка перехода кампании",
                "expected_save_revision": context["save_revision"],
                "expected_configuration_revision": context["configuration_revision"],
                "transition": {"kind": kind}, "mutations": mutations, **extra}

    def workshop(op, fields, stage):
        nonlocal context
        revision = context["save_revision"] + 1
        tx = f"{revision:08d}"
        draft = request(op, [{"op": op, "approved": False, **fields}])
        before = tree()
        preview = cli("state_render", "--preview", payload=draft)
        assert preview["status"] == "PASS" and preview["preview"] is True
        assert preview["workflow_stage"] == stage and preview["save_revision"] == revision
        if revision == 1:
            cli("state_commit", "submit-workshop", tx, payload=draft, reject=True)
        draft["mutations"][0]["approved"] = True
        if op == "adventure-activate":
            stale = {**draft, "expected_save_revision": revision - 2}
            conflict = cli("state_commit", "submit-workshop", tx, payload=stale, reject=True)
            assert conflict["code"] == "STALE_REVISION", conflict
        assert tree() == before, "A preview or rejection touched the campaign"
        result = cli("state_commit", "submit-workshop", tx, payload=draft)
        assert result["status"] == "PASS" and not result["replayed"] and result["scope"] == "full"
        assert result["save_revision"] == revision and result["workflow_stage"] == stage
        context = bootstrap(revision, stage)
        return draft

    def move(mutations, stage, **extra):
        nonlocal context
        revision = context["save_revision"] + 1
        tx = f"{revision:08d}"
        if revision != 7:  # resolve-check has already opened the first gameplay package
            assert cli("state_commit", "begin", tx)["status"] == "open"
        with (root / "transactions" / tx / "intent.json").open("xb") as output:
            output.write(json.dumps(request("ordinary", mutations, **extra), ensure_ascii=False).encode())
        result = cli("state_commit", "commit-intent", tx)
        assert result["status"] == "PASS" and not result["replayed"] and result["save_revision"] == revision
        context = bootstrap(revision, stage)

    # Reproduce mistakes seen in Desktop dialogue rehearsals before approving anything.
    start = initial()
    start["fields"]["Ability score method"] = "4d6 drop lowest"
    before = tree()
    draft = intent(context, "campaign-initialize", start, approved=False)
    error = cli("state_render", "--preview", payload=draft, reject=True)
    assert "roll authority" in error["message"]
    start["fields"]["Roll authority"] = "Ведущий"
    start["fields"]["Baseline reference access"] = "degraded"
    draft = intent(context, "campaign-initialize", start, approved=False)
    error = cli("state_render", "--preview", payload=draft, reject=True)
    assert "model-knowledge-only (degraded)" in error["message"] and tree() == before
    start["fields"]["Baseline reference access"] = "model-knowledge-only (degraded)"
    setup = workshop("campaign-initialize", start, "await-lore")
    workshop("lore-approve", lore(), "await-characters")
    imported = hero("pc-02", "Борис")
    imported["fields"]["Imported HP (current / max)"] = "7 / 12"
    imported["sections"] = {
        "Inventory": item_card("ring", stackable=False, equippable=True, slot="ring",
                               category="accessory", modifiers="max-hp=+4"),
        "Equipment": "- Equipped: ring | slot: ring",
    }
    workshop("characters-approve", {"heroes": [hero("pc-01", "Астра"), imported]}, "await-story")
    assert [p["hp"] for p in context["data"]["player_visible"]["party"]] == ["12 / 12", "11 / 16"]
    workshop("story-approve", story(), "await-story")
    assert context["data"]["player_visible"]["next_action"] == "adventure-workshop"
    workshop("adventure-approve", adventure("pc-01", "pc-02"), "await-final-settings")
    assert context["data"]["dm_private"]["adventure_candidate"] == "0001"
    final = settings()
    del final["fields"]["Roll authority"]
    before = tree()
    draft = intent(context, "settings-finalize", final, approved=False)
    assert cli("state_render", "--preview", payload=draft)["workflow_stage"] == "playable"
    cli("state_commit", "submit-workshop", "00000006", payload=draft, reject=True)
    assert tree() == before and bootstrap(5, "await-final-settings") == context
    final["fields"]["Control mode"] = "Каждый управляет своим героем"
    workshop("settings-finalize", final, "playable")
    policy = context["data"]["player_visible"]["campaign"]
    assert "Roll authority: Ведущий" in policy["roll_policy"]
    assert "Control mode: Каждый управляет своим героем" in policy["party_setup"]
    before = tree()
    source = ("turn_context", "source", "--source", "character", "--actor", "pc-02",
              "--expected-save-revision", "6", "--section")
    error = cli(*source, "currency", reject=True)
    assert '--section "Currency"' in error["message"] and "GP:" not in error["message"]
    currency = cli(*source, "Currency")["data"]
    assert not currency["player_visible"] and "- GP: 20" in currency["dm_private"]["content"]
    assert tree() == before
    print("PASS 4d6 authority, reference and section hints, HP 7/12 -> 11/16, revised control mode", flush=True)
    first = root / "adventures/0001.md"
    original = first.read_bytes()
    assert context["data"]["player_visible"]["adventure"]["participants"] == ["pc-01", "pc-02"]
    assert any("ТайнаТумана" in (root / p).read_text(encoding="utf-8")
               for p in ("LORE.md", "CAMPAIGN_STORY.md", "adventures/0001.md"))
    args = ("00000007", "--actor", "pc-01", "--resolution", "r-1",
            "--roll-id", "roll-1", "--expression", "1d20+2", "--dc", "14")
    roll = cli("state_commit", "resolve-check", *args)
    move([{"op": "hp-delta", "actor": "pc-01", "value": -12}], "playing")
    move([{"op": "character-death", "actor": "pc-01"}], "playing")
    move([], "between-adventures", mechanic={"type": "adventure-close", "adventure_id": "0001", "result": "success"})
    replace = workshop("character-replace", {"retire": "pc-01", "hero": hero("pc-03", "Вера")}, "between-adventures")
    approve = workshop("adventure-approve", adventure("pc-02", "pc-03"), "between-adventures")
    assert context["data"]["dm_private"]["adventure_candidate"] == "0002"
    assert "adventure" not in context["data"]["player_visible"]
    second = (root / "adventures/0002.md").read_bytes()
    activate = workshop("adventure-activate", {"adventure_id": "0002"}, "playable")
    public = context["data"]["player_visible"]
    assert public["adventure"]["participants"] == ["pc-02", "pc-03"]
    assert [p["name"] for p in public["party"]] == ["Борис", "Вера"]
    assert [p["hp"] for p in public["party"]] == ["11 / 16", "12 / 12"]
    assert first.read_bytes() == original and (root / "adventures/0002.md").read_bytes() == second
    save = (root / "SAVE.md").read_text(encoding="utf-8")
    ledger = f"- Adventure: 0001 | result: success | reward: granted | save-revision: 9 | sha256: {sha256(original).hexdigest()}"
    assert save.count("- Adventure: ") == 1 and ledger in save.splitlines()
    assert f"- Active adventure sha256: {sha256(second).hexdigest()}" in save.splitlines()
    for actor, revision, status, rewards in (("pc-01", 5, "retired", 1), ("pc-02", 2, "ready", 1),
                                             ("pc-03", 1, "ready", 0)):
        sheet = (root / f"characters/{actor}.md").read_bytes()
        assert f"- Character: {actor} | revision: {revision} | sha256: {sha256(sheet).hexdigest()}" in save.splitlines()
        assert f"- Character status: {status}".encode() in sheet.splitlines()
        assert sheet.count(b"- Award: adventure=0001") == sheet.count(b"kind=adventure-reward; gp=+10") == rewards
        assert f"- GP: {20 + rewards * 10}".encode() in sheet.splitlines()
    before = tree()
    assert cli("state_commit", "roll", *args) == roll
    for revision, payload in ((1, setup), (9, None), (10, replace), (11, approve), (12, activate)):
        operation = "submit-workshop" if payload else "commit-intent"
        replay = cli("state_commit", operation, f"{revision:08d}", payload=payload)
        assert replay["replayed"] and replay["save_revision"] == revision and replay["current_save_revision"] == 12
    assert tree() == before and not list(root.rglob("*.tmp-v4"))
    print("PASS workshop journey", calls, "CLI calls,", rejected, "expected rejections", flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="dnd-workshops-") as work:
        exercise(shutil.copytree(RUNTIME, Path(work) / "campaign"))

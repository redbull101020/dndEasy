"""CLI-only item journey, using a disposable synthetic campaign."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

RUNTIME = Path(__file__).resolve().parent / "runtime"
sys.path.insert(0, str(RUNTIME / "tools"))
from build_release import PACKAGE_FILES
from test_state_render import item_from_card, truth_from_card
from test_validate_runtime import Fixture, item_card, item_truth_card, effect_definition

ACTOR, ITEM = "pc-01", "item-0001"
RULE = "Обряд очищения снимает проклятие."
OBJECT = "На столе лежит медное кольцо с царапиной."
RECENT = "Сумерки. " + "Вдалеке слышен гул воды. " * 140 + "Медное кольцо осталось у героя."


class Run:
    def __init__(self, root):
        self.root, self.calls, self.revision = root, 0, 5
        for relative in PACKAGE_FILES:
            path = root / relative
            if not path.exists():
                path.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(RUNTIME / relative, path)

    def cli(self, *args, reject=None):
        self.calls += 1
        result = subprocess.run([sys.executable, "-I", "-B", "-S", "-X", "utf8", "trusted.py", *args],
                                cwd=self.root, capture_output=True, encoding="utf-8", timeout=25)
        if reject:
            assert result.returncode == 1 and not result.stdout, (args, result)
            body = json.loads(result.stderr)
            assert body["status"] == "FAIL" and reject in body["message"], (args, body)
            print("Expected rejection:", body["message"], flush=True)
            return body
        assert result.returncode == 0 and not result.stderr, (args, result.stderr, result.stdout[:500])
        return json.loads(result.stdout)

    def ctx(self, profile="item", **options):
        flags = [] if profile == "bootstrap" else ["--actor", ACTOR]
        if profile == "item":
            flags.extend(["--item", ITEM])
        context = self.cli("turn_context", profile, *flags, **options)
        if options.get("reject"):
            return
        assert context["save_revision"] == self.revision and context["profile"] == profile
        assert context["workflow_stage"] == "playing" and context["configuration_revision"] == 2
        data = context["data"]
        return data["player_visible"], data["dm_private"]

    def commit(self, number, *, reject=None, **fields):
        tx = f"{number:08}"
        folder = self.root / "transactions" / tx
        folder.mkdir(exist_ok=True)
        request = {"schema_version": 1, "expected_configuration_revision": 2,
                   "expected_save_revision": self.revision, "reason": "Приёмка предметов",
                   "transition": {"kind": "ordinary"}, "mutations": [], **fields}
        with (folder / "intent.json").open("x", encoding="utf-8", newline="\n") as f:
            json.dump(request, f, ensure_ascii=False)
        result = self.cli("state_commit", "commit-intent", tx, reject=reject)
        if reject:
            assert result["transaction"] == tx
            cancelled = self.cli("state_commit", "abort", tx, "--reason", "Проверка запрета снятия")
            assert cancelled["status"] == "aborted"
            return
        self.revision += 1
        assert result["status"] == "PASS" and result["transaction"] == tx and result["replayed"] is False
        assert result["save_revision"] == self.revision, result
        print("Committed", tx, "revision", self.revision, flush=True)

    def roll(self, tx, kind, modifier, dc, *, resolution=None, hidden=False, origin=None):
        args = ["state_commit", "resolve-check", f"{tx:08}", "--roll-id", f"roll-{tx}",
                "--expression", f"1d20{modifier:+d}", "--dc", str(dc), "--mode", "normal",
                "--actor", ACTOR, "--resolution", f"r-{resolution or tx}", "--check-type", kind]
        if hidden:
            args.extend(["--visibility", "dm"])
        if origin:
            args.extend(["--reroll-origin", f"{origin:08}"])
        result = self.cli(*args)
        assert len(result["rolls"]) == 1 and 1 <= result["rolls"][0] <= 20
        assert result["total"] == result["rolls"][0] + modifier and result["dc"] == dc
        assert result.get("visibility", "public") == ("dm" if hidden else "public")
        assert self.cli(*args) == result
        return "success" if result["total"] >= dc else "failure"

    def check_hint(self, hint):
        for profile in ("item", "turn", "combat", "bootstrap"):
            public, private = self.ctx(profile)
            assert public["last_transition"] == hint, (profile, public["last_transition"])
            assert "item-effect=" in private["last_transition"]
            shown = json.dumps(public, ensure_ascii=False)
            forbidden = ["effect-01", "effect-02", "roll-4", "1d20+3", "Герой сопротивляется",
                         "На героя действует скрытое", "Эффект применяется точно", RULE,
                         "Кольцо дождя", "dc=", "modifier=", "raw=", "total=", "roll=",
                         '"dc":', '"modifier":', '"rolls":', '"binding": "equipped"']
            for token in forbidden:
                assert token not in shown, (profile, token)
        print("Verified hidden effect and hint across four projections", flush=True)


def op(action, delta=0):
    return {"op": action, "item": ITEM, "actor": ACTOR, "quantity_change": delta, "peer": None}


def inventory(action, delta=0):
    return {"type": "inventory-change", "operations": [op(action, delta)]}


def activation(effect, outcome, resolution="none"):
    return {"type": "item-effect", "actor": ACTOR, "item": ITEM, "effect": effect["id"],
            "trigger": effect["trigger"], "mode": effect["resolution"],
            "modifier": None if outcome == "automatic" else 3, "outcome": outcome, "resolution": resolution,
            "application": effect[outcome + "_effect"], "hint": effect[outcome + "_hint"],
            "inventory_operations": [op(effect["trigger"])]}


def ac(public):
    return int(re.search(r"(?m)^- AC: ([0-9]+)$", public["actor"]["combat"])[1])


def check(run):
    version = run.cli("verify")
    assert version["status"] == "PASS"
    print("Verified runtime", version["manifest"], flush=True)
    run.ctx("bootstrap")
    run.commit(1, mutations=[{"op": "scene-set", "scene": "start", "field": "Visible entities", "value": OBJECT}])
    turn, _ = run.ctx("turn")
    assert turn["scene"]["visible_entities"] == OBJECT and not turn["actor"]["inventory"]
    base_ac = ac(turn)
    run.ctx(reject="does not own")
    equip = effect_definition(activates_curse=True)
    use = effect_definition("effect-02", trigger="use", resolution="save", dc=15)
    card = item_from_card(item_card(ITEM, stackable=False, equippable=True, slot="ring",
                                    category="accessory", modifiers="hidden", identification="unidentified",
                                    enchanted="unknown").replace("Тестовый предмет", "Медное кольцо"))
    truth = truth_from_card(item_truth_card(cursed="yes", binding="equipped", removal_mode="automatic",
                                            removal_rule=RULE, removal_scope="item", effects=[equip, use])
                            .replace("Тестовый предмет", "Кольцо дождя"))
    run.commit(2, mechanic=inventory("acquire", 1), new_items=[card], item_truths=[truth],
               mutations=[{"op": "scene-set", "scene": "start", "field": "Visible entities", "value": "Пустой стол."}])
    public, private = run.ctx()
    assert public["item"] == card and private["item_truth"] == truth, (public["item"], card)
    assert not private["item_effect_events"] and not public["actor"]["equipment"] and ac(public) == base_ac
    symptom = "Лёгкая дрожь"
    run.commit(3, mechanic=activation(equip, "automatic"),
               mutations=[{"op": "condition-add", "actor": ACTOR, "condition": symptom}])
    run.check_hint(equip["automatic_hint"])
    public, private = run.ctx()
    assert [event["op"] for event in private["item_effect_events"]] == ["trigger", "activate"]
    assert public["actor"]["equipment"] == {ITEM: "ring"} and ac(public) == base_ac + 1
    assert private["item_state"]["curse_status"] == "active" and public["item"] == card
    outcome = run.roll(4, "item-effect", 3, 15, hidden=True)
    run.commit(4, mechanic=activation(use, outcome, "r-4"),
               mutations=[{"op": "condition-add", "actor": ACTOR, "condition": "Прохлада на ладони"}])
    run.check_hint(use[outcome + "_hint"])
    public, private = run.ctx()
    last = private["item_effect_events"][-1]
    assert last["op"] == "trigger" and last["roll"] == "roll-4" and last["outcome"] == outcome
    assert private["item_truth"] == truth and public["item"] == card
    run.commit(5, mechanic=inventory("unequip"), reject="blocks unequip")
    public, private = run.ctx()
    assert public["actor"]["equipment"] == {ITEM: "ring"} and ac(public) == base_ac + 1
    # A deliberately impossible modifier keeps the real dice deterministic for the fee branch.
    assert run.roll(6, "item-identification", -20, truth["base_dc"]) == "failure"
    run.commit(6, mechanic={"type": "item-identification", "mode": "check", "actor": ACTOR,
                            "item": ITEM, "approach": "arcana", "check": "Интеллект (Магия)",
                            "modifier": -20, "dc": truth["base_dc"], "outcome": "failure", "resolution": "r-6"})
    public, _ = run.ctx()
    assert public["item"] == card
    opening = public["actor"]["currency"]["gp"]
    assert run.roll(7, "item-identification-reroll", -20, truth["base_dc"], resolution=6, origin=6) == "failure"
    run.commit(7, mechanic={"type": "item-identification-reroll", "origin_transaction": "00000006",
                            "actor": ACTOR, "item": ITEM, "outcome": "failure", "resolution": "r-6"})
    receipt = run.cli("state_commit", "commit-intent", "00000007")
    assert receipt["replayed"] and receipt["save_revision"] == run.revision
    public, private = run.ctx()
    assert public["actor"]["currency"]["gp"] == opening - 10 and public["item"] == card
    assert len(private["item_truth"]["attempts"]) == 2
    run.commit(8, mechanic={"type": "item-identification", "mode": "automatic", "actor": ACTOR, "item": ITEM,
                            "approach": "spell", "automatic_rule": "Заклинание опознания."})
    public, private = run.ctx()
    item = public["item"]
    assert item["name"] == "Кольцо дождя" and item["identification"] == "identified"
    assert item["binding"] == "equipped" and item["removal_rule"] == RULE and item["curse_status"] == "active"
    assert public["actor"]["equipment"] == {ITEM: "ring"} and ac(public) == base_ac + 1
    run.commit(9, mechanic={"type": "item-curse-removal", "mode": "automatic", "actor": ACTOR, "item": ITEM,
                            "outcome": "success", "approach": "cleansing", "automatic_rule": RULE},
               mutations=[{"op": "condition-remove", "actor": ACTOR, "condition": symptom}])
    public, private = run.ctx()
    history = private["item_effect_events"]
    rows = history["recent"] if isinstance(history, dict) else history
    assert public["item"]["curse_status"] == "removed" and rows[-1]["op"] == "cleanse"
    assert public["actor"]["equipment"] == {ITEM: "ring"} and ac(public) == base_ac + 1
    run.commit(10, mechanic=inventory("unequip"))
    public, _ = run.ctx()
    assert not public["actor"]["equipment"] and ac(public) == base_ac
    run.commit(11, mechanic=inventory("equip"))
    public, private = run.ctx()
    assert public["actor"]["equipment"] == {ITEM: "ring"} and ac(public) == base_ac + 1
    history = private["item_effect_events"]
    count = history["total"] if isinstance(history, dict) else len(history)
    assert public["item"]["curse_status"] == "removed" and count == 4
    run.commit(12, mutations=[{"op": "recent-context-set", "scene": "start", "value": RECENT}])
    snapshot, _ = run.ctx("bootstrap")
    assert snapshot["scene"]["recent_context"] == RECENT
    turn, _ = run.ctx("turn")
    assert "recent_context" not in turn["scene"] and ac(turn) == base_ac + 1
    print("PASS calls", run.calls, "save revision", run.revision, "AC", base_ac, "->", ac(turn),
          "GP", opening, "->", turn["actor"]["currency"]["gp"], "context length", len(RECENT))


if __name__ == "__main__":
    fixture = Fixture("playing")
    try:
        check(Run(fixture.root))
    finally:
        fixture.close()

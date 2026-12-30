"""CLI acceptance with synthetic workshop approvals. No real campaign is accessed."""

from contextlib import closing
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


RUNTIME = Path(__file__).resolve().parent / "runtime"
ROUTES = [
    ("new", "coordinator"), ("await-lore", "lore-workshop"),
    ("await-characters", "character-workshop"), ("await-story", "story-workshop"),
    ("await-final-settings", "final-settings"), ("playable", None),
]
DOCS = ["SAVE.md", "CAMPAIGN.md", "LORE.md", "characters/pc-01.md", "characters/pc-02.md",
        "CAMPAIGN_STORY.md", "adventures/0001.md"]
CMD = [sys.executable, "-I", "-B", "-S", "-X", "utf8", "trusted.py"]
COUNTS = {"total": 0, "success": 0, "expected_rejections": 0}
PRIVATE = "ТолькоВедущему"


def cli(root, *args, reject=None):
    p = subprocess.run([*CMD, *args], cwd=root, capture_output=True, encoding="utf-8", timeout=30)
    COUNTS["total"] += 1
    if reject:
        assert p.returncode != 0 and not p.stdout, (args, p.stdout, p.stderr)
        result = json.loads(p.stderr)
        assert result["status"] == "FAIL" and reject.lower() in result["message"].lower(), (args, result)
        COUNTS["expected_rejections"] += 1
        return result
    assert p.returncode == 0 and not p.stderr, (args, p.returncode, p.stderr)
    result = json.loads(p.stdout)
    if args[0] == "turn_context":
        assert PRIVATE not in json.dumps(result["data"]["player_visible"], ensure_ascii=False), args
        assert "source_hashes" not in result and "metrics" not in result
    else:
        assert result["status"] == "PASS", (args, result)
    COUNTS["success"] += 1
    return result


def approved(stage, fixture, line, sha):
    docs = {name: (fixture.root / name).read_text(encoding="utf-8") for name in DOCS
            if (fixture.root / name).is_file()}
    ready = stage == "playable"
    for key, value in (("Lines", "Без натурализма"), ("Stop/pause signal", "Стоп"),
                       ("Control mode", "По согласию" if ready else "not-set"),
                       ("Absent controller policy", "Ждать" if ready else "not-set")):
        docs["CAMPAIGN.md"] = line(docs["CAMPAIGN.md"], key, value)
    save = docs["SAVE.md"].replace("### Secret Facts\n", f"### Secret Facts\n\n{PRIVATE}Состояние\n")
    for name, label, hidden, public in (
        ("LORE.md", "Lore", "DM Spoilers", "Мир туманов"),
        ("CAMPAIGN_STORY.md", "Story", "DM Spoilers", "Пропала экспедиция"),
        ("adventures/0001.md", "Adventure candidate" if not ready else "Active adventure",
         "DM Scenario", "След на переправе"),
    ):
        if name not in docs:
            continue
        marker = f"## {hidden}\n"
        docs[name] = docs[name].replace(marker, marker + f"\n{PRIVATE}{name}\n")
        docs[name] = docs[name].replace("## Player Introduction\n", f"## Player Introduction\n\n{public}\n")
        if name == "LORE.md":
            docs[name] += "\n" + "Скрытая запись. " * 320 + "\n"
        save = line(save, label + " sha256", sha(docs[name]))
    for n, hero in enumerate(("Астра", "Борис"), 1):
        name = f"characters/pc-{n:02d}.md"
        if name in docs:
            original = docs[name]
            docs[name] = line(original, "Name", hero)
            save = save.replace(sha(original), sha(docs[name]))
    docs["SAVE.md"] = save
    return docs


def stage_source(root, revision, kind, section, *, actor=None, public=False):
    pieces, offset = [], 0
    while offset is not None:
        args = ["turn_context", "source", "--source", kind, "--section", section,
                "--expected-save-revision", str(revision), "--offset", str(offset)]
        if actor:
            args += ["--actor", actor]
        envelope = cli(root, *args)
        assert envelope["save_revision"] == revision
        data = envelope["data"]
        assert not data["dm_private" if public else "player_visible"]
        page = data["player_visible" if public else "dm_private"]
        if revision:
            assert "Стоп" in page["policy"]["content_boundaries"]
        pieces.append(page["content"])
        offset = page.get("next_offset")
    return "".join(pieces)


def run():
    with TemporaryDirectory(prefix="dnd-setup-") as directory:
        root = Path(directory) / "campaign"
        shutil.copytree(RUNTIME, root)
        cli(root, "verify")
        sys.path.insert(0, str(RUNTIME / "tools"))
        from test_validate_runtime import Fixture, line, sha

        for revision, (stage, route) in enumerate(ROUTES):
            if revision:
                with closing(Fixture(stage, party=2, included=(1,))) as fixture:
                    docs = approved(stage, fixture, line, sha)
                changes = {name: value for name, value in docs.items()
                           if not (root / name).exists() or (root / name).read_bytes() != value.encode("utf-8")}
                tx = f"{revision:08d}"
                folder = root / "transactions" / tx
                for name, value in changes.items():
                    target = folder / "new" / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(value.encode("utf-8"))
                proposal = {"expected_save_revision": context["save_revision"],
                            "expected_configuration_revision": context["configuration_revision"],
                            "targets": list(changes), "rolls": [], "reason": f"Согласован этап {stage}"}
                (folder / "proposal.json").write_text(json.dumps(proposal), encoding="utf-8")
                previous = (root / "SAVE.md").read_bytes()
                prepared = cli(root, "state_commit", "prepare", tx)
                assert (root / "SAVE.md").read_bytes() == previous
                assert prepared["workflow_stage"] == stage and prepared["scope"] == "full"
                cli(root, "turn_context", "bootstrap", reject="unfinished transaction")
                applied = cli(root, "state_commit", "apply", tx)
                assert applied["workflow_stage"] == stage and applied["save_revision"] == revision
                for name, value in docs.items():
                    assert (root / name).read_bytes() == value.encode("utf-8"), name
                assert (folder / "status").read_bytes().strip() == b"committed"

            context = cli(root, "turn_context", "bootstrap")
            assert context["workflow_stage"] == stage and context["save_revision"] == revision
            assert context["configuration_revision"] == (0 if not revision else 2 if revision == 5 else 1)
            visible, private = context["data"]["player_visible"], context["data"]["dm_private"]
            assert visible["stage"] == stage and visible.get("next_action") == route
            assert stage_source(root, revision, "save", "document").encode() == (root / "SAVE.md").read_bytes()
            assert stage_source(root, revision, "campaign", "document").encode() == (root / "CAMPAIGN.md").read_bytes()
            if revision:
                settings = visible["campaign"]
                assert "Без натурализма" in settings["content_boundaries"] and "Стоп" in settings["content_boundaries"]
                assert ("Control mode: По согласию" if revision == 5 else "Control mode: not-set") in settings["party_setup"]
                if revision < 5:
                    assert settings["target_party_size"] == 2
            if revision == 1:
                assert not (root / "LORE.md").exists()
            if revision == 2:
                assert stage_source(root, revision, "lore", "document").encode() == (root / "LORE.md").read_bytes()
                assert "Мир туманов" in stage_source(root, revision, "lore", "Player Introduction", public=True)
                err = cli(root, "turn_context", "source", "--source", "lore", "--section", "document",
                          "--offset", "4096", "--expected-save-revision", "1", reject="stale")
                assert err["code"] == "STALE_REVISION"
            if revision >= 3:
                assert [pc["name"] for pc in visible["party"]] == ["Астра", "Борис"]
                for actor in ("pc-01", "pc-02"):
                    source = stage_source(root, revision, "character", "document", actor=actor)
                    assert source.encode() == (root / "characters" / (actor + ".md")).read_bytes()
                    assert "Player character HP bonus: 2" in source and "HP (current / max): 12 / 12" in source
            if revision == 4:
                assert private["adventure_candidate"] == "0001" and "adventure" not in visible
                assert PRIVATE in stage_source(root, revision, "story", "DM Spoilers")
                assert PRIVATE in stage_source(root, revision, "adventure", "DM Scenario")
                assert "Grant: success | pc-01" in stage_source(root, revision, "adventure", "Rewards")
                cli(root, "turn_context", "close", reject="active adventure")
            if revision == 5:
                assert visible["adventure"]["participants"] == ["pc-01"]
                assert "След на переправе" in visible["adventure"]["player_introduction"]
                assert "Пропала экспедиция" in visible["story_introduction"]
                assert "Мир туманов" in visible["lore_introduction"]
                assert PRIVATE in private["secret_facts"]
                assert "Ждать" in settings["party_setup"]
            print(f"OK {stage} route={route} save={revision} party={len(visible.get('party', []))}", flush=True)
        final = cli(root, "validate_runtime")
        assert final["active_adventure"] == "0001" and final["character_count"] == 2
        assert final["configuration_status"] == "ready" and final["scope"] == "full"
        assert not (root / "SESSION_HANDOFF.md").exists()
        print("PASS", COUNTS, flush=True)


if __name__ == "__main__":
    run()

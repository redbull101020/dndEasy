"""End-to-end release acceptance on a synthetic two-PC campaign, one verified process per request."""
from pathlib import Path
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile

lab=Path(__file__).resolve().parent
dist=lab/"runtime"
sys.path.insert(0,str(dist/"tools"))
from build_release import PACKAGE_FILES
from test_validate_runtime import Fixture
from test_state_render import write_intent

counts = [0, 0]

def launch(directory, *args, fail=False):
    counts[int(fail)] += 1
    p=subprocess.run([sys.executable,"-I","-B","-S","-X","utf8",str(directory/"trusted.py"),*args],
                     cwd=directory,timeout=50,capture_output=True,encoding="utf-8")
    assert p.returncode==int(fail) and "Traceback" not in p.stderr,(args,p.returncode,p.stdout[:100],p.stderr[:400])
    d=json.loads(p.stderr if fail else p.stdout)
    if fail:
        assert d["status"]=="FAIL",d
    return d

def state_hashes(root):
    return {n:hashlib.sha256((root/n).read_bytes()).hexdigest() for n in (
        "CAMPAIGN.md","SAVE.md","characters/pc-01.md","characters/pc-02.md")}

def run():
    f=Fixture("playable",party=2,included=(1,2))
    try:
        root=f.root
        for name in PACKAGE_FILES:
            if not (root/name).exists():
                (root/name).parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(dist/name,root/name)
        def cli(*args,**opts):
            return launch(root,*args,**opts)
        t,c="turn_context","state_commit"
        def apply(n, ops, **options):
            write_intent(f,n,mutations=ops,**options)
            result=cli(c,"commit-intent",n)
            assert result["status"]=="PASS" and not result['replayed']
            return result
        one,two,three,four,five,six,seven,eight,nine=[f"{i:08d}" for i in range(1,10)]
        start=cli(t,"bootstrap")
        assert (start['workflow_stage'],start['save_revision'])==('playable',5)
        scene=start["data"]["player_visible"]["scene"]
        assert scene["player_characters"]==["pc-01","pc-02"]
        kickoff=apply(one,[{"op":"active-combat-set","field":k,"value":v} for k,v in (
            ("Status","active"),("Round","1"),("Turn","pc-01"),("Initiative","pc-01=16, pc-02=10"),
            ("Participants","pc-01, pc-02"),("Situation","Темнеет."))])
        assert (kickoff["workflow_stage"],kickoff["save_revision"])==("playing",6)
        args=["--actor","pc-01","--known-configuration-revision","2"]
        combat=cli(t,"combat",*args)["data"]["player_visible"]
        assert "- Initiative: pc-01=16, pc-02=10" in combat["active_combat"]
        assert not combat["policy"]["changed"]
        assert "Absent controller policy" in combat["policy"]["party_setup"]
        assert "Stop/pause signal" in combat["policy"]["content_boundaries"]
        assert apply(two,[{"op":"combat-end"}])["save_revision"]==7
        assert cli(t,"combat",*args)["data"]["player_visible"]["active_combat"]=="- Status: inactive"
        print("PASS rev 5->7, playable->playing; two heroes; initiative; combat-end; known policy and boundaries")
        params=["--actor","pc-01","--resolution","r-1","--expression","1d20+2","--dc","14"]
        same=state_hashes(root)
        first=cli(c,"resolve-check",three,"--roll-id","roll-1",*params)
        tx=root/"transactions"/three
        assert json.loads((tx/"rolls.json").read_bytes())["rolls"]==[first]
        assert json.loads((tx/"roll-01.json").read_bytes())["event"]["roll"]==first
        assert first["rolls"][0]+2==first["total"]
        assert cli(c,"roll",three,"--roll-id","roll-1",*params)==first
        cli(t,"bootstrap",fail=True)
        recent=("На доске знак "+r"\1"+" ## Adventure Ledger. ")*130
        recent=recent[:4095].ljust(4095,'я')+"!"
        result=apply(three,[{"op":"recent-context-set","scene":scene["id"],"value":recent}])
        assert result["save_revision"]==8
        assert same["characters/pc-01.md"]==state_hashes(root)["characters/pc-01.md"]
        roll_info=cli(t,"turn",*args)["data"]
        assert "recent_context" not in roll_info["player_visible"]["scene"]
        assert "raw=" not in str(roll_info["player_visible"])
        assert "total="+str(first["total"]) in roll_info["dm_private"]["last_transition"]
        paid=["--reroll-origin",three,"--check-type","paid-reroll",*params]
        reroll=cli(c,"resolve-check",four,"--roll-id","roll-2",*paid)
        result=apply(four,[],mechanic={"type":"paid-reroll","actor":"pc-01","resolution":"r-1","origin_transaction":three,
                                        "new_outcome_gp_effect":0,"new_outcome_gp_reason":"Без дохода"})
        assert result["save_revision"]==9
        current=state_hashes(root)
        assert current["characters/pc-02.md"]==same["characters/pc-02.md"]
        assert cli(c,"commit-intent",four)["replayed"] and current==state_hashes(root)
        sheet=(root/"characters/pc-01.md").read_text(encoding="utf-8")
        assert "- GP: 10\n" in sheet and sheet.count("kind=reroll-fee; gp=-10")==1
        assert "kind=origin-reversal" in sheet and "kind=reroll-outcome" in sheet
        cli(c,"resolve-check",five,"--roll-id","roll-3",*paid,fail=True)
        draft=root/"transactions"/five
        assert current==state_hashes(root)
        if draft.exists():
            assert not list(draft.glob("roll*"))
            cli(c,"abort",five,"--reason","Повтор исхода запрещён")
        restarted=cli(t,"bootstrap")
        assert restarted["data"]["player_visible"]["scene"]["recent_context"]==recent
        assert not (root/"SESSION_HANDOFF.md").exists()
        assert "total="+str(reroll["total"]) in restarted["data"]["dm_private"]["last_transition"]
        assert "paid-reroll=used" in restarted["data"]["dm_private"]["last_transition"]
        print("PASS rev 7->9, durable roll; sheet unchanged; one 10 GP fee; retry, second reroll rejected; exact 4096 chars")
        assert apply(six,[{"op":"campaign-pause"}])["campaign_status"]=="paused"
        paused=cli(t,"bootstrap")
        assert paused["campaign_status"]=="paused" and paused["save_revision"]==10
        policy=cli(t,"turn",*args)["data"]["player_visible"]["policy"]
        assert policy["content_boundaries"]==combat["policy"]["content_boundaries"]
        assert policy["party_setup"]==combat["policy"]["party_setup"]
        before=state_hashes(root)
        cli(c,"resolve-check",seven,"--roll-id","roll-4",*params,fail=True)
        assert not (root/"transactions"/seven).exists()
        write_intent(f,seven,mutations=[{"op":"hp-delta","actor":"pc-01","value":-1}])
        cli(c,"commit-intent",seven,fail=True)
        assert before==state_hashes(root)
        cli(c,"abort",seven,"--reason","Команда во время паузы")
        cli(t,"turn",*args,"--expected-save-revision","9",fail=True)
        assert apply(eight,[{"op":"campaign-resume"}])["campaign_status"]=="active"
        assert cli(t,"bootstrap")["save_revision"]==11
        print("PASS rev 9->11, pause persisted, HP and new dice blocked, policy intact, stale page rejected, explicit resume")
        with tempfile.TemporaryDirectory() as tmp:
            snapshot,restored=Path(tmp)/"snapshot",Path(tmp)/"restored"
            state=cli(t,"bootstrap")
            assert cli("snapshot","create",str(snapshot))["save_revision"]==11
            assert launch(dist,"snapshot","restore",str(snapshot),str(restored))["save_revision"]==11
            assert state_hashes(root)==state_hashes(restored)
            assert (restored/"trusted.py").read_bytes()==(dist/"trusted.py").read_bytes()
            assert launch(restored,t,"bootstrap")==state
            assert launch(restored,c,"roll",four,"--roll-id","roll-2",*paid)==reroll
            replay=launch(restored,c,"commit-intent",four)
            assert replay["replayed"] and replay["save_revision"]==9 and replay["current_save_revision"]==11
            assert state_hashes(root)==state_hashes(restored)
            print("PASS external snapshot and restore, identical bootstrap and both sheets, roll receipt and replay rev 9/current 11")
    finally:
        f.close()

if __name__=="__main__":
    run()
    print('CLI calls', sum(counts), 'expected rejections', counts[1])

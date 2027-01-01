"""Controller-level observations only. Never import a snapshot on the host."""
import base64
import hashlib
import json
from pathlib import Path

import pytest

from evolab import cli, project_import as imp
from evolab.runner import supervisor, docker
from support import simulated_probe
from test_project_import import SAMPLES, ALERTS, copy, hashes


@pytest.fixture
def rig(tmp_path,monkeypatch):
    root=copy(tmp_path)
    stage=tmp_path/"stage"
    token=imp.stage(root,ALERTS,stage)
    inv=json.loads((stage/"inventory.json").read_bytes())
    cases=SAMPLES/"alerts.json"
    out=tmp_path/"result"
    data=json.loads(cases.read_bytes())
    opts=dict(calls=[],fault="")
    args=[str(stage),"--expect",token,"--cases",str(cases)]
    opts.update(out=out,args=args,start=["repo","baseline",*args,"--out",str(out)])
    probe=simulated_probe()
    def ready():
        if opts["fault"]=="unavailable":
            raise docker.Unavailable("do not leak")
        return probe
    def run(payload,image_id,*,project):
        assert project and image_id==probe["image_id"]
        job=json.loads(payload)
        assert "expected" not in job
        opts["calls"].append(job)
        n=len(opts["calls"])
        f=opts["fault"]
        if n==1:
            value=dict(passed=f!="test",ids=inv["tests"][:-1] if f=="skipped" else inv["tests"])
        else:
            assert "test_alerts.py" not in job["files"]
            expected=data["control" if n==2 else "issue"]["expected"]
            actual=expected if n==2 or f=="green" else [["eu:api","slow"]]
            if (n==2 and f=="control") or (n==4 and f=="unstable"):
                actual=[]
            value=dict(output=actual,rows=[dict(target=t,calls=1,own_ns=5,total_ns=10)
                                           for t in inv["reachable"]])
            if f=="hotspot":
                value["rows"]=[]
        res=dict(status="ok",value=value)
        if f=="error" and n>2:
            res=dict(status="error",error="TypeError")
        before=dict(cgroup_inode=1,affinity=[0],cpuset="0",monotonic_ns=1,
                    nr_periods=0,nr_throttled=0,throttled_usec=0,usage_usec=0,
                    **{k:probe["limits"][k] for k in ("cpu_max","pids_max","memory_max")})
        response=dict(before=before,after=dict(before,monotonic_ns=10),response=res)
        io=dict(timed_out=f=="timeout",attach_code=0,io_error=False,log_bytes=0,log_sha256="0"*64,
                protocol_b64=base64.b64encode(json.dumps(response).encode()).decode())
        cid=str(n if f!="reuse" else 1)*64
        return dict(name="evolab-repo-"+cid[:32],instance=cid,cleanup_instance=cid,removed=f!="cleanup",
                    image_id=image_id,state=dict(status="exited",oom=False,exit_code=0,error=False),
                    failure=None,exchange=io)
    monkeypatch.setattr(supervisor,"ready",ready)
    monkeypatch.setattr(supervisor,"run",run)
    return opts


def replay(rig):
    out=rig["out"]
    token=hashlib.sha256((out/"index.json").read_bytes()).hexdigest()
    return ["repo","check-baseline",*rig["args"],"--run",str(out),"--run-expect",token]


def test_frozen_red_and_replay(rig):
    assert cli.main(rig["start"])==0
    assert len(rig["calls"])==4 and rig["calls"][2]==rig["calls"][3]
    out=rig["out"]
    report=json.loads((out/"report.json").read_bytes())
    assert report["status"]=="reproduced" and report["counterexample"]["actual"]!=report["counterexample"]["expected"]
    assert report["hotspots"] and report["validation"] and report["protected"]
    assert report["auto_apply"] is False and report["requests"]==0
    before=hashes(out)
    check=replay(rig)
    rig["fault"]="unavailable"
    assert cli.main(check)==0 and len(rig["calls"])==4 and hashes(out)==before
    assert cli.main([*check[:-1],"a"*64])==2
    (out/"report.md").write_bytes(b"tampered")
    assert cli.main(check)==2 and cli.main(replay(rig))==2


@pytest.mark.parametrize("fault,count",[
    ("test",1),("skipped",1),("control",2),("unavailable",0),("cleanup",1),
    ("timeout",1),("hotspot",2),("error",3),("unstable",4),("green",3),("reuse",2)])
def test_no_false_red_or_spurious_continuation(rig,fault,count):
    rig["fault"]=fault
    assert cli.main(rig["start"])!=0
    assert len(rig["calls"])==count
    report=json.loads((rig["out"]/"report.json").read_bytes())
    assert report["status"]!="reproduced" and report["counterexample"] is None
    assert "do not leak" not in (rig["out"]/"report.md").read_text("utf8")
    assert cli.main(replay(rig))==0 and len(rig["calls"])==count


@pytest.mark.parametrize("bad",["{}","not-json",'{"control":1,"control":2}',
    '{"control":{"args":[],"expected":1},"issue":{"args":[],"expected":2}}',
    '{"control":{"args":[1],"expected":1},"issue":{"args":[1],"expected":2}}'])
def test_bad_acceptance_is_rejected_before_probe(rig,tmp_path,bad,monkeypatch):
    monkeypatch.setattr(supervisor,"ready",lambda:pytest.fail("unexpected probe"))
    path=tmp_path/"cases.json"
    path.write_text(bad)
    args=rig["start"]
    args[args.index("--cases")+1]=str(path)
    assert cli.main(args)==2 and not rig["out"].exists()


def test_changed_snapshot_rejected_before_probe(rig,monkeypatch):
    monkeypatch.setattr(supervisor,"ready",lambda:pytest.fail("unexpected probe"))
    (Path(rig["args"][0])/"snapshot"/"extra.py").write_text("pass")
    assert cli.main(rig["start"])==2 and not rig["out"].exists()


def test_no_report_can_be_written_inside_original(rig,tmp_path,monkeypatch):
    monkeypatch.setattr(supervisor,"ready",lambda:pytest.fail("unexpected probe"))
    root=tmp_path/"original"
    before=hashes(root)
    assert cli.main([*rig["start"][:-1],str(root/"accidental")])==2
    assert before==hashes(root) and not (root/"accidental").exists()


def test_bad_type_and_duplicate_phase_never_validate(rig):
    assert cli.main(rig["start"])==0
    out=rig["out"]
    path=out/"receipts.json"
    receipt=json.loads(path.read_bytes())
    receipt["events"][2]["event"]=receipt["events"][1]["event"]
    path.write_text(json.dumps(receipt),encoding="utf8")
    index=json.loads((out/"index.json").read_bytes())
    index[path.name]=hashlib.sha256(path.read_bytes()).hexdigest()
    (out/"index.json").write_text(json.dumps(index),encoding="utf8")
    assert cli.main(replay(rig))==2 and len(rig["calls"])==4


def test_invalid_issue_never_exposes_test_code_or_other_inputs(rig):
    assert cli.main(rig["start"])==0
    job=rig["calls"][2]
    assert job["action"]=="profile" and "tests" not in job
    assert all(name.endswith(".py") for name in job["files"])
    assert "control" not in job and "issue" not in job

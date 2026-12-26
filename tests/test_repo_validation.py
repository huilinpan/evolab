"""Source changes and synthetic receipts only. Never import or call the sample."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from evolab import cli, repository as repo, repo_patch, repo_validation as rv
from evolab.evidence import read_json
from test_inventory import snap, update

CANDIDATE = Path(__file__).resolve().parents[1]/"plans"/"repo-demo"/"counts.txt"
TARGET = "inventory_counts.py:count_orders"


def contents(folder):
    return {p.relative_to(folder):sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
def copies(tmp_path,snap):
    out=tmp_path/"stage"
    repo.stage(snap,out)
    return snap,out


@pytest.mark.parametrize("expression,ok",[
    ("len(b)",True),("len(a,b)",False),("len()",False),("len(obj=b)",False),("len(*b)",False),
    ("sum(a)",True),("sum(a,0,start=0)",False),("sum(a,start=0)",True),("max(a,b,default=0)",False),
    ("max(a,default=0)",True),("range(0,1,2,3)",False),("list(a,b)",False)])
def test_builtin_shapes(snap,expression,ok):
    update(snap,"inventory_counts.py",
           f"def counts(a:list[int],b:list[int])->list[int]:\n    return [{expression}]\n".encode())
    assert bool(repo.inspect(snap)["candidates"])==ok


@pytest.mark.parametrize("kind",["wrong_arity","wildcard","alias","rebind","input"])
def test_baseline_rejections_before_worker(kind,snap,tmp_path,monkeypatch):
    header=""
    if kind=="wildcard":
        header="from helper import *\n"
        update(snap,"helper.py",b"len = 3\n")
    body={"wrong_arity":"return [len(a,b)]","wildcard":"return [len(a)]",
          "alias":"counts=a\n    counts[0]=1\n    return counts",
          "rebind":"counts={}\n    counts=a\n    counts[0]=1\n    return counts",
          "input":"a={}\n    a[0]=1\n    return b"}[kind]
    update(snap,"inventory_counts.py",
           f"{header}def counts(a:list[int],b:list[int])->list[int]:\n    {body}\n".encode())
    monkeypatch.setattr(rv,"packet",lambda *_:pytest.fail("packet for rejected module"))
    assert repo.inspect(snap)["status"]=="no_supported_function"
    with pytest.raises(ValueError):
        repo.stage(snap,tmp_path/"stage")
    assert not (tmp_path/"stage").exists()


@pytest.mark.parametrize("scenario,phases,reason",[
    ("matched",7,None),("baseline_failed",1,"baseline_tests_failed"),
    ("baseline_exception",1,"baseline_exception"),("no_hotspot",2,"no_matching_hotspot"),
    ("wrong_result",4,"behavior_changed"),("wrong_type",4,"trial_invalid_type"),
    ("regression",5,"trial_tests_failed"),("unstable_baseline",6,"unstable_baseline"),
    ("workload_changed",7,"workload_changed"),("timeout",3,"timeout"),
    ("cleanup_failed",1,"cleanup_unverified")])
def test_no_dispatch_or_promotion(copies,tmp_path,scenario,phases,reason):
    snap,stage=copies
    original=(contents(snap),contents(stage))
    record=tmp_path/"record"
    data=rv.rehearse(snap,stage,TARGET,CANDIDATE.read_bytes(),scenario)
    rv.save(record,data,snap,stage)
    verdict=rv.replay(snap,stage,record)
    assert verdict["origin"]=="synthetic" and verdict["score"] is None
    assert verdict["phases"]==phases and verdict["reason"]==reason
    assert not any(verdict[k] for k in ["executed","adoption_enabled","timing_enabled","measurements"])
    assert len(data["observations.json"])==phases
    assert len(set(row["instance"] for row in data["observations.json"]))==phases
    assert data["plan.json"]["change"]["before"]==data["plan.json"]["change"]["restored"]
    assert original==(contents(snap),contents(stage))


def test_packet_and_bytes_only(copies):
    snap,stage=copies
    meta,patch,projects=repo_patch.build(snap,stage,TARGET,CANDIDATE.read_bytes())
    assert meta["change"]["before"]!=meta["change"]["after"]
    assert "counts[item]" in patch and "test_counts" not in patch
    assert projects["trial"]["modules"]["test_counts"]==projects["baseline"]["modules"]["test_counts"]
    assert projects["trial"]["modules"]["report_workload"]==projects["baseline"]["modules"]["report_workload"]
    assert projects["trial"]["modules"]["inventory_counts"]!=projects["baseline"]["modules"]["inventory_counts"]
    isolation=rv.isolation()
    assert not isolation["transport_enabled"] and not isolation["mounts"]
    assert {"--network=none","--read-only","--cap-drop=ALL","--user=65534:65534","--pull=never",
            "--memory=512m","--cpus=1","--pids-limit=32"}<=set(isolation["options"])
    compile(rv.WORKER.read_bytes(),"worker","exec")  # syntax only
    for i,(side,action) in enumerate(rv.PHASES):
        job=rv.packet(meta,projects,i)
        assert job["project"]==projects[side] and "expected" not in job
        assert ("cases" in job)==(action=="contract")


@pytest.mark.parametrize("change",["other","signature","extra","decorator","side_effect","same",
                                   "dependency","tests","too_big","syntax","escape"])
def test_no_change_to_other_functions_or_tests(copies,change):
    snap,stage=copies
    source=CANDIDATE.read_bytes()
    if change=="same":
        source=("\n".join((snap/"inventory_counts.py").read_text().splitlines()[3:5])+"\n").encode()
    source={"signature":source.replace(b"items:",b"other:"),"extra":source+b"\ndef x(): pass\n",
            "decorator":b"@classmethod\n"+source,"side_effect":source.replace(b"counts = {}",b"items[0] = 0"),
            "dependency":source.replace(b"counts = {}",b"import os"),"too_big":b" "*12001,
            "syntax":b"def ("}.get(change,source)
    target={"other":"inventory_counts.py:append_log","tests":"test_counts.py:count_orders",
            "escape":"../inventory_counts.py:count_orders"}.get(change,TARGET)
    with pytest.raises(ValueError):
        rv.rehearse(snap,stage,target,source,"matched")


@pytest.mark.parametrize("edit",["plan.json","observations.json","patch.diff","replacement.txt","verdict.json","extra"])
def test_artifact_changes_and_overwrite_refused(copies,edit,tmp_path,capsys):
    snap,stage=copies
    out=tmp_path/"out"
    args=["repo","rehearse",str(snap),"--stage",str(stage),"--target",TARGET,
          "--candidate",str(CANDIDATE),"--simulate","matched","--out",str(out)]
    check=["repo","replay",str(snap),"--stage",str(stage),"--record",str(out)]
    assert cli.main(args)==0 and cli.main(check)==0
    initial=contents(out)
    assert cli.main(args)==2 and initial==contents(out)
    assert cli.main(args[:-1]+[str(stage/"artifacts")])==2
    assert cli.main(check+["--expect","0"*64])==2
    path=out/edit
    if edit.endswith(".json"):
        obj=read_json(path)
        if edit=="observations.json":
            obj.reverse()
        elif edit=="verdict.json":
            obj["adoption_enabled"]=True
        else:
            obj["isolation"]["network"]=True
        path.write_text(json.dumps(obj),"utf8")
    else:
        with path.open("ab") as f:
            f.write(b"\n")
    assert cli.main(check)==2 and "Traceback" not in capsys.readouterr().err


def test_profile_rank_and_invalid_counts():
    plan=dict(target=["m","f"],candidates=[["m","f"],["m","g"]])
    value=dict(output=1,rows=[dict(target=t,calls=1,own_ns=1,cumulative_ns=i+2)
                              for i,t in enumerate(plan["candidates"])])
    assert rv._hotspot(plan,value)==["m","g"]
    for edit in [dict(own_ns=999),dict(calls=True),dict(target=["m","other"]),dict(calls=0)]:
        broken=deepcopy(value)
        broken["rows"][0].update(edit)
        with pytest.raises(ValueError):
            rv._hotspot(plan,broken)


def test_untrusted_dependency_and_metadata(snap,tmp_path):
    stage=tmp_path/"stage"
    update(snap,"requirements.txt",b"external==1\n")
    repo.stage(snap,stage)
    with pytest.raises(ValueError,match="external dependencies"):
        rv.rehearse(snap,stage,TARGET,CANDIDATE.read_bytes(),"matched")
    update(snap,"requirements.txt",b"# stdlib\n")
    update(snap,"report_workload.py",b"from missing import helper\ndef render_report(): return helper()\n")
    stage=tmp_path/"other"
    repo.stage(snap,stage)
    with pytest.raises(ValueError,match="dependency"):
        rv.rehearse(snap,stage,TARGET,CANDIDATE.read_bytes(),"matched")


@pytest.mark.parametrize("eol",[b"\n",b"\r\n"])
@pytest.mark.parametrize("suffix",[False,True])
def test_exact_byte_boundary_and_no_final_newline(eol,suffix):
    original=eol.join([b"# UTF8",b"def counts(a:list[int],b:list[int])->list[int]:",b"    return a"])
    tail=eol*2+b"# unchanged" if suffix else b""
    candidate=b"def counts(a:list[int],b:list[int])->list[int]:\n    v = b\n    return v\n"
    out,change,patch=repo_patch._replace(original+tail,"counts.py","counts",candidate)
    assert out==original.replace(b"return a",b"v = b"+eol+b"    return v")+tail
    assert change["before"]==change["restored"] and "No newline at end of file" in patch

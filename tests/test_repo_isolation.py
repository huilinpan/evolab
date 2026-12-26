"""All inputs are inert bytes or synthetic supervisor receipts. No container start."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from evolab import cli, preparation, repo_isolation as iso, repo_validation as rv, repository
from evolab.contracts import digest
from evolab.evidence import read_json
from evolab.runner import docker
from test_inventory import snap, update
from test_repo_validation import CANDIDATE, contents, copies


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbid(*args):
        pytest.fail("unexpected Docker call")
    for fn in ("_container","_docker","_exchange"):
        monkeypatch.setattr(docker,fn,forbid)
    monkeypatch.setattr(preparation,"package",lambda wheel:dict(wheel_sha256=str(wheel)))


@pytest.fixture(scope="module")
def compiled(tmp_path_factory):
    root=CANDIDATE.parents[1]/"repo-sample"
    stage=tmp_path_factory.mktemp("sample")/"stage"
    repository.stage(root,stage)
    real=preparation.package
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(preparation,"package",lambda wheel:dict(wheel_sha256="fixture"))
        data=iso.prepare(root,stage,CANDIDATE.read_bytes(),None)
    assert preparation.package is real
    return data["plan.json"],data["example-trace.json"]


@pytest.fixture
def pair(compiled):
    return deepcopy(compiled)


def test_correctness_and_wire_projection(copies,monkeypatch):
    root,stage=copies
    before=contents(root),contents(stage)
    sent=[]
    real=rv.packet
    def capture(*args):
        job=real(*args)
        sent.append(job)
        return job
    monkeypatch.setattr(rv,"packet",capture)
    data=iso.prepare(root,stage,CANDIDATE.read_bytes(),None)
    plan=data["plan.json"]
    verdict=iso.assess(plan,data["example-trace.json"])
    assert verdict["simulation"]=="complete" and verdict["state"]=="blocked"
    assert verdict["cases"]==24 and verdict["phases"]==7 and verdict["score"] is None
    assert not any(verdict[k] for k in ["executed","measurements","timing_enabled","dispatch_enabled","adoption_enabled"])
    assert not plan["isolation"]["transport_enabled"] and not plan["isolation"]["mounts"]
    assert len({s["request_sha256"] for s in plan["steps"]})==7
    for job,step in zip(sent,plan["steps"],strict=True):
        wire=json.dumps(job,separators=(",",":")).encode()
        assert step["stdin_sha256"]==sha256(wire).hexdigest() and len(wire)==step["stdin_bytes"]
        assert set(job)<={"project","action","cases","target","candidates"}
        assert set(job["project"])=={"modules","tests","workload"}
        if step["action"]=="contract":
            assert job["cases"]==plan["contract_cases"]
    assert iso._oracle(plan["contract_cases"])["workload"]==4124
    assert before==(contents(root),contents(stage))


@pytest.mark.parametrize("idx",range(7))
@pytest.mark.parametrize("edit,reason",[
    (dict(removed=False,timed_out=True,oom_killed=True,exit_code=137),"cleanup_unverified"),
    (dict(cleanup_instance="sim-mismatch"),"cleanup_unverified"),
    (dict(state_read=False,exit_code=3),"state_unavailable"),
    (dict(timed_out=True,exit_code=None),"timeout"),
    (dict(oom_killed=True,exit_code=137),"memory_limit"),
    (dict(exit_code=137),"runtime_error"),(dict(exit_code=3),"runtime_error"),
    (dict(oom_killed=True),"inconsistent_exit"),(dict(exit_code=None),"inconsistent_exit"),
    (dict(log_bytes=65537),"output_limit"),
    (dict(protocol='{"status":"ok","status":"ok","value":0}'),"protocol_error"),
    (dict(protocol='{"status":"ok","value":NaN}'),"protocol_error"),
])
def test_first_terminal_receipt_at_any_phase(pair,idx,edit,reason):
    plan,trace=pair
    rows=trace["receipts"]
    rows[idx].update(edit)
    if idx<6:
        with pytest.raises(ValueError,match="after terminal"):
            iso.assess(plan,trace)
    del rows[idx+1:]
    result=iso.assess(plan,trace)
    assert result["reason"]==reason and result["stopped_at"]==idx
    assert result["simulation"]=="stopped" and not result["adoption_enabled"]


@pytest.mark.parametrize("edit", [
    dict(instance="sim-phase-0"),dict(ordinal=True),dict(ordinal=0),dict(request_sha256="b"*64),
    dict(log_bytes=True),dict(removed=1),dict(exit_code=False),dict(oom_killed=0),dict(extra=None)
])
def test_reject_ambiguous_or_unbound_receipts(pair,edit):
    plan,trace=pair
    trace["receipts"][1].update(edit)
    with pytest.raises(ValueError):
        iso.assess(plan,trace)


def test_limit_boundaries_use_actual_utf8_bytes(pair):
    plan,trace=pair
    last=trace["receipts"][-1]
    last["log_bytes"]=65536
    raw=last["protocol"]
    last["protocol"]=raw+" "*(4194304-len(raw.encode()))
    assert iso.assess(plan,trace)["simulation"]=="complete"
    last["protocol"]+=" "
    assert iso.assess(plan,trace)["reason"]=="protocol_limit"
    last["protocol"]="中"*1400000
    assert iso.assess(plan,trace)["reason"]=="protocol_limit"


@pytest.mark.parametrize("idx,kind,reason",[
    (0,"tests","test_inventory_changed"),(1,"workload","workload_oracle_mismatch"),
    (2,"wrong","baseline_oracle_mismatch"),(3,"wrong","trial_oracle_mismatch"),
    (3,"bool","trial_invalid_type"),(3,"missing","trial_invalid_type"),
    (4,"tests","test_inventory_changed"),(5,"workload","unstable_baseline"),
    (6,"workload","workload_changed"),
])
def test_oracle_and_project_checks(pair,idx,kind,reason):
    plan,trace=pair
    rows=trace["receipts"]
    del rows[idx+1:]
    raw=json.loads(rows[-1]["protocol"])
    if kind=="tests":
        raw["value"][0]["tests"]=2
    elif kind=="workload":
        if idx==1:
            raw["value"]["output"]=4123
        else:
            raw["value"]=4123
    elif kind=="missing":
        raw["value"].pop()
    else:
        raw["value"][2][0]=True if kind=="bool" else -1
    rows[-1]["protocol"]=json.dumps(raw)
    result=iso.assess(plan,trace)
    assert result["reason"]==reason
    assert result["case_index"]==(2 if kind=="wrong" else None)


def test_same_wrong_behavior_does_not_pass_and_no_short_success(pair):
    plan,trace=pair
    rows=trace["receipts"]
    for n in range(1,7):
        with pytest.raises(ValueError,match="premature"):
            iso.assess(plan,dict(trace,receipts=rows[:n]))
    for idx in (2,3):
        rows[idx]["protocol"]=json.dumps(dict(status="ok",value=[[]]*24))
    with pytest.raises(ValueError,match="after terminal"):
        iso.assess(plan,trace)
    assert iso.assess(plan,dict(trace,receipts=rows[:3]))["case_index"]==1


def test_only_the_approved_snapshot_can_use_this_oracle(snap,tmp_path):
    update(snap,"test_counts.py",(snap/"test_counts.py").read_bytes()+b"\n# changed\n")
    stage=tmp_path/"isolated"
    repository.stage(snap,stage)
    with pytest.raises(ValueError,match="no approved"):
        iso.prepare(snap,stage,CANDIDATE.read_bytes(),None)


def test_cli_record_external_trace_and_package_checks(copies,tmp_path,capsys):
    root,stage=copies
    out=tmp_path/"sealed"
    common=[str(root),"--stage",str(stage),"--wheel","local.whl"]
    make=["repo","prepare-isolation",*common,"--candidate",str(CANDIDATE),"--out",str(out)]
    def run(args,valid=True):
        assert cli.main(args)==2
        data=capsys.readouterr()
        assert "Traceback" not in data.err
        if valid:
            assert not data.err
            return json.loads(data.out)
        assert not data.out and "evolab:" in data.err
    positive=run(make)
    plan=read_json(out/"plan.json")
    check=["repo","check-isolation",*common,"--record",str(out),"--expect",digest(plan)]
    assert run(check)==positive
    run(make,False)
    run(check[:-1]+["f"*64],False)
    run(["different.whl" if v=="local.whl" else v for v in check],False)
    trace=read_json(out/"example-trace.json")
    path=tmp_path/"trace.json"
    def verify(valid):
        path.write_text(json.dumps(trace),"utf8")
        return run(check+["--trace",str(path),"--trace-expect",digest(trace)],valid)
    trace["receipts"][-1]["removed"]=False
    assert verify(True)["reason"]=="cleanup_unverified"
    run(check+["--trace",str(path)],False)
    run(check+["--trace",str(path),"--trace-expect","a"*64],False)
    trace["origin"]="live"
    verify(False)
    trace.update(origin="synthetic",plan_sha256="0"*64)
    verify(False)
    plan["adoption_enabled"]=True
    (out/"plan.json").write_text(json.dumps(plan),"utf8")
    run(check[:-1]+[digest(plan)],False)

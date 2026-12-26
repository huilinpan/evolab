"""Engine-free verification of supervised repository phases and paired controls."""
from base64 import b64encode, b64decode
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from evolab import affinity, preparation, repo_execution as execution, repo_isolation as iso, repo_patch
from evolab.evaluator.paired import order
from evolab.evidence import read_json, write_once
from evolab.runner import docker, supervisor
from support import simulated_probe
from test_inventory import snap
from test_repo_validation import CANDIDATE, copies


def point(t, affinity=(0,1)):
    return dict(monotonic_ns=t, cgroup_inode=12, affinity=list(affinity), cpuset="0-1",
                cpu_max=["100000","100000"], pids_max=32, memory_max=2**29,
                nr_periods=5, nr_throttled=1, throttled_usec=111, usage_usec=55)


def protocol(reply):
    return b64encode(json.dumps(dict(before=point(1),after=point(2),response=reply)).encode()).decode()


def event(i, reply):
    cid=f"{i:064x}"
    return dict(name=f"evolab-repo-{i:032x}", instance=cid, cleanup_instance=cid, removed=True,
                image_id=simulated_probe()["image_id"], failure=None,
                state=dict(status="exited",oom=False,exit_code=0,error=False),
                exchange=dict(protocol_b64=protocol(reply), timed_out=False, attach_code=0,
                              io_error=False, log_bytes=0, log_sha256=sha256(b"").hexdigest()))


@pytest.fixture
def sample(copies,monkeypatch):
    root,stage=copies
    monkeypatch.setattr(preparation,"package",lambda wheel:dict(wheel_sha256="fixture"))
    data=iso.prepare(root,stage,CANDIDATE.read_bytes(),None)
    plan=data["plan.json"]
    _,_,projects=repo_patch.build(root,stage,iso.TARGET,CANDIDATE.read_bytes())
    events=[]
    for i,row in enumerate(data["example-trace.json"]["receipts"]):
        reply=json.loads(row["protocol"])
        if plan["steps"][i]["action"]=="tests":
            reply["value"][0]["succeeded"]=execution.TESTS.copy()
        events.append(event(i,reply))
    binding=execution._binding(plan,simulated_probe())
    monkeypatch.setattr(docker,"_docker",lambda *args: pytest.fail("engine not allowed"))
    return (plan,projects,binding), events


def test_supervised_replay_is_independent_of_engine(sample,tmp_path,monkeypatch):
    (plan,projects,binding),events=sample
    stream=iter(events)
    monkeypatch.setattr(supervisor,"run",lambda *_:next(stream))
    out=tmp_path/"archive"
    out.mkdir()
    write_once(out/"binding.json",binding)
    verdict=execution.assess(plan,projects,binding,out=out)
    assert verdict["status"]=="sample_correctness_passed" and verdict["phases"]==7
    assert verdict["cleanup_verified"] and not verdict["adoption_enabled"]
    assert not verdict["timing_enabled"] and verdict["score"] is None
    write_once(out/"result.json",verdict)
    expected=verdict["evidence_sha256"]
    assert execution.replay(plan,projects,out,expected)==verdict
    with pytest.raises(ValueError,match="mismatch"):
        execution.replay(plan,projects,out,"0"*64)
    rows=[read_json(out/f"{i}.json") for i in range(7)]
    with pytest.raises(ValueError,match="truncated"):
        execution.assess(plan,projects,binding,recorded=rows[:-1])
    rows[1]["event"]["exchange"]["log_bytes"]+=1
    with pytest.raises(ValueError,match="binding mismatch"):
        execution.assess(plan,projects,binding,recorded=rows)


@pytest.mark.parametrize("fault,why,count",[
    ("wrong","trial_oracle_mismatch",4),("test_ids","trial_test_ids_failed",5),
    ("timeout","timeout",1),("cleanup","cleanup_unverified",1),("crash","runtime_error",1),
    ("oom","memory_limit",1),("state","state_unavailable",1),("image","runner_unavailable",1),
    ("read","runner_unavailable",1),("bad_json","protocol_error",1)])
def test_stop_and_preserve_first_failure(sample,monkeypatch,tmp_path,fault,why,count):
    args,events=sample
    item=events[count-1]
    io=item["exchange"]
    if fault in ("wrong","test_ids"):
        reply=json.loads(b64decode(io["protocol_b64"]))["response"]
        if fault=="wrong":
            reply["value"][2][0]+=1
        else:
            reply["value"][0]["succeeded"].reverse()
        io["protocol_b64"]=protocol(reply)
    elif fault in ("timeout","cleanup"):
        io["timed_out"]=True
        if fault=="cleanup":
            item["cleanup_instance"]=events[1]["instance"]
    elif fault in ("crash","oom"):
        item["state"].update(exit_code=137,oom=fault=="oom")
    elif fault=="state":
        item["state"]=None
    elif fault=="read":
        io["io_error"]=True
    elif fault=="image":
        item["image_id"]="different"
    else:
        io["protocol_b64"]="eA=="
    stream=iter(events[:count])
    monkeypatch.setattr(supervisor,"run",lambda *_:next(stream))
    report=execution.assess(*args,out=tmp_path)
    assert report["reason"]==why and report["phases"]==count
    assert report["cleanup_verified"]==(fault!="cleanup")
    assert report["case_index"]==(2 if fault=="wrong" else None)
    rows=[read_json(tmp_path/f"{i}.json") for i in range(count)]
    assert execution.assess(*args,recorded=rows)==report
    with pytest.raises(ValueError,match="terminal"):
        execution.assess(*args,recorded=rows+rows[:1])


def test_instance_reuse_and_changed_input_rejected(sample,tmp_path,monkeypatch):
    args,events=sample
    stream=iter([events[0],events[0]])
    monkeypatch.setattr(supervisor,"run",lambda *_:next(stream))
    with pytest.raises(ValueError,match="reused"):
        execution.assess(*args,out=tmp_path)
    plan,projects,binding=args
    plan["steps"][0]["stdin_bytes"]+=1
    with pytest.raises(ValueError,match="input drift"):
        execution._wire(plan,projects,0)


@pytest.mark.parametrize("change",[
    dict(cgroup_inode=0),dict(nr_throttled=3),dict(usage_usec=31),dict(monotonic_ns=1),
    dict(affinity=[True]),dict(affinity=[1,0]),dict(cpuset="1-2"),dict(memory_max=2**28)])
def test_resource_drift_or_invalid_counters(change):
    with pytest.raises(ValueError):
        execution._resources(point(1),{**point(2),**change},simulated_probe()["limits"])


def test_effective_cpus_contain_affinity():
    assert execution._allowed("0-2,5,9-11",[1,5,9])
    for cpus in ("0-1,3-5","0-1,1-2","2-1","0-","0,,2"):
        assert not execution._allowed(cpus,[0,2])


def test_physical_failure_precedence_when_channels_overflow():
    row=event(1,{})
    row["exchange"]["log_bytes"]=docker.OUTPUT_BYTES+1
    row["state"].update(status="running")
    def reason():
        return execution._envelope(row,row["image_id"])[0]
    assert reason()=="output_limit"
    row["state"].update(status="exited",oom=True)
    assert reason()=="inconsistent_exit"
    row["state"].update(exit_code=137)
    assert reason()=="memory_limit"
    row["state"].update(oom=False)
    assert reason()=="runtime_error"
    row["exchange"]["timed_out"]=True
    assert reason()=="timeout"
    row["state"]=None
    assert reason()=="state_unavailable"
    row["removed"]=False
    assert reason()=="cleanup_unverified"


def test_control_checks_order_outputs_span_and_affinity():
    limits=simulated_probe()["limits"]
    outer=dict(before=point(1),after=point(3_000_000_000))
    sample=dict(ns=60_000_000,values=[4124])
    body=dict(start=point(2,[0]),end=point(2_000_000_000,[0]),pilot=sample,repeats=1,
              pairs=[dict(order=order(i),base=sample.copy(),test=sample.copy()) for i in range(12)])
    report=affinity._block(body,"single",outer,limits)
    assert report["within_reference_band"] and report["ratios"]==[1]*10
    for mutate in [lambda b:b["pairs"][1]["order"].reverse(),
                   lambda b:b["pairs"][3]["base"].update(values=[0]),
                   lambda b:b["end"].update(monotonic_ns=100),
                   lambda b:b["pairs"].pop(),lambda b:b.update(repeats=True),
                   lambda b:[b[k].update(cpuset="0") for k in ("start","end")]]:
        changed=deepcopy(body)
        mutate(changed)
        with pytest.raises(ValueError):
            affinity._block(changed,"single",outer,limits)
    with pytest.raises(ValueError):
        affinity._block(body,"default",outer,limits)
    for pair in body["pairs"]:
        pair["test"]["ns"]=35_000_000
    assert not affinity._block(body,"single",outer,limits)["within_reference_band"]

"""Black-box gates with synthetic transport. Never execute the source snapshot on the host."""
from contextlib import contextmanager
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from evolab import multifile_gate as gate
from evolab.runner import supervisor, session, docker
from support import simulated_probe
from test_live_evidence import event
from test_multifile_patch import sample,bundle,call,FIX,hashes


@pytest.fixture
def rig(tmp_path,sample,monkeypatch):
    root,stage,token,inv,*_ = sample
    out,key=bundle(tmp_path,sample)
    cases=json.loads((FIX/"cases.json").read_bytes())
    rows=[cases["control"],*cases["extra"],dict(args=[[1,2],[2]],expected=[1])]
    loads={k:v for k,v in zip(gate.LOADS,rows)}
    design=tmp_path/"loads.json"
    design.write_text(json.dumps(dict(target="tally:counts",loads=loads)))
    result=tmp_path/"result"
    state=dict(fault="",jobs=[],sessions=[],path=result,
               args=[stage,"--expect",token,"--patch",out,"--patch-expect",key,
                     "--cases",FIX/"cases.json","--loads",design])

    def ready():
        if state["fault"]=="probe":
            raise docker.Unavailable("sensitive error text")
        return simulated_probe()

    def run(payload,image,*,project):
        job=json.loads(payload)
        n=len(state["jobs"])
        state["jobs"].append(job)
        fault=state["fault"]
        assert project and "expected" not in job
        assert ("summary.py" in job["files"])==(n>=4)
        if n in (0,4):
            value=dict(passed=not (fault=="old_test" and n==0 or fault=="new_test" and n==4),
                       ids=inv["tests"] if not (fault=="missing" and n==4) else [])
        else:
            assert "test_catalog.py" not in job["files"]
            case=next(r for r in [cases["control"],cases["issue"],*cases["extra"]] if r["args"]==job["args"])
            output=case["expected"]
            if n in (2,3) and fault!="green":
                output=[0,1,0]
            if (n==1 and fault=="control" or n==3 and fault=="flaky" or n==5 and fault=="regression"
                    or n==6 and fault=="feature" or n==8 and fault=="extra"):
                output=["wrong"]
            value=dict(output=output,rows=[dict(target=k,calls=1,own_ns=1,total_ns=2) for k in job["targets"]])
        receipt=event(n,dict(status="ok",value=value))
        if fault=="timeout": receipt["exchange"]["timed_out"]=True
        if fault=="dirty": receipt["removed"]=False
        if n==2 and fault=="reuse": receipt=event(1,dict(status="ok",value=value))
        return receipt

    @contextmanager
    def attach(job,*unused,repository_receipt):
        fault=state["fault"]
        n=len(state["sessions"])
        state["sessions"].append(job)
        assert ("summary.py" in job["project"]["files"])==(n==3)
        assert "test_catalog.py" not in job["project"]["files"] and "expected" not in job
        repository_receipt["instance"]=f"{n+200:064x}"
        def request(cmd):
            load=cmd["load"]
            ns=60_000_000
            if n==3 or n==1 and fault=="noise":
                ns=25_000_000
                if load=={"entry":"report","guard":"sparse_queries"}.get(fault):
                    ns=120_000_000
            if fault=="timer": raise session.Rejected("timeout")
            value=loads[load]["expected"] if fault!="wrong_output" else False
            return [value]*cmd["repeats"],ns
        try:
            yield SimpleNamespace(request=request)
            repository_receipt["clean_exit"]=True
        finally:
            repository_receipt["removed"]=fault!="timer_cleanup"
    monkeypatch.setattr(supervisor,"ready",ready)
    monkeypatch.setattr(supervisor,"run",run)
    monkeypatch.setattr(session,"_attached",attach)
    return state


def assess(rig):
    code=call("test-patch",*rig["args"],"--out",rig["path"])
    return code,json.loads((rig["path"]/"report.json").read_bytes())


def review(rig):
    out=rig["path"]
    index=sha256((out/"index.json").read_bytes()).hexdigest()
    return call("review-patch",*rig["args"],"--run",out,"--run-expect",index)


@pytest.mark.parametrize("fault,n",[
    ("probe",0),("old_test",1),("control",2),("green",3),("flaky",4),("new_test",5),
    ("missing",5),("regression",6),("feature",7),("extra",9),("timeout",1),("dirty",1),("reuse",3)])
def test_failed_gates_never_time_or_apply(rig,fault,n):
    rig["fault"]=fault
    code,report=assess(rig)
    assert code!=0 and report["decision"] in ("rejected","inconclusive")
    assert report["timing"] is None and not report["auto_apply"] and not rig["sessions"]
    assert len(rig["jobs"])==n and review(rig)==0 and len(rig["jobs"])==n
    assert "sensitive error text" not in (rig["path"]/"report.html").read_text("utf8")


@pytest.mark.parametrize("fault,decision",[
    ("pass","recommend_review"),("entry","keep_original"),("guard","keep_original"),
    ("noise","inconclusive"),("timer","inconclusive"),("wrong_output","inconclusive"),
    ("timer_cleanup","inconclusive")])
def test_paired_protection_and_engine_free_replay(rig,fault,decision,monkeypatch):
    rig["fault"]=fault
    code,report=assess(rig)
    assert report["decision"]==decision and not report["auto_apply"]
    assert (code==0)==(fault=="pass")
    if fault=="entry":
        assert report["reason"]=="entry_speedup_insufficient"
        assert report["timing"]["retest"]["loads"]["function"]["median"]>1
    if fault=="pass":
        assert report["timing"]["retest"]["order_audit"]["total_pairs"]==40
        assert report["cleanup_verified"]
    if fault=="timer_cleanup":
        assert not report["cleanup_verified"]
    before=hashes(rig["path"])
    monkeypatch.setattr(supervisor,"ready",lambda:pytest.fail("unexpected probe"))
    assert review(rig)==0 and before==hashes(rig["path"])
    (rig["path"]/"report.html").write_bytes(b"changed")
    assert review(rig)==2


def test_unmeasured_feature_has_no_performance_claim(rig):
    rig["args"]=rig["args"][:-2]
    code,report=assess(rig)
    assert code==0 and report["decision"]=="functional_only"
    assert report["timing"] is None and not rig["sessions"] and len(rig["jobs"])==9
    assert review(rig)==0
    html=(rig["path"]/"report.html").read_text("utf8")
    assert "未测量" in html and "0.00×" not in html and "<script" not in html


@pytest.mark.parametrize("bad",["null","{}","duplicate","wrong_target","missing_guard","identical"])
def test_invalid_frozen_plan_stops_before_probe(rig,monkeypatch,bad):
    path=rig["args"][-1]
    obj=json.loads(path.read_bytes())
    if bad=="wrong_target": obj["target"]="catalog:inventory"
    if bad=="missing_guard": del obj["loads"]["sparse_queries"]
    if bad=="identical": obj["loads"]["report"]=obj["loads"]["sparse_queries"]
    data={"null":"null","{}":"{}","duplicate":'{"loads":{},"loads":{}}'}.get(bad,json.dumps(obj))
    path.write_text(data)
    monkeypatch.setattr(supervisor,"ready",lambda:pytest.fail("unexpected probe"))
    assert call("test-patch",*rig["args"],"--out",rig["path"])==2
    assert not rig["path"].exists()

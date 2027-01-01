"""End-to-end controller tests. Candidate strings are never run by the host."""
import json
import hashlib
import pytest

from evolab import cli
from evolab.generation import function_runner, function_oracles, generated_timing
from evolab.runner import docker
from test_generation import ready, transport
from test_general_repair import GOOD, BAD, MID, SAMPLE, sha
from test_open_generation import FIXTURES, fixture, read, write

FAST=GOOD.replace("+= 1","+= 1 + 0")
EXTRA=GOOD.replace("+= 1","+= (2 - 1)")


def run(*args):
    return cli.main(["pipeline",*map(str,args)])


def recording(tmp_path,steps):
    slots=[]
    for op,parent,text in steps:
        slots.append(dict(operation=op,parent_sha256=sha(parent) if parent else None,response={"source":text}))
    return write(tmp_path/"steps.json",dict(version=4,spec_sha256=SAMPLE["spec_sha256"],steps=slots))


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(docker.DockerRunner,"doctor",ready)
    calls=[]
    def exchange(worker,data):
        job=json.loads(data)
        calls.append((job["source"],len(job["inputs"])))
        rows=[]
        for x in job["inputs"]:
            value=function_oracles.expected("runs-v1",x["events"])
            if job["source"]==BAD or (job["source"]==MID and len(job["inputs"])==128):
                value=[]
            rows.append(dict(status="ok",mutated=False,value=value))
        return transport(container=f"test-{len(calls)}",stdout=json.dumps(dict(status="ok",rows=rows)))
    monkeypatch.setattr(docker,"_container",exchange)
    return calls


def test_chinese_review_then_two_samples_search_resume_and_recheck(tmp_path,fake,monkeypatch):
    folder=tmp_path/"job"
    rows=[("generate",None,BAD),("repair",BAD,GOOD),("generate",None,FAST),("search",GOOD,GOOD+"\n")]
    assert run("--requirement",fixture("runs")["requirement"],"--replay",recording(tmp_path,rows),
               "--auto-repair","--samples",2,"--search",1,"--out",folder)==0
    token=read(folder/"plan")["plan_sha256"]
    assert run("--resume",folder,"--confirm","0"*64)==2 and not fake
    assert run("--resume",folder,"--confirm",token,"--pause-after",2)==0
    assert not (folder/"index.json").exists()
    before=list(fake)
    assert run("--resume",folder)==0
    r=read(folder,"report.json")
    assert r["baseline"]==r["recommended"]=="n1"
    assert r["nodes"][-1]["reused"]=="n1" and r["nodes"][2]["parent_id"] is None
    assert r["ledger"]["spent"]==5 and r["timing"] is None
    assert r["nodes"][0]["review"]["finding"]["reproduced"]
    assert (folder/"baseline.py").read_bytes()==(folder/"solution.py").read_bytes()==GOOD.encode()
    assert "×" not in (folder/"report.md").read_text(encoding="utf8")
    assert fake[:len(before)]==before and len(fake)==len(before)+3
    assert (GOOD+"\n",128) not in fake and (FAST,128) not in fake
    assert cli.main(["generate","--recheck",str(folder),"--out",str(tmp_path/"again")])==0
    fake.clear()
    token=hashlib.sha256((folder/"index.json").read_bytes()).hexdigest()
    assert run("--resume",folder)==0
    assert run("--verify",folder,"--expect",token)==0 and not fake
    assert run("--verify",folder,"--expect","0"*64)==2
    (folder/"versions/n1.py").write_bytes(BAD.encode())
    assert run("--verify",folder,"--expect",token)==2 and not fake


def test_first_private_failure_is_terminal(tmp_path,fake):
    folder=tmp_path/"job"
    rows=[("generate",None,MID),("generate",None,GOOD),("search",GOOD,FAST)]
    assert run("--spec",FIXTURES/"runs.json","--replay",recording(tmp_path,rows),
               "--samples",2,"--search",1,"--optimize","--out",folder)==1
    r=read(folder,"report.json")
    assert r["stop"]=="holdout_failed" and not r["deliverable"]
    assert not (folder/"solution.py").exists() and (GOOD,128) not in fake
    assert r["timing"] is None and r["ledger"]["spent"]==3


def test_invalid_challenger_cannot_replace_frozen_version(tmp_path,fake,monkeypatch):
    monkeypatch.setattr(generated_timing,"compare",lambda *a,**kw:pytest.fail("timed invalid candidate"))
    folder=tmp_path/"job"
    rows=[("generate",None,GOOD),("search",GOOD,BAD)]
    assert run("--spec",FIXTURES/"runs.json","--replay",recording(tmp_path,rows),
               "--search",1,"--optimize","--out",folder)==0
    r=read(folder,"report.json")
    assert r["baseline"]==r["recommended"]=="n0" and r["timing"] is None


def test_budget_preserves_first_pass_and_replay_mismatch(tmp_path,fake):
    for label,units,reason in [("budget",2,"budget_exhausted"),("binding",3,"replay_miss")]:
        path=tmp_path/label
        rows=[("generate",None,GOOD),("search",BAD,FAST)]
        assert run("--spec",FIXTURES/"runs.json","--replay",recording(tmp_path,rows),
                   "--budget",units,"--search",1,"--out",path)==0
        r=read(path,"report.json")
        assert r["baseline"]==r["recommended"]=="n0" and r["stop"]==reason
        assert r["ledger"]["spent"]==units and len(r["nodes"])==1


def test_review_only_no_repair(tmp_path,fake):
    out=tmp_path/"review"
    assert run("--spec",FIXTURES/"runs.json","--replay",recording(tmp_path,[("generate",None,BAD)]),
               "--review","--out",out)==1
    r=read(out,"report.json")
    assert r["nodes"][0]["review"]["finding"]["case"]["status"]=="wrong_answer"
    assert not r["deliverable"] and len(fake)==2


def test_cancel_paused_and_reject_changed_input(tmp_path,fake):
    for mode in ("cancel","change"):
        out=tmp_path/mode
        assert run("--spec",FIXTURES/"runs.json","--replay",FIXTURES/"runs.replay.json",
                   "--pause-after",1,"--out",out)==0
        if mode=="cancel":
            assert run("--cancel",out)==0
        else:
            write(out/"run.json",{})
        assert run("--resume",out)==2 and not fake


def test_confirm_existing_draft_only(tmp_path,fake):
    plan=tmp_path/"plan"
    assert cli.main(["plan","--function-spec",str(FIXTURES/"runs.json"),"--out",str(plan)])==0
    token=read(plan)["plan_sha256"]
    out=tmp_path/"job"
    args=["--from-plan",plan,"--replay",FIXTURES/"runs.replay.json","--out",out]
    assert run(*args,"--confirm","a"*64)==2 and not out.exists()
    assert run(*args,"--confirm",token)==0 and read(out,"report.json")["plan_sha256"]==token


def test_model_timeout_retry_keeps_one_node(tmp_path,monkeypatch,fake):
    from evolab.generation.function_workflow import FunctionProvider
    model=tmp_path/"sim.gguf"
    model.write_bytes(b"GGUFsimulation")
    calls=[]
    def infer(self,request,call):
        calls.append(request)
        if len(calls)==1:
            raise TimeoutError
        return {"source":GOOD}
    monkeypatch.setattr(FunctionProvider,"_infer",infer)
    out=tmp_path/"run"
    assert run("--spec",FIXTURES/"runs.json","--local-model",model,"--out",out)==2
    assert run("--resume",out,"--local-model",model)==2
    assert run("--resume",out,"--local-model",model,"--retry")==0
    r=read(out,"report.json")
    assert r["ledger"]["spent"]==3 and len(r["nodes"])==1 and len(calls)==2
    assert r["ledger"]["attempts"][1]["status"]=="timeout"
    assert all("reference" not in c["spec"] and "private" not in str(c) for c in calls)


def test_resume_after_gate_interruption_reuses_only_completed_steps(tmp_path,monkeypatch,fake):
    out=tmp_path/"job"
    original=function_runner.verify
    def interrupt(*a,**kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(function_runner,"verify",interrupt)
    with pytest.raises(KeyboardInterrupt):
        run("--spec",FIXTURES/"runs.json","--replay",FIXTURES/"runs.replay.json","--out",out)
    monkeypatch.setattr(function_runner,"verify",original)
    assert run("--resume",out)==2
    assert run("--resume",out,"--retry")==0
    result=read(out,"report.json")
    assert len(result["nodes"])==1 and result["replays"]==1 and result["ledger"]["spent"]==2
    assert [r["status"] for r in result["ledger"]["attempts"] if r["stage"]=="development"]==["interrupted","done"]


def test_cancellation_stops_before_next_holdout(tmp_path,monkeypatch,fake):
    out=tmp_path/"job"
    current=docker._container
    def cancel(worker,data):
        result=current(worker,data)
        if len(fake)==2:
            assert run("--cancel",out)==0
        return result
    monkeypatch.setattr(docker,"_container",cancel)
    assert run("--spec",FIXTURES/"runs.json","--replay",FIXTURES/"runs.replay.json","--out",out)==2
    assert len(fake)==2 and all(count!=128 for _,count in fake)
    assert not (out/"solution.py").exists()


def test_timeout_attempt_counts_are_retained(tmp_path,monkeypatch,fake):
    from evolab.generation.function_workflow import FunctionProvider
    from evolab.generation.proposals import ProposalError
    model=tmp_path/"sim.gguf"
    model.write_bytes(b"GGUFsimulation")
    out=tmp_path/"job"
    calls=[]
    def infer(self,request,call):
        self.stats["requests"]+=1
        calls.append(request)
        if len(calls)==1:
            raise ProposalError("model_error") from TimeoutError()
        return {"source":GOOD}
    monkeypatch.setattr(FunctionProvider,"_infer",infer)
    assert run("--spec",FIXTURES/"runs.json","--local-model",model,"--out",out)==2
    assert run("--resume",out,"--retry","--local-model",model)==0
    r=read(out,"report.json")
    assert r["requests"]==2 and len(r["nodes"])==1
    assert r["ledger"]["attempts"][1]["usage_state"]=="unknown"


def test_winning_challenger_export_preserves_baseline(tmp_path,monkeypatch,fake):
    from test_generated_timing import phase
    def screen(*args,**kwargs):
        return dict(status="complete",session="development",cleanup_verified=True,readings={"a":[5]*4})
    def compare(spec,first,last,**kwargs):
        t=generated_timing
        r=t.empty(spec,first,last)
        loads=r["loads"]
        r.update(pilots=dict.fromkeys(loads,100),calibration=phase(t,"calibration",loads,{}),
                 retest=phase(t,"retest",loads,{"*":70}),gates=[dict(status="verified",deliverable=True)]*2)
        r["summary"]=t.decide(r)
        return r
    monkeypatch.setattr(generated_timing,"screen",screen)
    monkeypatch.setattr(generated_timing,"compare",compare)
    rows=[("generate",None,GOOD),("search",GOOD,FAST)]
    out=tmp_path/"win"
    assert run("--spec",FIXTURES/"runs.json","--replay",recording(tmp_path,rows),
               "--search",1,"--optimize","--out",out)==0
    report=read(out,"report.json")
    assert report["recommended"]=="n1" and report["baseline"]=="n0"
    assert (out/"baseline.py").read_bytes()==GOOD.encode()
    assert (out/"solution.py").read_bytes()==FAST.encode()
    assert (out/"changes.diff").stat().st_size>0


def test_interrupted_gate_may_reclaim_only_managed_marker(tmp_path,monkeypatch,fake):
    from evolab import benchmark
    monkeypatch.setattr(benchmark,"__file__",str(tmp_path/"src/evolab/benchmark.py"))
    out=tmp_path/"run"
    real=function_runner.verify
    def crash(*a,**k):
        raise KeyboardInterrupt
    monkeypatch.setattr(function_runner,"verify",crash)
    with pytest.raises(KeyboardInterrupt):
        run("--spec",FIXTURES/"runs.json","--replay",FIXTURES/"runs.replay.json","--out",out)
    lock=tmp_path/"runs/.timing-lock"
    lock.mkdir(parents=True)
    (lock/"managed-v1").touch()
    monkeypatch.setattr(function_runner,"verify",real)
    monkeypatch.setattr(docker.DockerRunner,"confirm_idle",lambda self:None)
    assert run("--resume",out,"--retry")==0
    assert not lock.exists()
    assert read(out,"report.json")["ledger"]["spent"]==2

"""Typed review and bounded repair. Simulated transport never interprets the source."""
import hashlib
import json
import pytest

from evolab import cli
from evolab.generation import function_oracles
from evolab.runner import docker
from test_generation import ready, transport
from test_open_generation import FIXTURES, read, write

SAMPLE=read(FIXTURES,"runs.replay.json")
GOOD=SAMPLE["response"]["source"]
BAD="def count_runs(events): return []"
MID="def count_runs(events): return [[0,1]]"
THIRD="def count_runs(events): return [[1,1]]"


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def steps(initial, proposals):
    rows=[]
    for src in proposals:
        rows.append(dict(operation="repair" if initial else "generate",
                         parent_sha256=sha(initial) if initial else None,response={"source":src}))
        initial=src
    return dict(version=3,spec_sha256=SAMPLE["spec_sha256"],steps=rows)


def invoke(tmp_path,monkeypatch,failures,proposals=(),command="repair",initial=BAD,modify=None,
           unstable=False,hidden=False,local=False,code=1):
    out=tmp_path/"out"
    path=tmp_path/"original.py"
    path.write_bytes(initial.encode())
    seen=[]
    monkeypatch.setattr(docker.DockerRunner,"doctor",ready)

    def reply(worker,payload):
        data=json.loads(payload)
        assert worker==docker.FUNCTION_WORKER
        assert (out/"function_manifest.json").is_file() and (out/"tests.json").is_file()
        tests=read(out,"tests.json")
        rows=[]
        seen.append(len(data["inputs"]))
        for x in data["inputs"]:
            correct=function_oracles.expected("runs-v1",x["events"])
            num=next((i for i,t in enumerate(tests,1) if t["inputs"]==x),0)
            wrong=num in failures.get(data["source"],[]) or (hidden and not num)
            if unstable and len(data["inputs"])==1:
                wrong=False
            rows.append(dict(status="ok",value=[[777779,1]] if wrong else correct,mutated=False))
        return transport(container=f"test-{len(seen)}",stdout=json.dumps(dict(status="ok",rows=rows)))

    monkeypatch.setattr(docker,"_container",reply)
    args=[command,"--spec",str(FIXTURES/"runs.json"),"--out",str(out)]
    args+=["--auto-repair"] if command=="generate" else ["--source",str(path)]
    if proposals:
        record=steps(None if command=="generate" else initial, proposals)
        if modify:
            modify(record)
        args+=["--replay",str(write(tmp_path/"replay.json",record))]
    if local:
        args+=["--local-model","sim.gguf"]
    assert cli.main(args)==code
    assert path.read_bytes()==initial.encode()
    result=read(out,"report.json")
    assert result["command"]==command and not result["optimization_eligible"]
    assert len(result["executions"])==len(seen)
    return result,seen


def test_review_only_reproduces_public_case(tmp_path,monkeypatch):
    r,seen=invoke(tmp_path,monkeypatch,{BAD:[2,3]},command="review")
    f,=r["findings"]
    assert f["reproduced"] and f["line_hint"]==1 and f["case"]["id"]==2
    assert seen[-1]==1 and r["repair_rounds"]==0 and r["provider"]["calls"]==[]
    assert not (tmp_path/"out"/"changes.diff").exists()


@pytest.mark.parametrize("cmd",["repair","generate"])
def test_successful_two_step_repair(tmp_path,monkeypatch,cmd):
    seq=([BAD] if cmd=="generate" else [])+[MID,GOOD]
    r,seen=invoke(tmp_path,monkeypatch,{BAD:[2,3],MID:[3]},seq,cmd,code=0)
    assert r["stop"]=="verified" and r["repair_rounds"]==2 and r["deliverable"]
    assert r["attempts"][1]["failed_cases"]==[3]
    assert r["candidate"]["parent"]==sha(MID) and r["provider"]["replays"]==len(seq)
    assert [c["parent_sha256"] for c in r["provider"]["calls"]][-2:]==[sha(BAD),sha(MID)]
    assert seen[-1]==128 and seen.count(128)==1 and seen.count(1)==2
    assert (tmp_path/"out"/"changes.diff").is_file()
    for i,src in enumerate([BAD,MID,GOOD]):
        assert (tmp_path/"out"/f"v{i}.py").read_bytes()==src.encode()


@pytest.mark.parametrize("why,proposals,failures",[
    ("no_progress",[MID,GOOD],{BAD:[1],MID:[1]}),
    ("regression",[MID,GOOD],{BAD:[1,2],MID:[3]}),
    ("duplicate",[BAD+"\n",GOOD],{BAD:[1]}),
    ("budget_exhausted",[MID,THIRD],{BAD:[1,2,3],MID:[2,3],THIRD:[3]}),
    ("invalid_source",["def wrong(x):return x",GOOD],{BAD:[1]}),
    ("provider_required",[],{BAD:[3]}),
    ("replay_miss",[MID],{BAD:[1,3],MID:[3]}),
])
def test_stop_rules(tmp_path,monkeypatch,why,proposals,failures):
    r,seen=invoke(tmp_path,monkeypatch,failures,proposals)
    assert r["stop"]==why and not r["deliverable"] and 128 not in seen
    assert r["repair_rounds"]<=2 and r["provider"]["replays"]<=2
    if why=="regression":
        assert r["regressions"]==[3] and r["repair_rounds"]==1


@pytest.mark.parametrize("fault",["parent","operation","spec","response","version","extra"])
def test_faults_do_not_execute_new_code(tmp_path,monkeypatch,fault):
    def alter(r):
        step=r["steps"][0]
        if fault=="parent":
            step["parent_sha256"]="0"*64
        elif fault=="operation":
            step["operation"]="generate"
        elif fault=="spec":
            r["spec_sha256"]="0"*64
        elif fault=="response":
            step["response"]["tests"]=[]
        elif fault=="extra":
            r["claim"]="verified"
        else:
            r["version"]=2
    r,seen=invoke(tmp_path,monkeypatch,{BAD:[2]},[GOOD],modify=alter)
    assert r["stop"]==("invalid_response" if fault=="response" else "replay_miss")
    assert len(seen)==2 and r["repair_rounds"]==0


@pytest.mark.parametrize("reason",["holdout_failed","not_reproduced","already_correct"])
def test_no_model_on_hidden_failure_correct_or_flaky(tmp_path,monkeypatch,reason):
    r,seen=invoke(tmp_path,monkeypatch,{BAD:[2]} if reason=="not_reproduced" else {},
                  unstable=reason=="not_reproduced",hidden=reason=="holdout_failed",
                  local=True,code=0 if reason=="already_correct" else 1)
    assert r["stop"]==reason and not r["provider"]["calls"]
    assert not r["findings"] and r["repair_rounds"]==0
    if reason=="holdout_failed":
        assert "777779" not in str(r) and len(seen)==2


def test_only_reproduced_public_data_in_repair_message(tmp_path,monkeypatch):
    from evolab.generation.function_workflow import FunctionProvider
    requests=[]
    def infer(self,request,call):
        requests.append(request)
        assert "private" not in str(request) and "reference" not in str(request)
        assert "holdout" not in str(request) and "public_failure" in request
        assert request["source"]==BAD and call["action"]=="repair"
        return {"source":GOOD}
    monkeypatch.setattr(FunctionProvider,"_infer",infer)
    r,seen=invoke(tmp_path,monkeypatch,{BAD:[2]},local=True,code=0)
    assert len(requests)==1 and r["repair_rounds"]==1


@pytest.mark.parametrize("ref,source,line",[
    ("runs-v1",GOOD.replace("+= 1","+= 2"),5),
    ("runs-v1",GOOD.replace("in events:","in sorted(events):"),3),
    ("closed-intervals-v1",read(FIXTURES,"intervals.replay.json")["response"]["source"].replace("lo <=","lo <"),4),
    ("closed-intervals-v1",read(FIXTURES,"intervals.replay.json")["response"]["source"].replace("sorted(pair)","pair"),3),
])
def test_location_points_at_suspicious_expression(ref,source,line):
    from evolab.generation.function_repair import _hint
    assert _hint(source,"wrong_answer",ref)==line


def test_ambiguous_model_call_never_swaps_provider(tmp_path,monkeypatch):
    from evolab.generation.function_workflow import FunctionProvider
    from evolab.generation.proposals import ProposalError
    def fail(self,request,call):
        raise ProposalError("model_error")
    monkeypatch.setattr(FunctionProvider,"_infer",fail)
    r,seen=invoke(tmp_path,monkeypatch,{BAD:[2]},local=True)
    assert r["stop"]=="model_error" and not r["repair_rounds"] and len(seen)==2

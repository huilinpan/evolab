"""The search load is never the final comparison or a substitute for correctness."""
import copy
import pytest

from evolab.contracts import digest
from evolab.generation.function_spec import parse
from evolab.runner.session import Rejected, Session
from test_general_repair import GOOD, BAD
from test_open_generation import fixture
from test_function_spec import custom


@pytest.fixture
def timing():
    from evolab.generation import generated_timing
    return generated_timing


@pytest.mark.parametrize("name",["runs","unique","intervals"])
def test_frozen_distinct_workloads(timing,name):
    spec=parse(fixture(name))
    dev=timing.groups(spec,"development")
    final=timing.groups(spec,"final")
    assert "small_guard" in final and len(final)>=3
    assert dev==timing.groups(spec,"development") and final==timing.groups(spec,"final")
    assert all(0<len(rows)<=16 for rows in final.values())
    def hashes(groups):
        return {digest(c.inputs) for rows in groups.values() for c in rows}
    assert hashes(dev).isdisjoint(hashes(final))


def test_no_workload_no_execution(timing,monkeypatch):
    monkeypatch.setattr(timing.function_runner,"verify",lambda *a:pytest.fail("no judge available"))
    assert not timing.groups(parse(custom()),"final")
    record=timing.compare(parse(custom()),GOOD,BAD)
    assert record["summary"]["reason"]=="no_workload"
    assert record["summary"]["winner"]=="incumbent" and not record["retest"]


@pytest.mark.parametrize("source",[GOOD, "# duplicate\n"+GOOD,"def bad(a): return a"])
def test_duplicate_invalid_never_timed(timing,source,monkeypatch):
    monkeypatch.setattr(timing.function_runner,"verify",lambda *a:pytest.fail("unnecessary retest"))
    result=timing.compare(parse(fixture("runs")),GOOD,source)
    assert result["summary"]["winner"]=="incumbent" and not result["calibration"]


@pytest.mark.parametrize("status",["wrong_answer","cleanup_failed","runtime_error","examples_passed","timeout"])
def test_correctness_required(timing,status,monkeypatch):
    monkeypatch.setattr(timing.function_runner,"verify",lambda *a:dict(status=status,deliverable=False))
    record=timing.compare(parse(fixture("runs")),GOOD,BAD)
    assert record["summary"]["winner"]=="incumbent" and not record["calibration"]


def phase(timing,phase,loads,values,offset=0):
    from evolab.evaluator import paired
    p=timing.PROTOCOL
    pilots=dict.fromkeys(loads,100)
    warmups={name:[dict(order=paired.head_to_head_order(i), incumbent_ns=100,challenger_ns=100)
                    for i in range(p["warmups"])] for name in loads}
    raw=[dict(pair=i,load=k,order=paired.head_to_head_order(i),incumbent_ns=100,
              challenger_ns=values.get(k,values.get("*",100))+(offset if i%2 else 0))
         for k in loads for i in range(p["pairs"][phase])]
    return dict(state="complete",raw=raw,warmups=warmups,cleanup_verified=[True,True],
                sessions=[phase+"1",phase+"2"],samples=paired.paired_trace(phase,loads,p,pilots,warmups,raw))


@pytest.mark.parametrize("cal,ret,offset,reason",[
    ({"*":70},{"*":50},0,"calibration_noise_exceeded"),
    ({},{"*":50},80,"retest_noise_exceeded"),
    ({},{"*":50,"small_guard":120},0,"small_input_regression"),
    ({},{"*":100},0,"below_practical_threshold"),
    ({},{"*":50},0,"reliable_speedup"),
])
def test_pair_verdict_and_offline_audit(timing,cal,ret,offset,reason):
    spec=parse(fixture("runs"))
    record=timing.empty(spec,GOOD,BAD)
    loads=record["loads"]
    record.update(pilots=dict.fromkeys(loads,100),calibration=phase(timing,"calibration",loads,cal),
                  retest=phase(timing,"retest",loads,ret,offset),
                  gates=[dict(status="verified",deliverable=True)]*2)
    verdict=timing.decide(record)
    assert verdict["reason"]==reason and (verdict["winner"]=="challenger")== (reason=="reliable_speedup")
    record["summary"]=verdict
    timing.audit(spec,GOOD,BAD,record)
    for field in ("order","cleanup","identity","protocol","digest","ns","summary"):
        changed=copy.deepcopy(record)
        r=changed["retest"]
        if field=="order": r["raw"][0]["order"].reverse()
        if field=="cleanup": r["cleanup_verified"][1]=False
        if field=="identity": changed["sources"][0]="0"*64
        if field=="protocol": changed["protocol"]["min_geomean"]=0.9
        if field=="digest": changed["loads"]["small_guard"]="0"*64
        if field=="ns": r["samples"][-1]["ns"]+=1
        if field=="summary": changed["summary"]["reason"]="anything"
        with pytest.raises(ValueError):
            timing.audit(spec,GOOD,BAD,changed)


@pytest.mark.parametrize("invalid",["type","mutated","incorrect","duration","extra"])
def test_worker_replies_are_checked_outside_timer(timing,invalid):
    s=Session.__new__(Session)
    s.task=parse(fixture("runs"))
    case=s.task.examples[0]
    reply=dict(status="ok",rows=[dict(status="ok",value=case.expected,mutated=False)],ns=1324)
    s.request=lambda req:(reply,999)
    s._check_open=lambda:None
    assert s.measure([case])==1324
    if invalid=="type": reply["rows"][0]["value"]=[[True,2]]
    if invalid=="mutated": reply["rows"][0]["mutated"]=True
    if invalid=="incorrect": reply["rows"][0]["value"]=[]
    if invalid=="duration": reply["ns"]=True
    if invalid=="extra": reply["expected"]=[]
    with pytest.raises(Rejected):
        s.measure([case])


def test_wrong_answer_during_screen_is_not_an_infrastructure_error(timing,monkeypatch):
    from contextlib import contextmanager
    class Side:
        name="closed_session"
        def measure(self,rows):
            raise Rejected("wrong_answer")
    @contextmanager
    def fake(*a,**kw):
        yield Side()
    monkeypatch.setattr(timing,"session",fake)
    monkeypatch.setattr(timing,"_probe",lambda:{})
    record=timing.screen(parse(fixture("runs")),BAD)
    assert record["status"]=="screen_rejected" and record["reason"]=="wrong_answer"
    assert record["cleanup_verified"] is True

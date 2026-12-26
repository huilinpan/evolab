"""Small, differently sized observations for v2. No model, engine or ledger."""
from copy import deepcopy

import pytest

from evolab.agent import comparison_prefix as prefix, comparison_report as report


def clock(ns):
    return {"kind":"clock", "value":[ns,False]}


def record():
    events = [dict(kind="timing"), clock(10), clock(10), clock(11), clock(12),
              dict(kind="model"), clock(17), clock(20), clock(23), clock(24),
              clock(25), dict(kind="model"), clock(30), clock(32)]
    runs = [dict(steps=[dict(model_event=5, started_ns=12, ended_ns=17)],
                 elapsed_ns=10,decision="keep_baseline",stop="proposal_limit"),
            dict(steps=[dict(model_event=11, started_ns=25, ended_ns=30)],
                 elapsed_ns=9,decision="keep_baseline",stop="proposal_limit")]
    return dict(result=dict(control={"event":0},setup_ns=10,elapsed_ns=32,runs=runs),
                events=events)


def test_handoff_and_late_budget_check():
    sample = record()
    assert prefix.windows(sample) == [(10,20),(20,32)]
    assert prefix.windows({"events":[],"result":{"runs":[]}}) == []


@pytest.mark.parametrize("empty_first",[False,True])
def test_no_request_routes_still_have_windows(empty_first):
    sample = record()
    runs = sample["result"]["runs"]
    if empty_first:
        sample["events"][4:8] = []
        sample["events"][3] = clock(20)
        runs[0].update(steps=[],stop="token_limit")
        runs[1]["steps"][0]["model_event"] -= 4
    else:
        sample["events"][9:] = [clock(32)]
        runs[0]["nodes"] = []
        runs[1].update(steps=[],stop="cancelled",decision="inconclusive")
    assert prefix.windows(sample) == [(10,20),(20,32)]


@pytest.mark.parametrize("index,value",[(1,9),(2,12),(3,13),(4,-1),(7,False),(8,19),(13,33)])
def test_clock_discontinuity(index,value):
    sample = record()
    sample["events"][index] = clock(value)
    with pytest.raises(ValueError):
        prefix.windows(sample)


def test_bad_order_and_missing_clock():
    sample = record()
    sample["result"]["runs"][0]["steps"][0]["ended_ns"]=21
    with pytest.raises(ValueError):
        prefix.windows(sample)
    sample = record()
    sample["events"][8]["kind"]="timing"
    with pytest.raises(ValueError):
        prefix.windows(sample)


def invalid_route(strategy):
    events = [dict(value=dict(usage=dict(input_tokens=10,output_tokens=5)))] * 2
    steps = [dict(turn=i+1, model_event=i, node=None, outcome="invalid_source",
                  request=dict(context=dict(legal_parents=["n0"])),request_hash="h",
                  used=dict(tokens=15*(i+1)),best_before="n0",best_after="n0",ended_ns=105+i)
             for i in range(2)]
    route = dict(strategy=strategy, selected="n0",steps=steps,stop="proposal_limit",
                 decision="keep_baseline",used=steps[-1]["used"],elapsed_ns=4,
                 nodes=[dict(id="n0",parent_id=None,feedback={})])
    return route,dict(events=events,result=dict(setup_ns=20))


def metrics(strategy):
    route, rec = invalid_route(strategy)
    slot = dict(strategy=strategy,status="keep_baseline",selected="n0",dispatch_ids=["x","y"])
    plan = dict(token_checkpoints=[1,15],time_seconds=[1],input_micro_cny=2,output_micro_cny=8)
    return report._metrics(route,rec,slot,plan,(100,107))


def test_metrics_same_origin_and_feedback_scope():
    b,c,d = map(metrics,"BCD")
    assert d["elapsed_ns"] == 27 and d["curve"][-1]["elapsed_ns"] == 26
    assert d["curve"][0]["seconds"] == 25e-9
    assert d["errors"] == 2 and d["repair_opportunities"] is d["next_gate_passes"] is None
    assert b["repair_opportunities"] == c["repair_opportunities"] == 1
    stats = prefix.repairs([b,c,d])
    assert stats["D"] == dict(errors=2,routes=1,opportunities=None,next_gate_passes=None)
    assert stats["C"]["next_gate_passes"] == 0


def test_empty_keep_and_invalid_dispatch():
    route, rec = invalid_route("B")
    route.update(steps=[],elapsed_ns=1)
    plan = dict(token_checkpoints=[10],time_seconds=[1])
    row = report._metrics(route,rec,dict(dispatch_ids=[],selected="n0",strategy="B"),plan,(5,9))
    assert row["elapsed_ns"] == 24 and row["curve"] == []
    with pytest.raises(ValueError):
        report._metrics(route,rec,dict(dispatch_ids=["x"]),plan,(5,9))


def test_early_stop_missing_blocked_and_unknown_cost():
    a = metrics("B")
    b = deepcopy(a)
    b["curve"][1].update(best="n1")
    b["selected"]="n1"
    missing={"status":"not_started"}
    c = deepcopy(a)
    c.update(selected=None,status="inconclusive")
    c["curve"][1].update(upper_micro_cny=None,tokens=None)
    rows=[a,b,missing,c]
    first,last = prefix.totals(rows,[1,9])
    assert first == dict(limit=1,requests=3,tokens=45,upper_micro_cny=180,unknown_routes=0,
                         comparable=2,same=1)
    assert (last["requests"],last["comparable"],last["same"]) == (6,2,2)
    assert last["tokens"] is last["upper_micro_cny"] is None
    assert prefix.totals([missing],[1])[0]["comparable"]==0
    b["selected"]="n0"
    other = prefix.totals(rows,[1])[0]
    assert other.pop("same")==2
    first.pop("same")
    assert other==first


def test_diff_only_for_seen_nodes_and_no_future_choice():
    nodes = dict(n0=dict(source="old"),n1=dict(source="new",sha256="abc"))
    visible = {"n0":nodes["n0"]}
    card = dict(available=["n0"],prior_best="n0",node="n1",parent="n0",best="n1",
                input_tokens=None,outcome="qualified_local")
    with pytest.raises(ValueError):
        prefix.explain(dict(card,available=["n0","n2"]),{"best_before":"n0"},nodes,visible,"n0",{})
    prefix.explain(card,{"best_before":"n0"},nodes,visible,"n0",{})
    assert "-old\n+new" in card["diff"]
    with pytest.raises(ValueError):
        prefix.explain(dict(card,node=None,best="n2"),{"best_before":"n1"},nodes,visible,"n1",{})

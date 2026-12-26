"""E11 uses the same simulated evaluator as A/B. No candidate execution here."""
import json
from copy import deepcopy

import pytest

from evolab import benchmark, cli
from evolab.agent.archive import render, save
from evolab.agent.branch import options
from evolab.agent.model import FIRST, REPAIR, REVISION, DemoAdapter, RecordedAdapter, Response, Usage
from evolab.agent.search import Budget, reconstruct
from evolab.benchmarks.fixtures import BASELINE
from test_search import Script, proposal, rig


def choice(parent, source, idea):
    return dict(proposal(parent, source), hypothesis=idea, parent_reason="visible example")


END = dict(action="finish", node_id="n0", reason="done", risk="local")


def test_abc_counterexample_and_branch_replay(rig, tmp_path, monkeypatch, capsys):
    x = rig.run(strategy="ABC")
    a, b, c = x["result"]["runs"]
    assert [run["selected"] for run in (a, b, c)] == ["n0", "n2", "n2"]
    assert b["limits"] == c["limits"]
    assert b["steps"][1]["request"]["context"]["legal_parents"] == ["n1"]
    assert [n["parent_id"] for n in c["nodes"]] == [None, "n0", "n0", "n1"]
    assert c["branch"] == dict(branched=True, departures=["n2", "n3"], repairs=["n3"])
    contexts = [s["request"]["context"] for s in c["steps"]]
    assert [(r["round"], r["slot"]) for r in contexts] == [(1,1),(1,2),(2,1),(2,2)]
    assert [r["legal_parents"] for r in contexts] == [
        ["n0"], ["n0"], ["n0", "n2", "n1"], ["n0", "n2"]]
    assert contexts[0]["feedback"] == {"status": "baseline"}
    assert contexts[1]["feedback"] == b["steps"][1]["request"]["context"]["feedback"]
    assert contexts[2]["parents"][2]["feedback"]["example"]["id"] == "repeated_user"
    assert contexts[2]["parents"][1]["source"] == REVISION
    assert contexts[2]["parents"][2]["source"] == FIRST
    assert "timing" not in c["nodes"][1] and rig.gates[-1].source == REPAIR
    assert c["used"]["requests"] == 4 and c["used"]["proposals"] == 3
    assert all(k not in str(contexts) for k in ("seed-", "stderr", "container", "warmups"))
    assert "├─ n1" in render(x) and "│  └─ n3" in render(x)
    save(x, tmp_path)

    def forbid(*args):
        pytest.fail("replay dispatched work")
    monkeypatch.setattr(benchmark, "exclusive", forbid)
    monkeypatch.setattr(benchmark.DockerRunner, "doctor", forbid)
    monkeypatch.setattr(DemoAdapter, "complete", forbid)
    assert cli.main(["search","--runs-dir",str(tmp_path),"--replay","latest"]) == 0
    assert capsys.readouterr().out == render(x)


def test_recompute_choices_and_recorded_requests(rig):
    x = rig.run(strategy="C")
    replies = {e["key"]: e["value"] for e in x["events"] if e["kind"] == "model"}
    adapter = RecordedAdapter(x["config"]["model"], replies)
    c, = rig.run(strategy="C", adapter=adapter)["result"]["runs"]
    assert c["branch"]["repairs"] == ["n3"] and c["selected"] == "n2"
    for path, value in [
        (("nodes", 3, "parent_id"), "n2"), (("steps", 2, "action", "parent_reason"), "changed"),
        (("branch", "branched"), False), (("steps", 2, "request", "context", "parents", 2,
                                         "feedback", "status"), "eligible")]:
        copy = deepcopy(x)
        dest = copy["result"]["runs"][0]
        for k in path[:-1]:
            dest = dest[k]
        dest[path[-1]] = value
        with pytest.raises(ValueError):
            reconstruct(copy)


def test_one_repair_even_when_duplicate_and_invalid_parent_costs(rig):
    script = Script(choice("n0", FIRST, "one"), choice("n0", REVISION, "two"),
                    choice("n1", BASELINE, "reuse"), choice("n1", REPAIR, "again"), END)
    c, = rig.run(strategy="C", adapter=script)["result"]["runs"]
    assert [s["outcome"] for s in c["steps"]] == [
        "wrong_answer", "qualified_local", "duplicate", "invalid_parent", "finish"]
    assert c["selected"] == "n2" and c["used"]["proposals"] == 4
    assert len(rig.gates) == 4 and not c["branch"]["repairs"]


@pytest.mark.parametrize("bad,code", [
    (choice("n1", REVISION, "fix"), "invalid_parent"),
    (choice("n6", REVISION, "late"), "invalid_parent"),
    (choice("n0", REVISION, " Same   IDEA "), "repeated_hypothesis"),
    (proposal("n0"), "invalid_action"),
    (dict(choice("n0", REVISION, "new"), parent_reason=" "), "invalid_action"),
])
def test_opening_pair_policy(rig, bad, code):
    script = Script(choice("n0", FIRST, "same idea"), bad, END)
    c, = rig.run(strategy="C", adapter=script)["result"]["runs"]
    assert c["steps"][1]["outcome"] == code and c["used"]["proposals"] == 2
    assert not c["branch"]["branched"] and len(rig.gates) == 3


def test_pruned_parent_and_duplicate_do_not_create_branches(rig):
    script = Script(choice("n0", BASELINE, "one"), choice("n0", FIRST, "two"),
                    choice("n1", REVISION, "pruned"), END)
    c, = rig.run(strategy="C", adapter=script)["result"]["runs"]
    assert c["steps"][2]["outcome"] == "invalid_parent"
    assert not c["branch"]["branched"] and len(rig.gates) == 3


def test_pool_prunes_older_failure_and_breaks_close_scores_by_worst_then_diff():
    def node(i, score=None, worst=1, source="a"):
        feedback = dict(status="wrong_answer") if not score else dict(
            status="qualified_local", G=score, worst=worst)
        return dict(id=f"n{i}", feedback=feedback, parent_id="n0", hypothesis="h", source=source)
    nodes = [node(0), node(1, 1.503, 1.1), node(2), node(3, 1.502, 1.2, "b\nc"), node(4)]
    assert options(nodes)["legal_parents"] == ["n0","n3","n4"]
    nodes.append(node(5, 1.502, 1.2, "d"))
    assert options(nodes)["legal_parents"] == ["n0","n5","n4"]


@pytest.mark.parametrize("strategy", ["B","C"])
@pytest.mark.parametrize("reason", ["length","stop"])
def test_recognizable_proposal_accounting(rig, strategy, reason):
    action = choice("n6", FIRST, "invalid parent") if strategy == "C" else proposal("n6")
    response = Response(text=json.dumps(action), usage=Usage(input_tokens=20, output_tokens=100),
                        finish_reason=reason, error=None)
    valid = choice("n0", FIRST, "valid") if strategy == "C" else proposal("n0", FIRST)
    s, = rig.run(strategy=strategy, adapter=Script(response, valid),
                 budget=Budget(proposals=1))["result"]["runs"]
    assert s["used"]["proposals"] == 1 and s["stop"] == "proposal_limit"
    assert s["steps"][0]["used"]["tokens"] == 120
    assert s["used"]["requests"] == (2 if reason=="length" else 1)
    assert len(rig.gates) == (3 if reason=="length" else 2)


def test_c_six_proposals_never_dispatch_seventh(rig):
    script = Script(*(choice("n0", BASELINE, str(i)) for i in range(6)), END)
    c, = rig.run(strategy="C", adapter=script)["result"]["runs"]
    assert len(script.requests) == c["used"]["proposals"] == 6
    assert c["stop"] == "proposal_limit" and len(rig.gates) == 2


def test_cancellation_stops_branch_search(rig):
    rig.interrupt = True
    x = rig.run(strategy="C")
    c, = x["result"]["runs"]
    assert c["stop"] == "cancelled" and c["selected"] is None
    timing = c["nodes"][-1]["timing"]
    trial, = x["events"][timing["event"]]["value"]
    # Rig cancels on the first test-side warmup, after both sides have replied.
    assert c["used"]["requests"] == 2 and timing["prefixes"] == [2]
    assert [s["step"][:2] for s in trial["samples"]] == [["base", "warmup"], ["test", "warmup"]]
    assert trial["failure"]["kind"] == "control" and trial["cleanup_verified"] == [True, True]


def test_calibration_stops_all_strategies(rig):
    rig.noisy = True
    result = rig.run(strategy="BC")["result"]
    assert result["stop"] == "noise_stop" and not result["runs"]

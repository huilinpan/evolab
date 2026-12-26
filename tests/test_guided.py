"""Prefix-only decisions. All candidate execution is simulated."""
from copy import deepcopy
from itertools import count

import pytest

from evolab import cli
from evolab.agent.archive import render, save
from evolab.agent.evaluation import Journal
from evolab.agent.model import FIRST, REPAIR, REVISION
from evolab.agent.policy import GUIDED
from evolab.agent.search import Budget, reconstruct, run
from evolab.agent.storage import Recorder, database, recover
from test_branch import choice, END
from test_search import rig, Script, proposal


@pytest.mark.parametrize("kind", ["invalid_parent","invalid_source","repeated_hypothesis"])
def test_correction_before_next_request_and_read_only_replay(rig, tmp_path, kind):
    first = choice("n0", FIRST, "use a set")
    bad = {
        "invalid_parent": choice("n6", REVISION, "private-diagnostic"),
        "invalid_source": choice("n0", "import private_diagnostic", "private-diagnostic"),
        "repeated_hypothesis": choice("n0", REVISION, "USE   A SET"),
    }[kind]
    agent = Script(first, bad, choice("n0", REVISION, "latest index"), END)
    with database(tmp_path/"history.sqlite3") as db:
        io = Journal(clock=count(0,10**9).__next__, recorder=Recorder(db))
        record = run(strategy="C", policy="guided-v1", adapter=agent, runner=rig, journal=io)
        assert recover(db, record["config"]["id"]) == record
    assert record["schema"] == 4
    route, = record["result"]["runs"]
    step = route["steps"][1]
    after = agent.requests[2].context
    fb = after["feedback"]
    assert fb == step["feedback"] and fb["status"] == kind and "hint" in fb
    assert after["remaining"]["proposals"] == 4 and after["remaining"]["requests"] == 8
    assert after["slot"] == 2 and after["legal_parents"] == ["n0"]
    assert step["used"]["requests"] == step["used"]["proposals"] == 2
    assert "private" not in str(after)
    if kind == "invalid_parent":
        assert fb["legal_parents"] == ["n0"]
    elif kind == "invalid_source":
        assert fb["contract"] == after["contract"] and "imports" in fb["hint"]
    else:
        assert fb["previous_parent"]=="n0" and fb["previous_idea"]=="use a set"
    assert route["selected"]=="n2" and len(route["nodes"])==3
    assert agent.requests[3].context["parent_options"][-1]["reason"]=="public_counterexample"
    assert fb["hint"] in render(record)
    save(record,tmp_path)
    args=["search","--replay","latest","--runs-dir",str(tmp_path),"--policy"]
    assert cli.main(args+["guided-v1"])==0
    assert cli.main(args+["legacy"])==2
    for edit in ("unknown","legacy"):
        changed=deepcopy(record)
        changed["config"]["policy"]=edit
        with pytest.raises(ValueError):
            reconstruct(changed)
    changed=deepcopy(record)
    changed["result"]["runs"][0]["steps"][1]["feedback"]["hint"]="different"
    with pytest.raises(ValueError):
        reconstruct(changed)


def test_strict_limits_even_on_corrections(rig):
    a=Script(proposal("n5"),proposal("n5"),proposal("n0"))
    r,=rig.run(strategy="B",adapter=a,policy="guided-v1")["result"]["runs"]
    assert r["stop"]=="consecutive_invalid" and len(a.requests)==2 and r["selected"]=="n0"
    b=Script(proposal("n5"),proposal("n0"))
    r,=rig.run(strategy="B",adapter=b,policy="guided-v1",budget=Budget(requests=1))["result"]["runs"]
    assert r["stop"]=="request_limit" and len(b.requests)==1


def test_alternative_and_duplicate_handling(rig):
    a=Script(choice("n0",REVISION,"A"),choice("n0",REPAIR,"B"),END)
    r,=rig.run(strategy="C",adapter=a,policy="guided-v1")["result"]["runs"]
    assert r["branch"]["branched"] and a.requests[-1].context["parent_options"][-1]["reason"]=="different_ast"
    prior=deepcopy(r["nodes"])
    assert GUIDED.options(prior)==GUIDED.options(r["nodes"])
    assert prior==r["nodes"]
    a=Script(proposal("n0",FIRST),proposal("n1",FIRST),proposal("n2",FIRST+"\n"),
             proposal("n3",REVISION),END)
    r,=rig.run(strategy="B",adapter=a,policy="guided-v1")["result"]["runs"]
    assert r["nodes"][2]["reused"]=="n1" and "gate" not in r["nodes"][2]
    assert r["nodes"][3]["ast_like"]=="n1" and "gate" in r["nodes"][3]
    assert r["nodes"][4]["gate"]["status"]=="eligible"
    assert "gate" in r["nodes"][1] and "timing" not in r["nodes"][1]


def test_one_operator_change_still_gets_independent_gate(rig):
    bad = REVISION.replace("<=", "<", 1)
    assert bad != REVISION
    a=Script(proposal("n0",bad),proposal("n1",REVISION),END)
    r,=rig.run(strategy="B",adapter=a,policy="guided-v1")["result"]["runs"]
    assert all("gate" in node and "reused" not in node for node in r["nodes"][1:])
    assert r["nodes"][1]["ast_hash"]!=r["nodes"][2]["ast_hash"]

"""No real provider, host ledger or Docker. Reconstruct public projections before serialization."""
from copy import deepcopy
import json

import pytest

from evolab.agent import deepseek as ds, projection
from evolab.agent.model import FIRST, Request
from evolab.agent.public_context import Feedback, _feedback
from evolab.agent.search import Budget
from test_branch import END, choice
from test_search import Script, proposal, rig


@pytest.mark.parametrize("actual,index,valid",[
    ([],0,True),([1,2],2,True),([1,4],1,True),([1,2,3,4],3,True),([1,2,9],2,True),
    ([1,2,3],3,False),([1,2],3,False),([4,5,6],1,False),([4],999,False),([True],0,False),
    ([1,2,3,4,5],3,False),([8],False,False)])
def test_exact_first_mismatch(actual,index,valid):
    case=dict(id="public",expected=[1,2,3])
    item=Feedback(status="wrong_answer",example=dict(case,actual=actual,index=index))
    if valid:
        _feedback(item,[case])
    else:
        with pytest.raises(ValueError):
            _feedback(item,[case])


@pytest.mark.parametrize("parent",["n6","n7","n99","nonexistent",123,None])
def test_parent_format_does_not_change_classification_or_budget(parent, rig):
    agent = Script(choice(parent,FIRST,"private-diagnostic"),END)
    record = rig.run(strategy="C",policy="guided-v2",adapter=agent)
    route, = record["result"]["runs"]
    next_req = agent.requests[1]
    fb = next_req.context["feedback"]
    assert fb["legal_parents"] == ["n0"] and "parent_id" in fb["hint"]
    assert route["steps"][0]["outcome"] == fb["status"] == (
        "invalid_parent" if parent=="n6" else "invalid_action")
    assert next_req.context["remaining"]["requests"]==9 and next_req.context["remaining"]["proposals"]==5
    preview = projection.preview(next_req, record["config"], record["events"][:route["steps"][1]["model_event"]])
    assert preview["dispatch_enabled"] is False and "private-diagnostic" not in str(preview)
    assert json.loads(preview["messages"][1]["content"])["context"]["feedback"]==fb
    with pytest.raises(ValueError):
        ds.payload(next_req)


def test_guided_first_step_last_budget_and_previous_schema(rig):
    bad = choice("n99", FIRST, "unused")
    for policy in ["guided-v1","guided-v2"]:
        agent = Script(bad,END)
        route, = rig.run(strategy="C",policy=policy,adapter=agent,budget=Budget(proposals=1))["result"]["runs"]
        assert len(agent.requests)==1 and route["stop"]=="proposal_limit"
        assert ("legal_parents" in route["steps"][0]["feedback"]) == (policy=="guided-v2")


def test_preview_rejects_edited_projection_even_with_consistent_index(rig):
    record = rig.run(strategy="B",policy="guided-v2",adapter=Script(proposal("n0",FIRST), END))
    step = record["result"]["runs"][0]["steps"][1]
    cfg, prefix = record["config"], record["events"][:step["model_event"]]
    req = Request.model_validate(step["request"])
    original = deepcopy(req)
    assert projection.preview(req,cfg,prefix)["request_sha256"]==req.key
    assert req==original
    for path,value in [(("parent","source"),"other"),(("memory","recent",0,"idea"),"other"),
                       (("memory","recent",0,"risk"),"other"),(("feedback","example","index"),999),
                       (("feedback","example","actual"),[55555])]:
        bad = deepcopy(req)
        obj=bad.context
        for field in path[:-1]:
            obj=obj[field]
        obj[path[-1]]=value
        with pytest.raises(ValueError):
            projection.preview(bad,cfg,prefix)
    for invalid in [prefix[:-1], prefix+[record["events"][step["model_event"]]]]:
        with pytest.raises(ValueError):
            projection.preview(req,cfg,invalid)
    with pytest.raises(ValueError):
        projection.preview(req,dict(cfg,baseline=FIRST),prefix)


def test_offline_payload_requires_matching_prefix(provider_prefix):
    req,cfg,prefix=provider_prefix
    assert ds.payload(req,config=cfg,events=prefix)==ds.payload(req)
    assert not hasattr(ds, "post")
    assert not hasattr(ds, "Ledger")
    req.context["parent"]["source"]="other"
    with pytest.raises(ValueError):
        ds.payload(req,config=cfg,events=prefix)

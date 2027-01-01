"""EV-P07. Simulate the transport, never load the worker or submitted source on the host."""
import json

import pytest

from evolab.generation.function_spec import parse
from evolab.runner import docker
from test_function_spec import custom
from test_generation import ready, transport

SOURCE = "def lookup(items: dict[str, list[int]], key: str) -> list[int]:\n    return items.get(key, [])\n"


@pytest.fixture
def run(monkeypatch):
    from evolab.generation import function_runner
    monkeypatch.setattr(docker.DockerRunner, "doctor", ready)
    return function_runner


def ok(value, **changes):
    return dict(status="ok",value=value,mutated=False) | changes


def simulate(monkeypatch, *outputs):
    seen=[]
    def exchange(script,payload):
        seen.append((script,json.loads(payload)))
        raw=outputs[len(seen)-1]
        if isinstance(raw,dict):
            return transport(stdout=json.dumps(raw),container=f"test-{len(seen)}")
        return raw
    monkeypatch.setattr(docker, "_container", exchange)
    return seen


def test_transport_is_static_and_values_only(run,monkeypatch):
    spec=parse(custom())
    seen=simulate(monkeypatch,dict(status="ok",rows=[ok([3,-2])]))
    r=run.verify(spec,SOURCE,spec.examples,[])
    assert r["status"]=="examples_passed" and not r["deliverable"]
    script,payload=seen[0]
    assert script==docker.FUNCTION_WORKER and SOURCE not in script and "lookup" not in script
    assert set(payload)=={"source","entry","args","inputs","limits"}
    assert payload["inputs"]==[spec.examples[0].inputs] and payload["entry"]=="lookup"
    assert payload["args"]==["items","key"] and "expected" not in str(payload)
    assert r["executions"][0]["cleanup_verified"] and r["holdout"]["status"]=="not_started"


@pytest.mark.parametrize("source",[
    "def lookup(key,items):return []",
    "def lookup(items,key):return open(key)",
    "def lookup(items,key):return eval(key)",
    "def lookup(items,key):\n import sys\n return []",
    "def lookup(items, key: int):return []",
    "def lookup(items,key)->list[bool]:return []",
    "def lookup(items,key,*,other=None):return []",
    "def lookup(items,key):return globals()",
    "def lookup(items,key):return items.__class__",
    "def lookup(items,key):return key.format(items)",
    "def lookup(items,key):\n def sub():pass\n return []",
    "def lookup(items,key):return print(key)",
    "@staticmethod\ndef lookup(items,key):return []",
])
def test_reject_static_before_probe(run,monkeypatch,source):
    monkeypatch.setattr(docker.DockerRunner,"doctor",lambda _:pytest.fail("doctor started"))
    spec=parse(custom())
    result=run.verify(spec,source,spec.examples,[])
    assert result["status"]=="invalid_source" and not result["executions"]


@pytest.mark.parametrize("row,status",[
    (ok([True,-2]),"invalid_type"),(ok([3.0,-2]),"invalid_type"),(ok([4]),"wrong_answer"),
    (ok([3,-2],mutated=True),"input_mutated"), (ok([3,-2],mutated=1),"protocol_error"),
    (ok([3,-2],extra=True),"protocol_error"),
    (ok([3,-2],status="verified"),"protocol_error"),
    (dict(status="output_limit",mutated=False),"output_limit"),
    (dict(status="invalid_type",mutated=False),"invalid_type"),
    (dict(status="runtime_error",mutated=False),"runtime_error"),
])
def test_output_ownership_and_failure_gate(run,monkeypatch,row,status):
    spec=parse(custom())
    seen=simulate(monkeypatch,dict(status="ok",rows=[row]))
    r=run.verify(spec,SOURCE,spec.examples,spec.examples)
    assert r["status"]==status and len(seen)==1 and not r["deliverable"]
    assert r["holdout"]["status"]=="not_started"


@pytest.mark.parametrize("bad,expected",[
    (transport(status="timeout"),"timeout"), (transport(status="memory_limit"),"memory_limit"),
    (transport(cleanup_verified=False),"cleanup_failed"), (transport(returncode=9),"protocol_error"),
    (transport(stdout='{"status":"ok","rows":[]}'),"protocol_error"),
    (transport(stdout='{"status":"failed","status":"ok","rows":[]}'),"protocol_error"),
    (transport(stdout="not JSON"),"protocol_error"),
])
def test_fail_closed(run,monkeypatch,bad,expected):
    spec=parse(custom())
    simulate(monkeypatch,bad)
    r=run.verify(spec,SOURCE,spec.examples,[])
    assert r["status"]==expected and not r["deliverable"]


def test_sealed_outputs_never_exported(run,monkeypatch):
    spec=parse(custom())
    private=spec.examples[0].model_copy(update={"inputs":{"items":{},"key":"secret-row"}})
    simulate(monkeypatch,dict(status="ok",rows=[ok([3,-2])]),dict(status="ok",rows=[ok([889123])]))
    r=run.verify(spec,SOURCE,spec.examples,[private])
    assert r["status"]=="wrong_answer" and r["holdout"]["status"]=="wrong_answer"
    assert "889123" not in str(r) and "secret-row" not in str(r) and "counterexample" not in r


def test_no_runner_and_no_evidence(run,monkeypatch):
    monkeypatch.setattr(docker.DockerRunner,"doctor",lambda _:{"status":"runner_unavailable"})
    spec=parse(custom())
    assert run.verify(spec,SOURCE,spec.examples,[])["status"]=="runner_unavailable"
    assert run.verify(spec,SOURCE,[],[])["status"]=="draft"
    assert docker.DockerRunner().execute_function(spec,SOURCE,[]).status=="runner_unavailable"

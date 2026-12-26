"""E13 contract, task switching, public information and archive boundaries."""
import json
from contextlib import contextmanager
from copy import deepcopy
from itertools import count

import pytest
from pydantic import ValidationError

from evolab import benchmark, cli
from evolab.agent.archive import replay, save
from evolab.agent.evaluation import Journal
from evolab.agent.model import RecordedAdapter, source_ast
from evolab.agent.query_demo import SCRIPTS
from evolab.agent.search import run
from evolab.benchmarks.tasks import TASKS, OrderCase, TextCase, load_task, inputs
from evolab.contracts import Candidate, ExecutionResult, digest
from evolab.runner.docker import WORKER, payload, worker_for
from support import simulated_probe
from test_search import Script, proposal


def oracle(case):
    if isinstance(case, OrderCase):
        return tuple(sum(amount for owner, amount in case.orders if owner == query)
                     for query in case.customers)
    words = [text.casefold().split() for text in case.documents]
    return tuple(sum(term.casefold() in row for row in words) for term in case.terms)


@pytest.mark.parametrize("task", ["D02","D03"])
def test_cases_and_loads(task):
    spec, cases, groups = load_task(task)
    assert spec.entry == TASKS[task].entry and len(cases) == len({c.id for c in cases}) == 133
    assert spec.examples == tuple(cases[:5])
    assert all(oracle(case) == case.expected for case in cases)
    assert len(groups) == 4 and load_task(task) == (spec,cases,groups)
    for group in groups.values():
        assert [len(getattr(c,TASKS[task].args[0])) for c in group] == [128,1024,4096]
        assert all(oracle(c) == c.expected and len(c.expected) == 96 for c in group)
    data = json.loads(payload(Candidate(id="a",source=TASKS[task].baseline), cases))
    assert all(set(row) == set(TASKS[task].args) for row in data["inputs"])
    assert "seed-" not in str(data) and "expected" not in str(data)


def test_strict_input_contracts():
    with pytest.raises(ValidationError):
        OrderCase(id="x",orders=[(1,True)],customers=[1],expected=[1])
    with pytest.raises(ValidationError):
        TextCase(id="x",documents=["a"],terms=["a b"],expected=[1])
    with pytest.raises(ValidationError):
        TextCase(id="x",documents=["a"],terms=["a"],expected=[False])
    with pytest.raises(ValueError):
        inputs([load_task(t)[1][0] for t in ("D02","D03")])


@pytest.mark.parametrize("task",TASKS)
def test_entry_is_task_specific(task):
    assert digest(WORKER) == "acdbc41d151b052a7370d2d05832dd5f356c3f7fdf55d7eb344d3b61c2935cd5"
    assert len({digest(worker_for(t)) for t in TASKS}) == 3
    for key, definition in TASKS.items():
        if task == key:
            assert source_ast(definition.baseline, task)
            assert definition.entry in worker_for(task)
        else:
            with pytest.raises(ValueError):
                source_ast(definition.baseline, task)
            with pytest.raises(ValueError):
                run(task=task, baseline=definition.baseline)


@pytest.fixture
def simulation(monkeypatch):
    class Lab:
        def __init__(self, task):
            self.task = task
            self.gates = []
            self.sides = []

        def doctor(self):
            return simulated_probe()

        def execute(self, candidate, cases):
            self.gates.append(candidate.id)
            rows = [dict(kind="list", value=c.expected, mutated=False) for c in cases]
            if candidate.source == SCRIPTS[self.task].sources[0]:
                rows[1]["value"] = [999]
            return ExecutionResult(status="ok",stdout=json.dumps(dict(status="ok",rows=rows)),
                                   returncode=0,container="gate-"+candidate.id,cleanup_verified=True,
                                   stderr="private diagnostic")

        @contextmanager
        def session(self, source, *, task):
            assert task == self.task
            self.sides.append(source)
            class Side:
                name = f"sim-{len(self.sides)}"

                def measure(_, cases):
                    assert set(inputs(cases)[0]) == set(TASKS[task].args)
                    return 30_000_000 if source == TASKS[task].baseline else 20_000_000
            yield Side()

        def search(self, **kwargs):
            monkeypatch.setattr(benchmark,"session",self.session)
            return run(task=self.task,runner=self,
                       journal=Journal(clock=count(0,100_000_000).__next__),**kwargs)
    return Lab


@pytest.mark.parametrize("task",["D02","D03"])
def test_shared_search_and_readonly_replay(simulation, task, tmp_path, capsys, monkeypatch):
    lab = simulation(task)
    x = lab.search(strategy="ABC")
    spec = TASKS[task]
    assert x["schema"] == 3 and x["config"]["task"] == task
    manifest = x["result"]["manifest"]
    assert manifest["task"] == task and manifest["worker"] == digest(worker_for(task))
    a,b,c = x["result"]["runs"]
    assert [r["selected"] for r in (a,b,c)] == ["n0","n2","n2"]
    assert c["branch"]["repairs"] == ["n3"] and c["branch"]["branched"]
    assert len(lab.sides)==8 and SCRIPTS[task].sources[0] not in lab.sides
    for route in (a,b,c):
        assert route["steps"][0]["retrieval"]["hits"] == []
        assert route["nodes"][1]["feedback"]["example"]["id"] == SCRIPTS[task].example
        assert all(e["task"]==task for e in route["experience"])
        for s in route["steps"]:
            ctx = s["request"]["context"]
            assert ctx["task"]==task and ctx["version"]==manifest["version"]
            assert ctx["contract"]==spec.contract and ctx["hotspot"]==spec.hotspot
            assert not any(w in str(ctx) for w in ("seed-","private diagnostic","rolling_unique","repeated_user"))
    path = save(x,tmp_path)
    monkeypatch.setattr(benchmark,"exclusive",lambda:pytest.fail("live replay"))
    assert cli.main(["search","--runs-dir",str(tmp_path),"--replay","latest"])==0
    out=capsys.readouterr().out
    assert out==path.joinpath("report.md").read_text("utf8")
    assert task in out and spec.entry in out and "D01" not in out
    assert cli.main(["search","--task","D01","--runs-dir",str(tmp_path),"--replay","latest"])==2
    assert "mismatch" in capsys.readouterr().err


def test_wrong_action_and_cross_task_recording(simulation):
    lab = simulation("D02")
    x = lab.search(strategy="A",adapter=Script(proposal("n0",TASKS["D03"].baseline)))
    assert x["result"]["runs"][0]["steps"][0]["outcome"] == "invalid_source"
    assert lab.gates == ["baseline","identical"]
    y = simulation("D02").search(strategy="B")
    recording = RecordedAdapter(y["config"]["model"],{e["key"]:e["value"] for e in y["events"]
                                                       if e["kind"]=="model"})
    assert simulation("D03").search(strategy="B",adapter=recording)["result"]["stop"]=="recording_miss"


def test_rehashed_task_and_evidence_swaps(simulation, tmp_path):
    x = simulation("D02").search(strategy="C")
    y = simulation("D03").search(strategy="C")
    path = save(x,tmp_path)
    for keys in [("config","task"), ("result","manifest","task_hash"), ("result","manifest","worker"),
                 ("result","manifest","inputs"), ("result","runs",0,"experience"), ("events",15)]:
        copy = deepcopy(x)
        target, other = copy, y
        for key in keys[:-1]:
            target,other=target[key],other[key]
        target[keys[-1]]=other[keys[-1]]
        path.joinpath("search.json").write_text(json.dumps(copy),"utf8")
        path.joinpath("checksum.txt").write_text(digest(copy),"ascii")
        with pytest.raises(ValueError):
            replay(tmp_path,"latest")

"""Public contract, generator, scoring and prompt agreement. No model or timing run."""
from copy import deepcopy
import json
from pathlib import Path
import runpy

import pytest

from evolab.agent.model import Request, simulated, source_ast
from evolab.agent.preflight import preflight
from evolab.agent.search import _parse, run
from evolab.benchmarks.public import prepare, validate_args
from evolab.benchmarks.tasks import PUBLIC, inputs, task_of
from evolab.contracts import Candidate, digest
from evolab.evaluator.paired import PROTOCOL, decide, order, statistics
from evolab.runner.docker import payload

ROOT = Path(__file__).parents[1]/"plans/e19"
TOOLS = runpy.run_path(str(ROOT/"plan.py"))


@pytest.fixture(scope="module")
def draft():
    return TOOLS["plan"]()


@pytest.fixture(scope="module")
def suites(draft):
    return {t["id"]: prepare(t) for t in draft["tasks"]}


@pytest.fixture(scope="module")
def report(draft):
    return preflight(draft, TOOLS["ceiling"])


@pytest.mark.parametrize("task", PUBLIC)
def test_public_parity_and_transport(task, suites):
    suite = suites[task]
    # The host executes reviewed first-party functions only.
    baseline = runpy.run_path(str(ROOT/"baselines.py"))[suite.spec.entry]
    cases = suite.cases+[c for group in suite.groups.values() for c in group]
    assert len({c.id for c in cases}) == len(cases) >= 144
    assert task_of(cases) == task
    candidate = Candidate(id=task, source=suite.baseline)
    data = json.loads(payload(candidate, cases))
    assert data == {"source": suite.baseline, "inputs": json.loads(json.dumps(inputs(cases)))}
    for c, row in zip(cases, data["inputs"], strict=True):
        assert tuple(row) == PUBLIC[task].args
        args = list(row.values())
        assert args == c.model_dump(mode="json")["args"]
        validate_args(suite.spec.constraints, args)
        actual = baseline(*args)
        assert args == c.model_dump(mode="json")["args"]
        assert type(actual) is list and all(type(x) is int for x in actual)
        assert actual == list(c.expected)
    with pytest.raises(ValueError):
        inputs([cases[0], suites["T02" if task == "T01" else "T01"].cases[0]])
    with pytest.raises(ValueError, match="unknown task"):
        run(task=task)


@pytest.mark.parametrize("task,args", [
    ("T01", [[False], []]), ("T01", [[1], [[0, 2]]]), ("T01", [[1], [[1, 0]]]),
    ("T01", [[], [[0, False]]]), ("T01", [[], [(0, 0)]]), ("T01", [[2**31], []]),
    ("T02", [[-10**9-1], []]), ("T02", [[1], [-1]]), ("T02", [[], [1.0]]),
    ("T03", [["a"*65], []]), ("T03", [[], ["A"]]), ("T03", [["é"], []]),
    ("T04", [[[-1, 1]], []]), ("T04", [[], [-1]]), ("T04", [[[0]], []]),
    ("T05", [[1, 1], [0]]), ("T05", [[0], [1]]), ("T05", [[], [513]]),
    ("T06", [[1, 0], []]), ("T06", [[], [True]]), ("T06", [[], [-2**31-1]])])
def test_invalid_inputs(task, args, suites):
    with pytest.raises(ValueError):
        validate_args(suites[task].spec.constraints, args)


def test_actual_distributions(suites):
    for suite in suites.values():
        for batch in suite.groups.values():
            assert [list(map(len, c.args)) for c in batch] == suite.spec.sizes
    def level(t, i):
        return [list(g[i].args) for g in suites[t].groups.values()]
    for i in range(3):
        a, b, c, d = level("T01", i)
        n = len(a[0])
        assert all(0 <= r-l <= 8 for l, r in a[1])
        assert all(r-l >= 3*n//4 for l, r in b[1])
        assert all(l <= n//2 < r for l, r in c[1])
        assert {r-l for l, r in d[1]} == {0, n}
        a, b, c, d = level("T02", i)
        assert len(set(a[0])) == len(a[0]) and max(a[0])-min(a[0]) > 10**9
        assert len(set(b[0])) <= 7 and set(c[1]) == {0}
        assert len({y-x for x, y in zip(d[0], d[0][1:])}) == 1
        a, b, c, d = level("T03", i)
        assert max(map(len, a[0])) <= 6 and all(w.startswith("a"*48) for w in b[0])
        assert len(set(c[1])) <= 3 and sum(p.startswith("z") for p in d[1]) > len(d[1])//2
        a, b, c, d = level("T04", i)
        assert all(y == x+1 for x, y in a[0]) and all(x == 0 for x, y in b[0])
        assert len(set(x for x, y in c[0])) == len(c[0])//2 and (len(c[0])//2-1, 0) in c[0]
        assert (len(d[0])//2, len(d[0])//2+1) not in d[0]
        a, b, c, d = level("T05", i)
        assert 1 in a[0] and all(x % 2 == 0 for x in b[0]) and 511 in b[1]
        assert max(c[0])-min(c[0])+1 == len(c[0]) and len(set(d[1])) <= 3
        a, b, c, d = level("T06", i)
        assert len(set(a[0])) == len(a[0]) and len(set(b[0])) == 4
        assert all(x < c[0][0] or x > c[0][-1] for x in c[1])
        assert sorted(d[1]) == list(d[1])


@pytest.mark.parametrize("task", PUBLIC)
def test_opening_requests_and_policy(task, suites, report):
    suite = suites[task]
    item = next(row for row in report["tasks"] if row["task"] == task)
    assert [p["name"] for p in item["profiles"]] == suite.spec.profiles
    for strategy, row in item["prompts"].items():
        req = Request.model_validate(row["request"])
        assert req.strategy == strategy and req.key == row["sha256"]
        ctx = req.context
        assert ctx["constraints"] == suite.spec.constraints
        assert ctx["examples"] == [c.model_dump(mode="json") for c in suite.spec.examples]
        assert ctx["legal_parents"] == ["n0"]
        parent = ctx["parents"][0] if strategy == "C" else ctx["parent"]
        assert parent["source"] == suite.baseline
        assert ctx["remaining"]["requests"] == (1 if strategy == "A" else 10)
        assert ctx["actions"] == (["propose"] if strategy == "A" else ["propose", "finish"])
        assert not any(key in json.dumps(ctx) for key in
                       ("boundary-", "check-000", "confirmation", "reference", "seed", "history"))
        action = dict.fromkeys(ctx["propose_fields"], "offline")
        action.update(action="propose", parent_id="n0", source=suite.baseline)
        _, error = _parse(simulated(req, action), {"proposals": 0}, req)
        assert error is None
        action["source"] = suite.baseline.replace(suite.spec.entry, "other")
        _, error = _parse(simulated(req, action), {"proposals": 0}, req)
        assert error == "invalid_source"
        assert source_ast(suite.baseline, task) == item["ast_sha256"]


def test_scoring_uses_full_ordered_profiles(report):
    assert report["scoring"]["min_geomean"] == 1.10
    assert report["scoring"]["min_per_load"] == .95
    for item in report["tasks"]:
        samples = [dict(load=p["slot"], pair=i, order=order(i), base_ns=120, test_ns=100)
                   for p in item["profiles"] for i in range(PROTOCOL["pairs"]["retest"])]
        result = statistics(samples, "retest")
        assert decide(result, "retest") == "qualified_local"
        assert decide(result, "retest", identical=True) == "keep_baseline"
        for row in samples[:10]:
            row["base_ns"] = 94
        assert decide(statistics(samples, "retest"), "retest") == "keep_baseline"
        with pytest.raises(ValueError):
            statistics(samples[:-1], "retest")


def test_drift(draft, report):
    assert report == preflight(draft, TOOLS["ceiling"])
    assert report["planned"] == 54 and report["started"] == 0
    for key in ("paid_enabled", "execution_enabled", "frozen", "confirmation_started", "started"):
        with pytest.raises(ValueError):
            preflight(dict(draft, **{key: 1}), TOOLS["ceiling"])
    edited = deepcopy(draft["tasks"][4])
    edited["constraints"]["arguments"]["totals"]["max"] = 513
    with pytest.raises(ValueError):
        prepare(edited)
    assert report["plan_sha256"] == digest(draft)

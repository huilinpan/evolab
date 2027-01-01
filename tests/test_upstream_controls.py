"""EV-P36. Failures qualify only when the original assertions ran."""
import json
import os

import pytest

from evolab.interview import textwrap_case as case
from evolab.interview import textwrap_scope as scope
from evolab.runner import docker
from evolab.contracts import ExecutionResult


def control():
    spec = dict(branch="main",ids=[*scope.TARGETS,"WrapTestCase.test_simple"],
                expected={t:{k:["Did you say" + (" " if t=="T0" else ""), "tail"]
                             for k in scope.TARGETS} for t in ("T0","T1")})
    rows = []
    for key in spec["ids"]:
        row = dict(id=key, status="passed")
        if key in scope.TARGETS:
            row.update(actual=spec["expected"]["T0"][key], expected=spec["expected"]["T1"][key],
                       status="failed", error="AssertionError", trace="AssertionError: expected")
        rows.append(row)
    reply = dict(source=scope.PINS["B0"], tests=scope.PINS["T1"],
                 path="/tmp/textwrap.py", test_path="/tmp/test_textwrap.py",
                 bound=True, count=len(rows), rows=rows, regex_aliases=2)
    return spec, reply


def check(spec, reply, **changes):
    execution = dict(container="evolab-d01-"+"a"*32, status="ok", returncode=0,
                     cleanup_verified=True, stderr="", stdout=json.dumps(reply))
    return case.judge(spec,"B0","T1",execution | changes)


def test_full_semantic_failure_is_effective_control():
    assert check(*control())["failures"] == list(scope.TARGETS)


def test_compatibility_cannot_be_hidden_or_used_for_backport():
    spec, reply = control()
    spec["branch"] = "main"
    reply["regex_aliases"] = 0
    with pytest.raises(ValueError):
        check(spec,reply)
    reply["regex_aliases"] = 2
    check(spec,reply)
    spec["branch"] = "3.13"
    reply.update(source=scope.BACK_PINS["B0"], tests=scope.BACK_PINS["T1"])
    with pytest.raises(ValueError):
        check(spec,reply)
    reply["regex_aliases"] = 0
    check(spec,reply)
    reply.update(source=scope.PINS["B0"])
    with pytest.raises(ValueError):
        check(spec,reply)


@pytest.mark.parametrize("fault", ["path","test_path","source","tests","count","bound","skip",
                                   "zero","missing","duplicate","wrong_tail","unexpected","error",
                                   "wrong_exception","empty_trace","other_failure","extra","both_passed"])
def test_invalid_control(fault):
    spec, reply = control()
    rows = reply["rows"]
    if fault in {"path","test_path","source","tests","count","bound"}:
        reply[fault] = {"count":0,"source":scope.PINS["B1"],"bound":False}.get(fault,"system")
    elif fault == "zero":
        rows.clear()
    elif fault == "missing":
        rows.pop(0)
    elif fault == "duplicate":
        rows[1] = rows[0]
    elif fault == "wrong_tail":
        rows[0]["actual"] = ["Did you say ", "different"]
    elif fault == "unexpected":
        rows[0]["expected"] = rows[0]["actual"]
    elif fault == "extra":
        rows.append(rows[0])
    elif fault == "other_failure":
        rows[-1]["status"] = "failed"
    elif fault == "wrong_exception":
        rows[0]["error"] = "TypeError"
    elif fault == "empty_trace":
        rows[0]["trace"] = ""
    elif fault == "both_passed":
        rows[0]["status"] = "passed"
    else:
        rows[0]["status"] = fault
    with pytest.raises(ValueError):
        check(spec,reply)


@pytest.mark.parametrize("change", [dict(status="timeout"),dict(returncode=1),dict(container=""),
                                    dict(cleanup_verified=False),dict(stdout="{}"),dict(stdout="not json")])
def test_transport_faults_never_count_as_a_red_test(change):
    with pytest.raises(ValueError):
        check(*control(),**change)


def test_only_one_module_and_one_test_per_run():
    assert len(case.PAIRS) == 12
    assert (scope.PINS["B0"],scope.BACK_PINS["T1"]) not in case.PAIRS
    assert (scope.BACK_PINS["L"],scope.BACK_PINS["T1"]) in case.PAIRS
    assert case.schedule(("L",)) == [("L","T0",1),("L","T1",1),("L","T0",2),("L","T1",2)]


@pytest.mark.docker
@pytest.mark.skipif(os.getenv("EVOLAB_DOCKER_TESTS")!="1", reason="local Docker required")
def test_worker_rejects_unpinned_module_before_import():
    from evolab import benchmark
    with benchmark.exclusive():
        runner = docker.DockerRunner()
        probe = runner.doctor()
        assert probe["status"] == "ready"
        docker.validate_probe(probe)
        result = runner._run(case.WORKER, b'{"module":"not code","tests":"wrong"}')
    assert result.cleanup_verified and result.status == "ok"
    assert json.loads(result.stdout) == {"rejected":"unregistered bytes"}

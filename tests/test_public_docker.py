"""Only hand-written functional fixtures. Never start a search or publish timing scores."""
import os
from pathlib import Path
import runpy

import pytest

from evolab.benchmarks.public import prepare
from evolab.benchmarks.tasks import PUBLIC
from evolab.contracts import Candidate
from evolab.evaluator.judge import judge
from evolab.runner.docker import DockerRunner
from evolab.runner.session import Rejected, session

pytestmark = [pytest.mark.docker, pytest.mark.skipif(
    os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="requires local Docker")]


@pytest.fixture(scope="module")
def suites():
    plan = runpy.run_path(str(Path(__file__).parents[1]/"plans/e19/plan.py"))["plan"]()
    return {t["id"]: prepare(t) for t in plan["tasks"]}


@pytest.fixture(scope="module")
def engine():
    runner = DockerRunner()
    assert runner.doctor()["status"] == "ready"
    return runner


def check(engine, suite, source, expected):
    raw = engine.execute(Candidate(id="public-check", source=source), suite.cases)
    decision = judge(raw, suite.cases)
    assert raw.cleanup_verified and decision.status == expected, (raw.container, decision)
    print(suite.spec.id, raw.container, decision.status, decision.case_id)
    return decision


@pytest.mark.parametrize("task", PUBLIC)
def test_public_baseline_and_rejections(suites, engine, task):
    suite = suites[task]
    check(engine, suite, suite.baseline, "eligible")
    with session(suite.baseline, task=task) as client:
        assert client.measure(suite.cases) > 0
        for slot, batch in suite.groups.items():
            assert client.measure(batch) > 0
            print(task, suite.profile_names[slot], len(batch), "ok")
        with pytest.raises(ValueError, match="task mismatch"):
            client.measure(suites["T02" if task == "T01" else "T01"].cases)
    head = suite.baseline.splitlines()[0]+"\n"
    arg = PUBLIC[task].args[1]
    for item, status in (("False", "invalid_type"), ("0", "wrong_answer")):
        assert check(engine, suite, head+f"    return [{item}] * len({arg})\n",
                     status).case_id == "example-0"


@pytest.mark.parametrize("task,arg", [("T01", "ranges"), ("T04", "edges")])
def test_delayed_nested_mutation(suites, engine, task, arg):
    suite = suites[task]
    source = "saved = []\n" + suite.baseline.replace("):\n", f"""):
    if saved:
        saved[0][0] = False
    if {arg}:
        saved[:] = [{arg}[0]]
""", 1)
    # False compares equal to the old 0. A shallow copy also misses the write.
    assert check(engine, suite, source, "input_mutated").case_id == "example-0"
    with pytest.raises(Rejected) as fault, session(source, task=task) as client:
        client.measure(suite.cases)
    assert fault.value.code == "input_mutated"

"""E13 live functional checks, separate from performance comparisons."""
import os

import pytest

from evolab.agent.query_demo import SCRIPTS
from evolab.benchmarks.tasks import TASKS, load_task
from evolab.contracts import Candidate
from evolab.evaluator.judge import judge
from evolab.runner.docker import DockerRunner
from evolab.runner.session import Rejected, session

pytestmark = [pytest.mark.docker, pytest.mark.skipif(
    os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="explicit Docker integration run required")]


@pytest.fixture(scope="module")
def engine():
    runner = DockerRunner()
    assert runner.doctor()["status"] == "ready"
    return runner


@pytest.mark.parametrize("task",["D02","D03"])
def test_real_gates_and_sessions(engine, task):
    _,cases,groups = load_task(task)
    demo = SCRIPTS[task]
    for i,source in enumerate((TASKS[task].baseline, *demo.sources)):
        raw = engine.execute(Candidate(id=f"{task}-{i}", source=source), cases)
        verdict = judge(raw,cases)
        assert raw.cleanup_verified
        if i==1:
            assert verdict.status=="wrong_answer" and verdict.case_id==demo.example
        else:
            assert verdict.status=="eligible"
            with session(source, task=task) as client:
                assert client.measure(cases)>0
                for group in groups.values():
                    assert client.measure(group)>0


@pytest.mark.parametrize("task",["D02","D03"])
@pytest.mark.parametrize("position",[0,1])
def test_later_call_mutates_earlier_argument(engine,task,position):
    spec = TASKS[task]
    _,cases,_ = load_task(task)
    # Mutate the previous list when the next invocation starts.
    source = spec.baseline.replace("):\n",
        f"):\n    if saved:\n        saved[0].append(None)\n    saved[:] = [{spec.args[position]}]\n",1)
    source = "saved = []\n" + source
    raw = engine.execute(Candidate(id="mutation",source=source),cases)
    verdict = judge(raw,cases)
    assert raw.cleanup_verified and verdict.status=="input_mutated" and verdict.case_id=="empty"
    with pytest.raises(Rejected) as error, session(source,task=task) as client:
        client.measure(cases)
    assert error.value.code=="input_mutated"


@pytest.mark.parametrize("task",["D02","D03"])
def test_returns_bool_and_mixed_session(engine,task):
    spec = TASKS[task]
    _,cases,_ = load_task(task)
    source = spec.baseline.splitlines()[0]+"\n    return [True]\n"
    raw = engine.execute(Candidate(id="bad",source=source),cases)
    assert raw.cleanup_verified and judge(raw,cases).status=="invalid_type"
    with session(spec.baseline,task=task) as client:
        with pytest.raises(ValueError, match="task mismatch"):
            client.measure(load_task("D01")[1])
        assert client.measure(cases)>0

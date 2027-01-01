"""Real Docker only. Submit hand-written strings to the same worker."""
import os
import pytest

from evolab.generation import function_runner
from evolab.generation.function_spec import parse
from test_function_spec import custom

pytestmark = [pytest.mark.docker, pytest.mark.skipif(
    os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="requires local Docker")]


@pytest.mark.parametrize("body,status",[
    ("return items.get(key, [])","examples_passed"),
    ("items[key][0] = True; return [3,-2]","input_mutated"),
    ("return [True,-2]","invalid_type"),
    ("return (3,-2)","invalid_type"),
    ("return [0]*257","output_limit"),
    ("return [2**80]","output_limit"),
    ("return [4,-2]","wrong_answer"),
    ("return items['absent']","runtime_error"),
])
def test_dynamic_signature_in_docker(body,status):
    spec=parse(custom())
    result=function_runner.verify(spec,"def lookup(items, key): "+body,spec.examples,[])
    assert result["status"]==status and not result["deliverable"]
    receipt,=result["executions"]
    assert receipt["cleanup_verified"] and receipt["container"]


@pytest.mark.parametrize("kind,expression,expected",[
    ("int","number+1",4),
    ("str","word.upper()","CAFÉ"),
    ("bool","number > 0",True),
    ("dict[str,list[bool]]","{word:[number > 0, False]}",{"café":[True,False]}),
])
def test_scalars_and_composites(kind, expression, expected):
    spec=parse(custom(entry="combine",parameters=[{"name":"number","type":"int"},{"name":"word","type":"str"}],
                      requirement="按指定规则组合输入。",result=kind,
                      examples=[dict(inputs=dict(number=3,word="café"),expected=expected)]))
    result=function_runner.verify(spec,"def combine(number, word): return "+expression,spec.examples,[])
    assert result["status"]=="examples_passed" and not result["deliverable"]
    assert result["executions"][0]["cleanup_verified"]

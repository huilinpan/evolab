"""EV-P11. Inspect the sealed suite without running submitted source."""
import copy
import runpy
from pathlib import Path

import pytest
from evolab.contracts import digest
from evolab.generation import function_spec, oracle_policy


@pytest.fixture(scope="module")
def study():
    return runpy.run_path(str(Path("plans/generation/accept_general.py")))


def test_freeze_split_and_check_every_answer(study):
    frozen=study["catalog"]()
    assert len(frozen)==30
    assert len({r["family"] for r in frozen})==5
    assert len({r["spec"]["reference"] for r in frozen})==30
    assert len({r["spec"]["requirement"] for r in frozen})==30
    assert digest(frozen)==digest(study["catalog"]())
    for task in frozen:
        spec=function_spec.parse(task["spec"])
        rows, private, policy=oracle_policy.freeze(spec)
        assert {"boundary","human","metamorphic"}<=set(policy["layers"])
        assert len({digest(x.inputs) for x in rows+private})==len(rows)+128
        assert task["replay"]["spec_sha256"]==digest(spec.model_dump())
        assert task["replay"]["steps"][0]["operation"]=="generate"
        assert task["split"]=="evaluation" and task["group"]==spec.reference
        assert task["variants"] and task["private_sha256"]==digest([x.model_dump() for x in private])


@pytest.mark.parametrize("key",["group","entry","requirement","reference","split","variants","family","digest","path","count"])
def test_no_aliases_or_split_leaks(study,key):
    tasks=copy.deepcopy(study["catalog"]())
    if key in ("entry","reference","requirement"):
        tasks[1]["spec"][key]=tasks[0]["spec"][key]
    elif key=="group":
        tasks[1]["group"]=tasks[0]["group"]
    elif key=="variants":
        tasks[1]["variants"]=[tasks[0]["spec"]["requirement"]]
    elif key=="split":
        tasks[1]["split"]="development"
    elif key=="family":
        tasks[1]["family"]="extra"
    elif key=="digest":
        tasks[1]["private_sha256"]="0"*64
    elif key=="path":
        tasks[1]["id"]="../unsafe"
    else:
        tasks.pop()
    with pytest.raises(ValueError):
        study["validate"](tasks)


def test_registration_is_exact_and_bounded(study):
    for task in study["catalog"]():
        data=task["spec"]
        spec=function_spec.parse(data)
        with pytest.raises(ValueError):
            function_spec.parse(data|{"requirement":"任意任务"})
        with pytest.raises(ValueError):
            function_spec.parse(data|{"reference":""})
        arg=spec.parameters[0]
        value={"list[int]":[100],"list[str]":["a"*13],"str":"a"*33}[arg.type]
        with pytest.raises(ValueError):
            function_spec.check_inputs(spec,{arg.name:value})


def test_archive_verify_requires_external_digest(study,tmp_path):
    (tmp_path/"index.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        study["verify"](tmp_path,None)
    with pytest.raises(ValueError):
        study["verify"](tmp_path,digest({}))


def test_rates_count_tasks_not_attempts(study):
    rates=study["rates"]([
        {"started":True,"first":"wrong_answer","rounds":2,"final":"verified"},
        {"started":True,"first":"verified","rounds":0,"final":"verified"},
        {"started":False,"first":"blocked","rounds":0,"final":"blocked"},
        {"started":True,"first":"invalid_source","rounds":0,"final":"invalid_source"},
    ])
    assert rates["first_pass"]=={"passed":1,"total":3}
    assert rates["generated_repair"]=={"passed":1,"total":1}
    assert rates["final"]=={"passed":2,"total":3} and rates["not_started"]==1
    assert study["rates"]([])["first_pass"]=={"passed":0,"total":0}

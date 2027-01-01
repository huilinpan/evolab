"""EV-P06. Only typed data and explicit contract decisions cross the planning boundary."""
import json

import pytest

from evolab import cli
from evolab.runner import docker


def custom(**overrides):
    return dict(version="python-function-v1", entry="lookup",
                parameters=[dict(name="items", type="dict[str,list[int]]"), dict(name="key",type="str")],
                result="list[int]", requirement="根据键查询整数列表，缺失时返回空列表。",
                assumptions=["大小写敏感，保留顺序。"], mutate_inputs=False,
                examples=[dict(inputs={"items":{"沪":[3,-2]}, "key":"沪"}, expected=[3,-2])]) | overrides


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
    return path


def read(folder, name="plan.json"):
    return json.loads((folder/name).read_bytes())


def draft(root, data, code=0):
    path = write(root/"input.json",data)
    assert cli.main(["plan","--function-spec",str(path),"--out",str(root/"draft")]) == code
    return read(root/"draft")


@pytest.fixture
def schema():
    from evolab.generation import function_spec
    return function_spec


def test_variable_signatures_and_strict_nested_types(schema):
    spec = schema.parse(custom())
    assert spec.args == ("items", "key")
    for annotation, value in [("int",-9),("bool", False),("str","💡"),
                              ("list[list[int]]",[[0,1],[-1,7]]), ("dict[str,list[bool]]",{"好":[False]})]:
        schema.check_value(annotation, value, spec.limits)
    assert spec.limits.max_items <= 256 and spec.limits.max_bytes <= 16384


@pytest.mark.parametrize("kind,value", [
    ("int",True),("int",2**63),("bool",1),("str",None),("str","界"*1024),
    ("list[str]",["ok",1]),("list[list[int]]",[[True]]),("dict[str,bool]",{"k":0}),
    ("dict[str,int]",{1:0}),("list[int]",list(range(257))),("str","\ud800"),
    ("list[int]",(2,)),("list[str]",["a"*900]*32),
])
def test_values_are_bounded_without_coercion(schema,kind,value):
    with pytest.raises(ValueError):
        schema.check_value(kind,value,schema.parse(custom()).limits)


@pytest.mark.parametrize("change", [
    {"version":"python-function-v2"},{"entry":"for"},{"entry":"foo()"},{"entry":"__import__"},
    {"entry":"x.y"},{"entry":"int"},{"entry":"fn\n"},{"parameters":[]},
    {"parameters":[{"name":"a","type":"int"}]*2},
    {"parameters":[{"name":"return","type":"str"}]},
    {"parameters":[{"name":f"x{i}","type":"int"} for i in range(9)]},
    {"result":"list[list[list[list[int]]]]"},{"result":"dict[int,str]"},{"result":"Any"},
    {"result":"list[int] or str"},{"result":"float"},{"result":"__import__('os')"},
    {"assertion":"assert solution(2)==1"},{"io":True},{"allow_imports":["os"]},
    {"mutate_inputs":0},{"mutate_inputs":True},{"limits":{"max_items":False}},
    {"limits":{"max_items":1}},{"limits":{"max_bytes":999999}},{"reference":"path.py"},
    {"examples":[{"inputs":{"items":{},"key":12},"expected":[]}]},
    {"examples":[{"inputs":{"items":{},"key":"k"},"expected":[False]}]},
    {"examples":[{"inputs":{"items":{},"key":"k","extra":1},"expected":[]}]},
    {"examples":[{"inputs":{"items":{},"key":"k"},"expected":[],"assert":"True"}]},
    {"requirement":"读取文件然后将结果写入数据库。"},
    {"requirement":"   "},{"assumptions":[""]},{"unresolved":["删除文件"]},
])
def test_invalid_contracts(schema,change):
    with pytest.raises(ValueError):
        schema.parse(custom(**change))


def test_conflicting_duplicate_examples(schema):
    first=custom()["examples"][0]
    with pytest.raises(ValueError):
        schema.parse(custom(examples=[first,first|{"expected":[] }]))


def test_clarify_then_confirm_offline(tmp_path,monkeypatch):
    monkeypatch.setattr(docker.DockerRunner,"doctor",lambda _:pytest.fail("planning started Docker"))
    a,b=tmp_path/"draft",tmp_path/"revision"
    original=draft(tmp_path,custom(unresolved=["缺失的键怎样处理？"]),code=2)
    assert original["status"]=="needs_clarification" and original["questions"]
    assert cli.main(["generate","--from-plan",str(a),"--confirm",original["plan_sha256"],
                     "--out",str(tmp_path/"blocked")])==2
    assert cli.main(["plan","--revise",str(a),"--answer","返回空列表","--out",str(b)])==0
    result=read(b)
    assert result["status"]=="awaiting_confirmation" and result["revision"]==2
    assert result["previous_sha256"]==original["plan_sha256"]
    assert result["spec"]["assumptions"][-1].endswith("返回空列表")
    assert "lookup" in (b/"plan.md").read_text(encoding="utf8")
    assert cli.main(["plan","--verify",str(b),"--expect",result["plan_sha256"]])==0
    assert cli.main(["plan","--verify",str(a),"--expect",original["plan_sha256"]])==2


def test_reject_ambiguous_json_and_schema_only_without_oracle(tmp_path):
    file=tmp_path/"bad.json"
    file.write_text('{"entry":"one","entry":"two"}')
    assert cli.main(["plan","--function-spec",str(file),"--out",str(tmp_path/"bad")])==2
    assert not (tmp_path/"bad").exists()
    d=draft(tmp_path,custom(examples=[]),code=2)
    assert d["status"]=="draft" and d["questions"]

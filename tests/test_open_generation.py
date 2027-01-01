"""EV-P08. Recording-only generation and independent controller-owned answer sets."""
import json
from pathlib import Path

import pytest

from evolab import cli
from evolab.contracts import digest
from evolab.generation import codegen
from evolab.runner import docker
from test_function_spec import custom, draft, read, write
from test_generation import ready, transport

FIXTURES = Path("plans/generation/functions")
FAMILIES = ["runs", "unique", "intervals"]
LOOKUP = "def lookup(items, key): return items.get(key, [])\n"


def fixture(name):
    return read(FIXTURES, name+".json")


def recorded(root, spec, source=LOOKUP):
    from evolab.generation.function_spec import parse
    return write(root/"r.json",dict(version=2,operation="generate",spec_sha256=digest(parse(spec).model_dump()),
                                   response={"source":source}))


def generate(path, out, *, source=None, plan=None, args=()):
    flags = (["--from-plan",str(path),"--confirm",plan["plan_sha256"]] if plan else ["--spec",str(path)])
    if source:
        flags.extend(["--replay",str(source)])
    return cli.main(["generate",*flags,*args,"--out",str(out)])


def prohibit(monkeypatch):
    monkeypatch.setattr(docker.DockerRunner,"doctor",lambda _:pytest.fail("unexpected Docker probe"))
    monkeypatch.setattr(codegen,"generate",lambda _:pytest.fail("unexpected legacy template"))


def simulate(monkeypatch, root, hidden_failure=False):
    from evolab.generation import function_oracles
    monkeypatch.setattr(docker.DockerRunner,"doctor",ready)
    monkeypatch.setattr(codegen,"generate",lambda _:pytest.fail("unexpected legacy template"))
    seen=[]
    def reply(worker,payload):
        assert worker==docker.FUNCTION_WORKER and (root/"function_manifest.json").is_file()
        data=json.loads(payload)
        seen.append(data)
        assert "expected" not in data and "reference" not in data
        spec=read(root,"spec.json")
        rows=[]
        for inputs in data["inputs"]:
            value = (function_oracles.expected(spec["reference"],next(iter(inputs.values())))
                     if spec["reference"] else inputs["items"].get(inputs["key"],[]))
            if hidden_failure and len(seen)==2:
                value=[[777779,1]]
            rows.append(dict(status="ok",value=value,mutated=False))
        return transport(container=f"test-{len(seen)}",stdout=json.dumps(dict(status="ok",rows=rows)))
    monkeypatch.setattr(docker,"_container",reply)
    return seen


@pytest.mark.parametrize("name",FAMILIES)
def test_three_families_do_not_use_templates_or_original_code(name,tmp_path,monkeypatch):
    out=tmp_path/"gen"
    spec=fixture(name)
    d=draft(tmp_path,spec)
    seen=simulate(monkeypatch,out)
    assert generate(tmp_path/"draft",out,source=FIXTURES/(name+".replay.json"),plan=d)==0
    report=read(out,"report.json")
    assert report["status"]=="verified" and report["deliverable"]
    assert report["provider"]["replays"]==1 and not report["provider"]["requests"]
    assert report["holdout"]["passed"]==report["holdout"]["total"]==128
    assert [len(batch["inputs"]) for batch in seen]==[report["development"]["total"],128]
    assert read(out,"plan_ref.json")["plan_sha256"]==d["plan_sha256"]
    assert read(out,"function_manifest.json")["spec_sha256"]==digest(read(out,"spec.json"))
    assert read(out,"tests.json")[0]["inputs"]==spec["examples"][0]["inputs"]
    assert report["candidate"]["origin"]=="replay" and (out/"solution.py").is_file()
    assert "128" in (out/"report.md").read_text(encoding="utf8")
    assert "holdout-0" not in str(report)
    new=tmp_path/"recheck"
    simulate(monkeypatch,new)
    assert cli.main(["generate","--recheck",str(out),"--out",str(new)])==0
    assert read(new,"report.json")["candidate"]["origin"]=="local_candidate"
    assert read(new,"report.json")["candidate"]["sha256"]==report["candidate"]["sha256"]
    prohibit(monkeypatch)
    write(out/"tests.json",[])
    assert cli.main(["generate","--recheck",str(out),"--out",str(tmp_path/"bad")])==2


def test_human_only_never_certifies_or_optimizes(tmp_path,monkeypatch):
    out=tmp_path/"out"
    seen=simulate(monkeypatch,out)
    spec=custom()
    assert generate(write(tmp_path/"i.json",spec),out,source=recorded(tmp_path,spec))==2
    r=read(out,"report.json")
    assert r["status"]=="examples_passed" and not r["deliverable"] and len(seen)==1
    assert not r["optimization_eligible"] and "仅" in (out/"report.md").read_text(encoding="utf8")
    prohibit(monkeypatch)
    assert cli.main(["optimize","--from",str(out),"--rule-optimize","--out",str(tmp_path/"opt")])==2


@pytest.mark.parametrize("overrides",[
    dict(examples=[]), dict(example_origin="model"), dict(unresolved=["是否忽略大小写？"])
])
def test_without_confirmed_expectations_do_not_code(tmp_path,monkeypatch,overrides):
    prohibit(monkeypatch)
    spec=custom(**overrides)
    out=tmp_path/"out"
    assert generate(write(tmp_path/"i.json",spec),out,source=recorded(tmp_path,spec))==2
    assert read(out,"report.json")["status"] in ("draft","needs_clarification")
    assert not (out/"solution.py").exists()


@pytest.mark.parametrize("alter", ["expectation","profile","width","clause","new_rule"])
def test_reference_is_not_a_user_supplied_verdict(tmp_path,monkeypatch,alter):
    prohibit(monkeypatch)
    spec=fixture("intervals")
    if alter=="expectation":
        spec["examples"][0]["expected"]=[[999,1000]]
    elif alter=="profile":
        spec["reference"]="runs-v1"
    elif alter=="width":
        spec["examples"][0]["inputs"]["intervals"]=[[1,2,3]]
    elif alter=="clause":
        spec["requirement"]="改成按长度排序"
    else:
        spec["assertion"]="assert False"
    assert generate(write(tmp_path/"bad.json",spec),tmp_path/"out",source=FIXTURES/"intervals.replay.json")==2
    assert not (tmp_path/"out"/"solution.py").exists()


def test_changed_spec_binding_and_missing_model(tmp_path,monkeypatch):
    prohibit(monkeypatch)
    spec=custom()
    path=write(tmp_path/"x.json",spec)
    for name,flags,record,status in [
        ("none",[],None,"provider_required"),
        ("mismatch",[],recorded(tmp_path,custom(requirement="另一项计算")),"replay_miss"),
        ("unavailable",["--local-model",str(tmp_path/"absent.gguf")],None,"model_unavailable"),
    ]:
        assert generate(path,tmp_path/name,source=record,args=flags)==2
        r=read(tmp_path/name,"report.json")
        assert r["status"]==status and not r["deliverable"]


def test_hidden_failure_never_becomes_public_feedback(tmp_path,monkeypatch):
    out=tmp_path/"r"
    simulate(monkeypatch,out,hidden_failure=True)
    assert generate(FIXTURES/"runs.json",out,source=FIXTURES/"runs.replay.json")==1
    report=read(out,"report.json")
    assert report["holdout"]["status"]=="wrong_answer" and not report["deliverable"]
    assert not report.get("counterexample") and "777779" not in str(report)


def test_unknown_function_name_can_share_protocol_and_reference(tmp_path,monkeypatch):
    spec=fixture("unique")
    spec["entry"]="dedup_texts"
    data=read(FIXTURES,"unique.replay.json")
    src=data["response"]["source"].replace("def unique_strings(", "def dedup_texts(")
    out=tmp_path/"renamed"
    seen=simulate(monkeypatch,out)
    assert generate(write(tmp_path/"typed.json",spec),out,source=recorded(tmp_path,spec,src))==0
    assert seen[0]["entry"]=="dedup_texts"


def test_no_reference_data_in_model_request_and_manifest_before_call(tmp_path,monkeypatch):
    from evolab.generation.function_workflow import FunctionProvider
    calls=[]
    out=tmp_path/"out"
    def respond(self, request, call):
        calls.append(request)
        assert (out/"function_manifest.json").exists() and (out/"tests.json").exists()
        assert "reference" not in request["spec"] and "private" not in str(request)
        assert call["protocol_version"]==2
        assert request["examples"] == read(out,"tests.json")
        return read(FIXTURES,"unique.replay.json")["response"]
    monkeypatch.setattr(FunctionProvider,"_infer",respond)
    simulate(monkeypatch,out)
    assert generate(FIXTURES/"unique.json",out,args=["--local-model","sim.gguf"])==0
    assert len(calls)==1


def test_local_plan_and_export_roundtrip_near_size_limit(tmp_path,monkeypatch):
    # A compact, legal input can expand beyond the former read-back limit when indented.
    large=[["a"*48] for _ in range(256)]
    examples=[dict(inputs={"items":{},"key":str(i)},expected=large) for i in range(16)]
    spec=custom(result="list[list[str]]",examples=examples)
    original=draft(tmp_path,spec)
    assert cli.main(["plan","--verify",str(tmp_path/"draft"),"--expect",original["plan_sha256"]])==0


def test_reject_untrusted_data_in_clarification_markdown(tmp_path):
    draft(tmp_path, custom(unresolved=["[请确认](relative-link)"]),code=2)
    md=(tmp_path/"draft"/"plan.md").read_text(encoding="utf8")
    assert "- [请确认]" not in md


def test_model_cannot_add_assertions_to_a_bound_recording(tmp_path,monkeypatch):
    prohibit(monkeypatch)
    data=read(FIXTURES,"intervals.replay.json")
    data["response"]["tests"]=[]
    out=tmp_path/"attempt"
    assert generate(FIXTURES/"intervals.json",out,source=write(tmp_path/"bad.json",data))==2
    assert read(out,"report.json")["status"]=="invalid_response"


@pytest.mark.parametrize("entry",FAMILIES)
def test_independent_reference_properties(entry):
    from evolab.generation.function_spec import parse
    from evolab.generation.function_oracles import cases
    spec=parse(fixture(entry))
    public, private=cases(spec)
    assert len(private)==128 and len({digest(r.inputs) for r in public+private})==len(public)+128
    for case in public+private:
        values, =case.inputs.values()
        answer=case.expected
        if entry=="runs":
            assert all(n>0 for v,n in answer)
            assert [v for v,n in answer for _ in range(n)]==values
            assert all(a[0]!=b[0] for a,b in zip(answer,answer[1:]))
        elif entry=="unique":
            assert len(set(answer))==len(answer) and set(answer)==set(values)
            assert answer==sorted(set(values),key=values.index)
        else:
            def coverage(rows):
                return {x for a,b in rows for x in range(2*min(a,b),2*max(a,b)+1)}
            assert coverage(answer)==coverage(values)
            assert all(a<=b for a,b in answer)
            assert all(a[1]<b[0] for a,b in zip(answer,answer[1:]))


@pytest.mark.parametrize("family",FAMILIES)
def test_registered_chinese_text_starts_from_no_code(family,tmp_path,monkeypatch):
    data=fixture(family)
    folder=tmp_path/"natural"
    out=tmp_path/"code"
    seen=simulate(monkeypatch,out)
    assert cli.main(["plan","--requirement",data["requirement"],"--out",str(folder)])==0
    plan=read(folder)
    assert plan["planning"]["origin"]=="rules" and not seen
    assert plan["status"]=="awaiting_confirmation" and plan["assumptions"]==data["assumptions"]
    assert plan["examples"] and plan["requirement"]==data["requirement"]
    assert generate(folder,out,plan=plan,source=FIXTURES/(family+".replay.json"))==0
    assert len(seen)==2 and read(out,"report.json")["deliverable"]
    assert cli.main(["plan","--requirement",data["requirement"]+"同时写回文件。",
                     "--out",str(tmp_path/"other")])==2


def test_unconfirmed_example_origin_not_called_user_evidence(tmp_path):
    draft(tmp_path,custom(example_origin="model"),code=2)
    assert "仅人工样例" not in (tmp_path/"draft"/"plan.md").read_text(encoding="utf8")


def test_reference_rejects_invalid_intervals_before_docker(tmp_path,monkeypatch):
    prohibit(monkeypatch)
    data=fixture("intervals")
    data["examples"][0]["inputs"]={"intervals":[[1,2,3]]}
    d=write(tmp_path/"broken.json",data)
    assert cli.main(["plan","--function-spec",str(d),"--out",str(tmp_path/"invalid")])==2

"""EV-P09. Independent expectations and input-only proposals."""
import json
import pytest

from evolab import cli
from evolab.contracts import digest
from evolab.generation import function_oracles as refs, function_spec as contracts
from test_open_generation import FAMILIES, FIXTURES, fixture, generate, simulate, prohibit, read, write
from test_function_spec import custom


@pytest.fixture
def policy():
    from evolab.generation import oracle_policy
    return oracle_policy


@pytest.mark.parametrize("family", FAMILIES)
def test_public_layers_and_sealed_samples(policy, family):
    spec=contracts.parse(fixture(family))
    public, sealed, record=policy.freeze(spec)
    assert len(sealed)==128 and len(record["layers"])==len(public)
    assert {"human","boundary","metamorphic"}==set(record["layers"])
    assert record["reference"]==spec.reference and record["properties"]
    assert not set(digest(r.inputs) for r in public) & set(digest(r.inputs) for r in sealed)
    assert record==policy.freeze(spec)[2]
    assert record["suggestions"]==[]


@pytest.mark.parametrize("family,bad",[("runs",[[9,9]]),("unique",["wrong"]),("intervals",[[1,1]])])
def test_stop_even_when_reference_is_wrong_on_sealed_inputs(policy,family,bad,monkeypatch):
    spec=contracts.parse(fixture(family))
    item=refs.cases(spec)[1][5]
    original=refs.expected
    def broken(name,x):
        return bad if x==item.inputs[spec.args[0]] else original(name,x)
    monkeypatch.setattr(refs,"expected",broken)
    with pytest.raises(ValueError,match="oracle_conflict"):
        policy.freeze(spec)


@pytest.mark.parametrize("rows",[{},[],[{"events":[True]}],[{"events":[0],"expected":[]}],
                                 [{"events":[5]}]*2,[{"events":[]}],[{"events":[i]} for i in range(17)]])
def test_suggestions_cannot_supply_answers_or_change_quota(policy,rows):
    with pytest.raises(ValueError):
        policy.freeze(contracts.parse(fixture("runs")),rows)


def test_suggestions_require_an_independent_reference(policy):
    with pytest.raises(ValueError):
        policy.freeze(contracts.parse(custom()),[dict(items={},key="y")])
    spec=contracts.parse(custom(example_origin="model"))
    public, sealed, record=policy.freeze(spec)
    assert not public and not sealed and record["layers"]==[]


def test_suggestions_are_bound_verified_and_rechecked(tmp_path,monkeypatch):
    out=tmp_path/"gen"
    file=write(tmp_path/"suggestions.json",[{"events":[99,99,1,99]}])
    simulate(monkeypatch,out)
    assert generate(FIXTURES/"runs.json",out,source=FIXTURES/"runs.replay.json",args=["--suggestions",str(file)])==0
    manifest=read(out,"function_manifest.json")
    r=read(out,"report.json")
    assert r["public_layers"]["model_input"]=={"passed":1,"total":1}
    assert "模型建议输入" in (out/"report.md").read_text(encoding="utf8")
    assert manifest["policy"]["layers"][-1]=="model_input"
    assert read(out,"tests.json")[-1]["expected"]==[[99,2],[1,1],[99,1]]
    new=tmp_path/"retest"
    simulate(monkeypatch,new)
    assert cli.main(["generate","--recheck",str(out),"--out",str(new)])==0
    assert read(new,"function_manifest.json")==manifest
    prohibit(monkeypatch)
    manifest["policy"]["layers"][-1]="human"
    write(out/"function_manifest.json",manifest)
    assert cli.main(["generate","--recheck",str(out),"--out",str(tmp_path/"bad")])==2


def test_old_manifest_can_still_be_rechecked(tmp_path,monkeypatch):
    spec=contracts.parse(fixture("unique"))
    cases,private=refs.cases(spec)
    tests=[row.model_dump() for row in cases]
    src=read(FIXTURES,"unique.replay.json")["response"]["source"]
    import hashlib
    manifest=dict(version="typed-function-verify-v1",reference=spec.reference,
                  spec_sha256=digest(spec.model_dump()),tests_sha256=digest(tests),
                  private_sha256=digest([row.model_dump() for row in private]),private_count=128)
    write(tmp_path/"function_manifest.json",manifest)
    write(tmp_path/"spec.json",spec.model_dump())
    write(tmp_path/"tests.json",tests)
    write(tmp_path/"report.json",dict(acceptance_sha256=digest(manifest),
                                      candidate=dict(sha256=hashlib.sha256(src.encode()).hexdigest())))
    (tmp_path/"solution.py").write_bytes(src.encode())
    new=tmp_path/"recheck"
    simulate(monkeypatch,new)
    assert cli.main(["generate","--recheck",str(tmp_path),"--out",str(new)])==0
    assert read(new,"function_manifest.json")==manifest

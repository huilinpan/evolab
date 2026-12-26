"""No worker, model, or snapshot import. Exercise full compilation and ordered replies."""
from copy import deepcopy
import json

import pytest

from evolab import cli, repository as repo, repo_patch, repo_validation as rv
from evolab.contracts import digest
from test_inventory import snap, update
from test_repo_validation import CANDIDATE, TARGET, contents, copies


@pytest.mark.parametrize("body", [
    b"break\n    return items", b"continue\n    return items",
    b"return sorted(items,reverse=True,reverse=False)",
])
def test_compile_before_first_packet(copies, tmp_path, monkeypatch, capsys, body):
    source, stage = copies
    before = contents(source), contents(stage)
    candidate = tmp_path/"replacement.txt"
    candidate.write_bytes(CANDIDATE.read_bytes().splitlines()[0]+b"\n    "+body+b"\n")
    out = tmp_path/"record"
    monkeypatch.setattr(rv,"packet",lambda *_: pytest.fail("job for uncompilable patch"))
    assert cli.main(["repo","rehearse",str(source),"--stage",str(stage),"--target",TARGET,
                     "--candidate",str(candidate),"--simulate","matched","--out",str(out)]) == 2
    captured = capsys.readouterr()
    assert "invalid Python snapshot member inventory_counts.py at line" in captured.err
    assert "Traceback" not in captured.err and "simulation_complete" not in captured.out
    assert not out.exists() and before == (contents(source), contents(stage))


@pytest.mark.parametrize("name",["inventory_counts.py","report_workload.py","test_counts.py"])
@pytest.mark.parametrize("error",[b"break\n", b"# coding: latin-1\n"])
def test_all_snapshot_roles_checked(snap, tmp_path, name, error):
    update(snap, name, error+(snap/name).read_bytes())
    before = contents(snap)
    with pytest.raises(ValueError, match="invalid Python snapshot member"):
        repo.stage(snap, tmp_path/"stage")
    assert before == contents(snap) and not (tmp_path/"stage").exists()


def test_valid_loop_and_keyword_compile_without_import(snap, tmp_path):
    name = "test_counts.py"
    update(snap,name,b"# coding: utf8\nraise AssertionError('must never execute this module')\n")
    stage = tmp_path/"stage"
    repo.stage(snap, stage)
    body = b"\n    for n in queries:\n        if n:\n            break\n    return sorted(items,reverse=True)\n"
    patch = CANDIDATE.read_bytes().splitlines()[0]+body
    data = rv.rehearse(snap,stage,TARGET,patch,"matched")
    assert data["verdict.json"]["status"] == "simulation_complete"
    assert data["verdict.json"]["executed"] is False


@pytest.fixture
def matched(copies):
    source, stage = copies
    data = rv.rehearse(source,stage,TARGET,CANDIDATE.read_bytes(),"matched")
    _, _, projects = repo_patch.build(source,stage,TARGET,CANDIDATE.read_bytes())
    return data["plan.json"], projects, data["observations.json"]


@pytest.mark.parametrize("field,value", [
    ("ordinal",True), ("instance","simulated-0"), ("instance","  "), ("simulated_cleanup",1),
    ("timeout",0), ("timeout",True), ("response",None), ("request_sha256","a"*64),
    ("side","trial"), ("action","tests"), ("extra",None)
])
def test_invalid_observation_binding(matched,field,value):
    plan, projects, rows = matched
    rows[1][field] = value
    with pytest.raises(ValueError, match="step 2"):
        rv._assess(plan, projects, rows)


@pytest.mark.parametrize("failure,reason",[
    ("cleanup", "cleanup_unverified"), ("timeout", "timeout"), ("type","trial_invalid_type"),
    ("changed","behavior_changed"), ("exception","trial_exception")
])
def test_first_failure_is_terminal(matched, monkeypatch, failure, reason):
    plan, projects, rows = matched
    row = rows[3]
    if failure in ("cleanup","timeout"):
        row.update(timeout=True,response=None,simulated_cleanup=failure!="cleanup")
    elif failure == "exception":
        row["response"] = dict(status="error",error="TypeError")
    else:
        row["response"]["value"][0] = [False if failure=="type" else 1]
    real_packet = rv.packet
    def guarded(plan,projects,index):
        assert index <= 3
        return real_packet(plan,projects,index)
    monkeypatch.setattr(rv, "packet", guarded)
    assert rv._assess(plan, projects, rows[:4]) == (rows[:4],reason)
    with pytest.raises(ValueError, match="after stop"):
        rv._assess(plan, projects, rows)
    with pytest.raises(ValueError, match="incomplete"):
        rv._assess(plan, projects, rows[:3])


def test_replay_requires_named_scenario_even_after_consistent_rewrite(copies,tmp_path):
    source,stage = copies
    record = tmp_path/"record"
    data = rv.rehearse(source,stage,TARGET,CANDIDATE.read_bytes(),"matched")
    rows = data["observations.json"]
    rows[0]["response"]["value"][0]["tests"] = 2
    rows[4]["response"] = deepcopy(rows[0]["response"])
    data["verdict.json"]["evidence_sha256"] = digest([data["plan.json"],rows])
    rv.save(record,data,source,stage)
    with pytest.raises(ValueError,match="evidence mismatch"):
        rv.replay(source,stage,record)
    path = record/"observations.json"
    path.write_text(json.dumps(rows).replace('"ordinal": 0','"ordinal": 2, "ordinal": 0'),"utf8")
    with pytest.raises(ValueError,match="duplicate JSON field"):
        rv.replay(source,stage,record)

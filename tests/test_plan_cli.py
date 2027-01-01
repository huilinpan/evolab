"""An external confirmation binds the reviewed draft, not just a task name."""
import json

import pytest

from evolab import cli
from evolab.contracts import digest
from evolab.generation import proposals
from evolab.runner import docker
from test_generation import read
from test_generation_cycle import simulate
from test_generation_next import GOOD, replay
from test_providers import TEXT, recorded


def draft(folder, *opts, text="相邻去重", code=0):
    args = ["plan", "--out", str(folder), *map(str, opts)]
    if text is not None:
        args += ["--requirement", text]
    assert cli.main(args) == code
    return read(folder, "plan.json")


def generate(folder, dest, confirm, *opts):
    args = ["generate", "--from-plan", str(folder), "--out", str(dest), *map(str, opts)]
    if confirm is not None:
        args.extend(["--confirm", confirm])
    return cli.main(args)


def prevent(monkeypatch):
    def fail(*a, **kw):
        pytest.fail("unconfirmed input reached provider or runner")
    monkeypatch.setattr(docker.DockerRunner, "doctor", fail)
    monkeypatch.setattr(proposals.Provider, "propose", fail)


@pytest.mark.parametrize("plan_replay,code_replay", [(False, True), (True, False), (True, True)])
def test_cross_source_and_recheck(tmp_path, monkeypatch, plan_replay, code_replay):
    seen = simulate(monkeypatch)
    options = ["--planner-replay", recorded(tmp_path/"input.json")] if plan_replay else []
    p, out = tmp_path/"plan", tmp_path/"code"
    d = draft(p, *options, text=TEXT if plan_replay else "相邻去重")
    assert not seen and d["plan_sha256"] in (p/"plan.md").read_text(encoding="utf8")
    assert read(p, "calls.json") == d["planning"]
    source = ["--replay", replay(tmp_path/"r.json", GOOD)] if code_replay else []
    assert generate(p, out, d["plan_sha256"], "--auto-repair", *source) == 0
    ref = read(out, "plan_ref.json")
    assert ref["plan_sha256"] == d["plan_sha256"] and ref["revision"] == 1
    assert ref["spec_sha256"] == read(out)["spec_sha256"] == digest(d["spec"])
    assert ref["planning"]["replays"] == int(plan_replay)
    assert read(out)["provider"]["replays"] == int(code_replay)
    assert read(out)["candidate"]["origin"] == ("replay" if code_replay else "rule_codegen")
    assert len(seen) == 2 and read(out)["repair_rounds"] == 0
    assert cli.main(["generate","--recheck",str(out),"--out",str(tmp_path/"recheck")]) == 0


@pytest.mark.parametrize("change", ["absent", "different", "spec", "examples", "summary", "calls",
                                     "malformed", "forged", "repeated", "self"])
def test_fail_closed_before_coding(tmp_path, monkeypatch, change, capsys):
    prevent(monkeypatch)
    folder = tmp_path/"draft"
    d = draft(folder)
    confirm = d["plan_sha256"]
    path = folder/"plan.json"
    if change == "absent":
        confirm = None
    elif change == "different":
        confirm = draft(tmp_path/"alt", text="事件编号相邻去重")["plan_sha256"]
    elif change == "summary":
        (folder/"plan.md").write_bytes(b"fake")
    elif change == "calls":
        (folder/"calls.json").write_bytes(b"{}")
    elif change == "malformed":
        path.write_bytes(b"[]")
    elif change == "repeated":
        path.write_bytes(b'{"revision":99,'+path.read_bytes()[1:])
    else:
        if change == "spec":
            d["spec"]["entry"] = "rank_customers"
        elif change == "self":
            d["confirmed"] = True
        else:
            d["examples"][0]["expected"] = []
        if change == "forged":
            d.pop("plan_sha256")
            confirm = d["plan_sha256"] = digest(d)
        path.write_text(json.dumps(d), encoding="utf8")
    assert generate(folder, tmp_path/"out", confirm, "--replay", "unused") == 2
    assert "confirmation_rejected" in capsys.readouterr().err
    assert not (tmp_path/"out").exists()


def test_revision_and_stale_rejection(tmp_path,monkeypatch):
    prevent(monkeypatch)
    a,b,c = (tmp_path/k for k in ("a","b","c"))
    old = draft(a,text="事件编号去重",code=2)
    assert generate(a,tmp_path/"out",old["plan_sha256"]) == 2
    snapshot = (a/"plan.json").read_bytes()
    current = draft(b,"--revise",a,"--answer","相邻去重，非连续重复保留。",text=None)
    assert current["revision"] == 2 and current["previous_sha256"] == old["plan_sha256"]
    assert (a/"plan.json").read_bytes() == snapshot
    newer = draft(c,"--revise",b,"--answer","相邻去重",text=None)
    assert newer["revision"] == 3
    assert generate(b,tmp_path/"stale",current["plan_sha256"]) == 2
    assert generate(c,tmp_path/"wrong",current["plan_sha256"]) == 2
    assert cli.main(["plan","--revise",str(a),"--answer","相邻去重","--out",str(tmp_path/"stale")]) == 2


def test_missing_engine_and_bad_flags(tmp_path,monkeypatch):
    prevent(monkeypatch)
    d = draft(tmp_path/"p","--planner-local-model",tmp_path/"absent.gguf",code=2)
    assert d["status"] == "model_unavailable" and not d["planning"]["requests"]
    assert cli.main(["generate","--requirement","相邻去重","--confirm","0"*64,"--out",str(tmp_path/"x")]) == 2
    assert cli.main(["plan","--requirement","相邻去重","--answer","yes","--out",str(tmp_path/"y")]) == 2
    assert cli.main(["plan","--revise",str(tmp_path/"p"),"--out",str(tmp_path/"z")]) == 2
    assert not any((tmp_path/k).exists() for k in "xyz")


def test_read_only_plan_verification_and_external_digest(tmp_path, monkeypatch):
    prevent(monkeypatch)
    path = recorded(tmp_path/"in.json")
    p = tmp_path/"plan"
    d = draft(p, "--planner-replay", path, text=TEXT)
    path.write_text("retired")
    monkeypatch.setattr(proposals.Planner, "plan", lambda *a: pytest.fail("review made a fresh request"))
    files = {f.name:f.read_bytes() for f in p.iterdir()}
    args = ["plan", "--verify", str(p), "--expect"]
    assert cli.main(args+[d["plan_sha256"]]) == 0
    assert cli.main(args+["0"*64]) == 2
    assert files == {f.name:f.read_bytes() for f in p.iterdir()}
    assert cli.main(args+[d["plan_sha256"], "--answer", "test"]) == 2


def test_rule_revision_can_resolve_an_explicit_conflict(tmp_path,monkeypatch):
    prevent(monkeypatch)
    a, b = tmp_path/"a", tmp_path/"b"
    old = draft(a, text="排除取消订单，按净消费额排名，同时不扣退款，取前 2 名，同额按客户编号升序。", code=2)
    assert old["unresolved"] == ["metric"]
    updated = draft(b, "--revise", a, "--answer", "按实付总额", text=None)
    assert updated["fields"]["metric"] == "paid" and updated["fields"]["k"] == 2
    assert updated["requirement"] == old["requirement"] and updated["answers"] == ["按实付总额"]

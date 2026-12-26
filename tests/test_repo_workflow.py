"""Synthetic branch checks only. No project import, Docker, or historical performance."""
from contextlib import contextmanager, nullcontext
from base64 import b64decode, b64encode
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from evolab import benchmark, preparation, repo_adapters as a, repo_workflow as flow
from evolab.contracts import digest
from evolab.runner import docker, session, supervisor
from support import simulated_probe
from test_live_evidence import event

ORDERS = Path(__file__).resolve().parents[1] / "plans/repo-sample"


@pytest.fixture
def args(tmp_path, monkeypatch):
    def forbid(*args, **kwargs):
        pytest.fail("unexpected live operation")
    monkeypatch.setattr(docker, "_docker", forbid)
    monkeypatch.setattr(supervisor, "ready", simulated_probe)
    monkeypatch.setattr(supervisor, "run", forbid)
    monkeypatch.setattr(session, "_attached", forbid)
    monkeypatch.setattr(benchmark, "exclusive", nullcontext)
    monkeypatch.setattr(preparation, "package", lambda _: dict(wheel_sha256="synthetic"))
    return SimpleNamespace(snapshot=ORDERS, operation="optimize", project="orders", wheel=None,
                           workload=None, out=tmp_path/"batch", candidate=None, reason=None)


def setup_gate(args, monkeypatch, fault):
    p, plan, _ = flow.prepare(args, None, "2026-12-24")
    targets = p.metadata["candidates"]
    rows = [dict(target=k, calls=1, own_ns=11, cumulative_ns=13) for k in targets]
    if fault == "cold":
        rows[0].update(calls=0, own_ns=0, cumulative_ns=0)
    tests = [dict(p.contract["tests"][0], succeeded=p.metadata["test_ids"])]
    outputs, report = p.contract["outputs"], p.expected["report"]
    values = [tests, dict(output=report, rows=rows), outputs, deepcopy(outputs), deepcopy(tests), report, report]
    if fault == "wrong":
        values[3][1][0] = False
    if fault == "tests":
        values[4][0]["passed"] = False
        values[4][0]["succeeded"].pop()
    calls = []

    def run(raw, image):
        i = len(calls)
        assert raw == flow.wire(p, i)
        assert not {"oracle", "expected", "baseline", "trial"} & json.loads(raw).keys()
        calls.append(i)
        e = event(i, dict(status="ok", value=values[i]))
        if fault == "cleanup" and i == 2:
            e["removed"] = False
        if fault == "timeout" and i == 1:
            e["exchange"]["timed_out"] = True
        return e
    monkeypatch.setattr(supervisor, "run", run)
    return calls, p


@pytest.mark.parametrize("fault,n,reason", [
    ("cold", 2, "no_matching_hotspot"), ("timeout", 2, "timeout"),
    ("cleanup", 3, "cleanup_unverified"), ("wrong", 4, "oracle_mismatch"),
    ("tests", 5, "tests_failed")])
def test_stopped_prefix(args, monkeypatch, fault, n, reason):
    calls, _ = setup_gate(args, monkeypatch, fault)
    r = flow.run(args)
    assert r["reason"] == reason and len(calls) == n and not r["phases"]
    assert not (args.out / "calibration.json").exists()
    assert r["cleanup_verified"] == (fault != "cleanup")
    assert r["rollback"]["before"] == r["rollback"]["restored"]
    assert r["status"] == {"cold": "keep_original", "timeout": "inconclusive",
                           "cleanup": "inconclusive"}.get(fault, "rejected")
    page = (args.out / "report.html").read_text("utf8")
    assert 'href="#diff"' in page and digest(r) in page
    if fault == "wrong":
        assert "orders[1]" in page
    if fault == "tests":
        assert "未记录通过" in page and "test_pipeline" in page
    (args.out/"retest.json").write_text("{}")
    with pytest.raises(ValueError, match="unexpected"):
        flow.review(args, args.out, digest(r))


@pytest.mark.parametrize("fault,n,reason", [
    ("slow_entry", 6, "report_insufficient"), ("guard", 6, "guard_regression"),
    ("noise", 2, "noise_stop"), ("timeout", 2, "measurement_failure"),
    ("not_removed", 2, "measurement_failure"), ("pass", 6, None)])
def test_timer_and_replay(args, monkeypatch, fault, n, reason):
    _, p = setup_gate(args, monkeypatch, None)
    opened = []

    @contextmanager
    def attached(job, *unused, repository_receipt):
        i = len(opened)
        opened.append(i)
        assert job["project"] == p.projects["baseline" if i < 2 or i % 2 == 0 else "trial"]
        receipt = repository_receipt
        receipt["instance"] = f"{i+100:064x}"

        def request(cmd):
            key = cmd["load"]
            ns = 60_000_000
            if fault == "timeout" and i == 1:
                raise session.Rejected("timeout")
            if i % 2 and (i > 1 or fault == "noise"):
                ns = 30_000_000
                if key == {"slow_entry": "report", "guard": "repeated_queries"}.get(fault):
                    ns = 80_000_000
            return [p.expected[key]] * cmd["repeats"], ns
        try:
            yield SimpleNamespace(request=request)
            receipt["clean_exit"] = True
        finally:
            if fault == "not_removed" and i == 1:
                raise session.CleanupFailure("synthetic")
            receipt["removed"] = True

    monkeypatch.setattr(session, "_attached", attached)
    r = flow.run(args)
    assert len(opened) == n and r["reason"] == reason and not r["adopted"]
    assert r["cleanup_verified"] == (fault != "not_removed")
    if n == 2:
        assert not (args.out/"screen.json").exists() and r["status"] == "inconclusive"
    else:
        assert r["status"] == ("recommend_review" if fault == "pass" else "keep_original")
    if fault == "timeout":
        assert r["failure"] == "timeout"
    if fault == "pass":
        file = args.out/"retest.json"
        evidence = json.loads(file.read_bytes())
        evidence["samples"][-1]["ns"] += 1
        file.write_text(json.dumps(evidence))
        with pytest.raises(ValueError, match="evidence mismatch"):
            flow.review(args, args.out, digest(r))


@pytest.mark.parametrize("name", ["patch.diff", "report.html", "replacement.txt", "plan.json"])
def test_unavailable_and_manual_export(args, monkeypatch, name):
    def down():
        raise docker.Unavailable("offline")
    monkeypatch.setattr(supervisor, "ready", down)
    args.candidate = args.out.parent/"manual.txt"
    args.reason = "<script>alert(1)</script>"
    args.candidate.write_bytes(a.opt.propose(ORDERS))
    r = flow.run(args)
    assert r["origin"] == "manual" and r["reason"] == "runner_unavailable" and not r["steps"]
    assert args.reason not in (args.out/"report.html").read_text("utf8")
    with pytest.raises(ValueError):
        flow.review(args, args.out, "0"*64)
    (args.out/name).write_text("{}")
    with pytest.raises(ValueError):
        flow.review(args, args.out, digest(r))


def test_pins_and_protected_files(args):
    args.workload = "encode_then_parse"
    with pytest.raises(ValueError, match="wrong workload"):
        flow.run(args)
    args.workload = None
    args.plan_expect = "0"*64
    with pytest.raises(ValueError, match="unexpected proposal"):
        flow.run(args)
    for origin in ("synthetic", "historical_model", "unknown"):
        with pytest.raises(ValueError):
            flow.prepare(args, a.Proposal(origin, b"anything", "fixture"), "2026-12-24")
    args.project = "roman-5.1"
    args.snapshot = ORDERS/"test_counts.py"
    with pytest.raises(ValueError, match="pinned"):
        flow.run(args)
    assert not args.out.exists()


def synthetic_release(path):
    tests = "class Suite:\n" + "".join(f"    def test_{i}(self): pass\n" for i in range(8))
    return {"src/roman.py": b"def fromRoman(s: str, special_case: bool = True):\n    return 11\n",
            "src/tests.py": tests.encode(), "COPYRIGHT.txt": b"sample", "LICENSE.txt": b"sample"}


def parser(body):
    return a.Proposal("manual", ("def fromRoman(s: str, special_case: bool = True):\n    " + body).encode(),
                      "synthetic fixture")


@pytest.mark.parametrize("body", ["break", "import tests", "return 0\n\ndef test():\n    pass",
                                  "return 0\n    global x", "return 0\n    tests = __import__('tests')"])
def test_roman_rejects_unscoped_changes(monkeypatch, body):
    monkeypatch.setattr(a, "release", synthetic_release)
    with pytest.raises(ValueError):
        a.roman(None, parser(body), "2026-12-24")


def test_roman_second_hotspot_and_typed_oracle(monkeypatch):
    monkeypatch.setattr(a, "release", synthetic_release)
    p = a.roman(None, parser("return 0"), "2026-12-24")
    assert p.timer == ["bridge", "parse_many"] and p.packet(3)["project"]["workload"] == ["bridge", "coverage"]
    assert [a.numeral(i) for i in (0,4,99,944,4999)] == ["N","IV","XCIX","CMXLIV","MMMMCMXCIX"]
    rows = [dict(target=k, calls=5000, own_ns=1, cumulative_ns=i+1)
            for i, k in enumerate(p.metadata["candidates"])]
    step = dict(action="profile")
    reply = dict(status="ok", value=dict(output=p.expected["report"], rows=rows))
    assert flow.check(p, step, reply, {}) == "no_matching_hotspot"
    assert step["ranking"][0]["target"][1] == "toRoman"
    rows[0]["cumulative_ns"] = 3
    assert flow.check(p, step, reply, {}) is None
    base = dict(p.contract, boundary=[["int", 0]] * 52)
    changed = json.loads(json.dumps(base))
    assert p.check_contract(changed, base) is None
    changed["boundary"][2] = ["int", False]
    assert p.check_contract(changed, base) == "boundary[2]"
    changed["upper"][1] = True
    assert p.check_contract(changed, base) == "upper[1]"
    assert "expected" not in p.packet(1)


@pytest.mark.parametrize("step,detail", [(4,"tests"), (6,"cleanup"), (None,"unexpected stage file")])
def test_review_first_changed_step(args, monkeypatch, step, detail):
    setup_gate(args, monkeypatch, None)
    def fail_timer(*args, **kwargs):
        raise docker.Unavailable("no timer")
    monkeypatch.setattr(session, "_attached", fail_timer)
    r = flow.run(args)
    assert len(r["steps"]) == 7
    if step is None:
        (args.out/"extra.txt").write_text("extra")
    else:
        file = args.out / f"gate-{step}.json"
        data = json.loads(file.read_bytes())
        if step == 4:
            exchange = data["event"]["exchange"]
            body = json.loads(b64decode(exchange["protocol_b64"]))
            body["response"]["value"][0]["succeeded"].pop()
            exchange["protocol_b64"] = b64encode(json.dumps(body).encode()).decode()
        else:
            data["event"]["cleanup_instance"] = "a"*64
        file.write_text(json.dumps(data))
    with pytest.raises(ValueError) as failure:
        flow.review(args, args.out, digest(r))
    assert detail in str(failure.value)
    if step is not None:
        assert f"step {step+1}" in str(failure.value) and file.name in str(failure.value)

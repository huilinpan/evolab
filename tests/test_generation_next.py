"""V1.5b. Static checks and simulated transports never load submitted Python."""
import json
import sys
from types import SimpleNamespace

import pytest

from evolab import cli
from evolab.generation import acceptance, codegen, proposals
from evolab.generation.spec import CollapseSpec, RankingSpec, parse_requirement
from evolab.runner import docker
from test_generation import NET, read, ready, transport

EVENTS = "我有一串事件编号，连续重复的只保留第一个，其他位置再次出现的要保留"
GOOD = """def collapse_runs(events):
    return [v for i, v in enumerate(events) if i == 0 or v != events[i-1]]
"""
GLOBAL = """def collapse_runs(events):
    return list(dict.fromkeys(events))
"""
EMPTY = "def collapse_runs(events):\n    return []\n"
RANK = """def rank_customers(orders, customers):
    totals = dict.fromkeys(customers, 0)
    for owner, amount, state in orders:
        if state != 'cancelled' and owner in totals:
            totals[owner] += amount
    return sorted(totals, key=lambda c: (-totals[c], c))[:2]
"""


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


def replay(path, *sources, task="collapse_runs"):
    return save(path, {"version": 1, "task": task, "responses": [
        {"source": s} if isinstance(s, str) else s for s in sources]})


def command(folder, mode, *extra, text=EVENTS, source=None, code=0):
    args = [mode, "--out", str(folder), *extra]
    if text is not None:
        args += ["--requirement", text]
    if source is not None:
        file = folder.with_suffix(".py")
        file.write_bytes(source.encode())
        args += ["--source", str(file)]
    assert cli.main(args) == code
    if source is not None:
        assert file.read_bytes() == source.encode()
    return read(folder)


@pytest.mark.parametrize("text", [
    EVENTS, "事件编号相邻去重，非连续重复保留。", "连续重复的事件编号只保留第一次", "相邻去重",
    "请把连续相同的事件只保留一个，非相邻重复要保留。",
])
def test_new_contract(text):
    decision = parse_requirement(text)
    assert decision.status == "ready" and decision.spec == CollapseSpec()
    spec = decision.spec
    plan = acceptance.make_plan(spec)
    assert plan == acceptance.make_plan(spec) and len(plan.holdout) == 128
    assert plan.public[0].inputs.events == (4, 4, 1, 4, 4)
    assert plan.public[0].expected == (4, 1, 4)
    assert any(not case.inputs.events for case in plan.public)
    assert any(min(case.inputs.events, default=0) < 0 for case in plan.public)
    assert len({case.inputs for case in plan.holdout}) >= 120
    for case in (*plan.public, *plan.properties, *plan.holdout):
        events = case.inputs.events
        assert case.expected == tuple(x for i, x in enumerate(events) if not i or x != events[i-1])
        assert all(a != b for a, b in zip(case.expected, case.expected[1:]))
    assert codegen.check_source(codegen.generate(spec), spec)
    with pytest.raises(ValueError):
        codegen.check_source(RANK, spec)


@pytest.mark.parametrize("text,status", [
    ("将事件编号去重", "needs_clarification"),
    ("相邻去重，同时全局去重", "needs_clarification"),
    (EVENTS + "，然后按编号排序", "unsupported"),
    ("事件编号全局去重", "unsupported"),
    ("相邻去重并发送至服务器", "unsupported"),
])
def test_event_ambiguity_cannot_request_or_start(tmp_path, monkeypatch, text, status):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("probe"))
    out = tmp_path / "out"
    report = command(out, "generate", "--replay", "missing.json", text=text, code=2)
    assert report["status"] == status and report["questions"]
    assert {x.name for x in out.iterdir()} == {"report.md", "report.json"}


@pytest.mark.parametrize("changes,status", [
    ({"examples": [{"events": [1], "expected": [True]}]}, "invalid_spec"),
    ({"examples": [{"events": [True], "expected": [1]}]}, "invalid_spec"),
    ({"examples": [{"events": [1, 2, 1], "expected": [1, 2]}]}, "invalid_spec"),
    ({"examples": [{"events": [1]*257, "expected": [1]}]}, "invalid_spec"),
    ({"examples": [{"events": [1], "expected": [1]}]*17}, "invalid_spec"),
    ({"examples": [{"events": [1]}]}, "invalid_spec"),
    ({"examples": [{"events": [1], "expected": [1], "run": 1}]}, "invalid_spec"),
    ({"example_origin": "model"}, "draft"),
    ({"entry": "untrusted"}, "invalid_spec"),
    ({"task": "other"}, "unsupported"),
    ({"k": 1}, "invalid_spec"),
    ({"imports": ["sys"]}, "invalid_spec"),
])
def test_import_fail_closed(tmp_path, monkeypatch, changes, status):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("probe"))
    data = dict(task="collapse_runs", examples=[dict(events=[1, 1], expected=[1])]) | changes
    report = command(tmp_path / "out", "generate", "--spec", save(tmp_path/"in.json", data),
                     text=None, code=2)
    assert report["status"] == status and report["questions"] and not report["deliverable"]


@pytest.mark.parametrize("source", [GOOD, GLOBAL, EMPTY])
def test_review_without_docker_never_repairs(tmp_path, monkeypatch, source):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: {"status": "runner_unavailable"})
    out = tmp_path / "review"
    report = command(out, "review", source=source, code=2)
    assert report["status"] == "runner_unavailable" and not list(out.rglob("*.py"))
    assert report["candidate"]["origin"] == "local_candidate" and not report["deliverable"]
    assert not report["findings"]


def test_failed_static_check_does_not_invoke_model(tmp_path, monkeypatch):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("probe"))
    report = command(tmp_path/"review", "review", source="import sys\n"+GOOD, code=1)
    assert report["status"] == "invalid_source" and report["static"]["reason"]
    assert report["findings"][0]["basis"] == "static"


@pytest.mark.parametrize("bad", [
    {"source": GOOD, "tests": []}, {"source": GOOD, "expected": [0]},
    {"source": GOOD, "permissions": "admin"}, {"source": GOOD, "origin": "local_model"},
    {"source": "x"*12001}, {"source": False}, {"source": ""},
])
def test_candidate_only_protocol(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("probe"))
    out = tmp_path / "gen"
    report = command(out, "generate", "--replay", replay(tmp_path/"r.json", bad), code=2)
    assert report["status"] == "invalid_response" and not (out/"solution.py").exists()


def test_no_model_or_replay_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("probe"))
    missing = tmp_path / "absent.gguf"
    report = command(tmp_path/"no_model", "generate", "--local-model", str(missing), code=2)
    assert report["status"] == "model_unavailable" and report["provider"]["requests"] == 0
    assert str(tmp_path) not in str(report)
    wrong = replay(tmp_path/"wrong.json", RANK, task="rank_customers")
    report = command(tmp_path/"wrong", "generate", "--replay", wrong, code=2)
    assert report["status"] == "replay_miss" and not report["deliverable"]


def test_local_adapter_request_projection(tmp_path, monkeypatch):
    seen = []

    class FakeLlama:
        def __init__(self, **params):
            assert params["model_path"].endswith(".gguf")

        def create_chat_completion(self, **params):
            seen.append(json.loads(params["messages"][-1]["content"]))
            return {"choices": [{"message": {"content": json.dumps({"source": GOOD})},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 121, "completion_tokens": 12}}

    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=FakeLlama, __version__="test"))
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: {"status": "runner_unavailable"})
    model = tmp_path / "local.gguf"
    model.write_bytes(b"GGUFtest")
    report = command(tmp_path/"run", "generate", "--local-model", str(model), code=2)
    assert report["provider"]["requests"] == 1 and report["provider"]["origin"] == "local_model"
    assert report["provider"]["calls"][0]["usage"] == {"prompt_tokens": 121, "completion_tokens": 12}
    assert set(seen[0]) == {"spec", "examples", "format"}
    assert seen[0]["examples"] == read(tmp_path/"run", "tests.json")
    assert "holdout" not in str(seen) and EVENTS not in str(seen)
    assert report["status"] == "runner_unavailable"


def test_private_failure_never_reaches_repair(tmp_path, monkeypatch):
    monkeypatch.setattr(docker.DockerRunner, "doctor", ready)
    phases = []

    def simulate(worker, payload):
        req = json.loads(payload)
        assert set(req) == {"source", "inputs"} and "collapse_runs" in worker
        phases.append(len(req["inputs"]))
        rows = []
        for item in req["inputs"]:
            assert set(item) == {"events"}
            e = item["events"]
            value = [x for i, x in enumerate(e) if not i or x != e[i-1]]
            rows.append(dict(kind="list", mutated=False, value=value))
        if len(phases) == 2:
            rows[-1]["value"] = [876543210]
        return transport(stdout=json.dumps(dict(status="ok", rows=rows)))

    monkeypatch.setattr(docker, "_container", simulate)
    out = tmp_path/"sealed"
    report = command(out, "repair", "--replay", "missing.json", source=GOOD, code=1)
    assert len(phases) == 2 and report["stop"] == "holdout_failed"
    assert report["provider"]["requests"] == 0 and not report["findings"]
    assert not any("876543210" in p.read_text(encoding="utf-8") for p in out.rglob("*") if p.is_file())


def test_event_wrong_answer_uses_task_neutral_message(tmp_path, monkeypatch):
    monkeypatch.setattr(docker.DockerRunner, "doctor", ready)

    def simulate(worker, payload):
        rows = [dict(kind="list", mutated=False, value=[]) for _ in json.loads(payload)["inputs"]]
        return transport(stdout=json.dumps(dict(status="ok", rows=rows)))

    monkeypatch.setattr(docker, "_container", simulate)
    report = command(tmp_path/"review", "review", source=EMPTY, code=1)
    assert "客户" not in report["reason"]
    assert "客户" not in (tmp_path/"review"/"report.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("fault", ["timeout", "output_limit", "memory_limit", "protocol_error"])
def test_transport_stops_repair(tmp_path, monkeypatch, fault):
    monkeypatch.setattr(docker.DockerRunner, "doctor", ready)
    monkeypatch.setattr(docker, "_container", lambda *_: transport(status=fault))
    report = command(tmp_path/"out", "repair", "--replay", "missing.json", source=GLOBAL, code=2)
    assert report["status"] == fault and report["provider"]["requests"] == 0


@pytest.mark.parametrize("text,source", [(EVENTS, GOOD), (NET, RANK)])
def test_review_accepts_exported_contract(tmp_path, monkeypatch, text, source):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: {"status": "runner_unavailable"})
    export = tmp_path / "gen"
    before = command(export, "generate", text=text, code=2)
    report = command(tmp_path/"review", "review", "--spec", str(export/"spec.json"),
                     source=source, text=None, code=2)
    assert report["status"] == "runner_unavailable" and report["spec_sha256"] == before["spec_sha256"]


def test_recheck_preserves_review_probes(tmp_path, monkeypatch):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: {"status": "runner_unavailable"})
    out = tmp_path / "repair"
    report = command(out, "repair", source=GOOD, code=2)
    again = command(tmp_path/"again", "generate", "--recheck", str(out), text=None, code=2)
    assert again["properties"]["total"] == report["properties"]["total"]


def test_repair_projection_and_private_stop(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(docker.DockerRunner, "doctor", ready)

    def reply(self, request, call):
        seen.append(request)
        return {"source": GOOD}

    def simulate(worker, payload):
        req = json.loads(payload)
        rows = []
        for item in req["inputs"]:
            e = item["events"]
            value = [x for i, x in enumerate(e) if not i or x != e[i-1]]
            if req["source"] == GLOBAL:
                value = list(dict.fromkeys(e))
            if len(req["inputs"]) == 128:
                value = [516283709]
            rows.append(dict(kind="list", mutated=False, value=value))
        return transport(stdout=json.dumps(dict(status="ok", rows=rows)))

    monkeypatch.setattr(proposals.Provider, "_infer", reply)
    monkeypatch.setattr(docker, "_container", simulate)
    report = command(tmp_path/"run", "repair", "--local-model", "mock.gguf", source=GLOBAL, code=1)
    request, = seen
    assert set(request) == {"format", "spec", "source", "public_failure"}
    assert request["source"] == GLOBAL and request["public_failure"]["minimal"]
    assert report["stop"] == "holdout_failed"
    assert "516283709" not in str(report) + str(request)


def test_safe_optional_annotations():
    assert codegen.check_source(GOOD.replace("(events):", "(events: list[int]) -> list[int]:"), CollapseSpec())
    with pytest.raises(ValueError):
        codegen.check_source(GOOD.replace("(events):", "(events: list[str]):"), CollapseSpec())
    with pytest.raises(ValueError):
        codegen.check_source(GOOD.replace("(events):", "(events: abs(5)):"), CollapseSpec())


def test_malformed_model_result_does_not_leak_request(tmp_path, monkeypatch):
    class Broken:
        def __init__(self, **kwargs):
            pass

        def create_chat_completion(self, **kwargs):
            raise ValueError("private model error")

    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=Broken, __version__="test"))
    path = tmp_path / "mock.gguf"
    path.write_bytes(b"GGUFtest")
    report = command(tmp_path/"error", "generate", "--local-model", str(path), code=2)
    assert report["status"] == "model_error" and report["provider"]["requests"] == 1
    assert "private model error" not in str(report)

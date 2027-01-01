"""Hand-checked fixtures. No candidate is loaded or evaluated by these tests."""
import ast
import json
from hashlib import sha256

import pytest

from evolab import cli
from evolab.benchmarks.tasks import task_of
from evolab.contracts import ExecutionResult
from evolab.generation import acceptance
from evolab.generation import codegen
from evolab.generation.spec import MAX_K, MAX_TEXT, RankingSpec, parse_requirement
from evolab.runner import docker
from support import simulated_probe

NET = "排除取消订单，按净消费额取前 2 名，同额按客户编号升序。"
PAID = "排除取消订单，按实付总额排名，不扣退款，取前 2 名，同额按客户编号升序。"
FOUR = NET.replace("2", "4")
ALIAS = "同额按客户编号升序，剔除已取消订单，扣除退款后按消费额取前2名。"
TWO = [[1, 3], [2, 5], [3, 2], [4, 7], [], [8, 5]]
REQUESTS = [
    (NET, "net", 2, TWO),
    (PAID, "paid", 2, [[1, 2], [2, 5], [3, 1], [4, 7], [], [8, 5]]),
    (FOUR, "net", 4, [[1, 3, 2, 4], [2, 5, 8], [3, 2, 4, 1], [4, 7, 9], [], [8, 5, 4]]),
    (ALIAS, "net", 2, TWO),
]
BAD = [
    ("排除取消订单，帮我排一下客户消费榜，同额按客户编号升序。", "needs_clarification", "missing", ["metric", "k"]),
    ("排除取消订单，按净消费额排名，同时不扣退款，取前 2 名，同额按客户编号升序。",
     "needs_clarification", "conflict", ["metric"]),
    (NET.replace("2", "0"), "invalid_spec", "invalid", ["k"]),
    ("请帮我开发一个带登录功能的网页。", "unsupported", None, []),
    (NET + "再按地区分组。", "unsupported", None, []),
]


def read(directory, name="report.json"):
    return json.loads((directory / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("text,metric,k,answers", REQUESTS)
def test_hand_checked_oracle_and_spec(text, metric, k, answers):
    decision = parse_requirement(text)
    assert decision.status == "ready" and not decision.questions
    assert decision.spec == RankingSpec(metric=metric, k=k)
    assert "int" in decision.spec.orders_type and "int" in decision.spec.customers_type
    plan = acceptance.make_plan(decision.spec)
    assert [c.id for c in plan.public] == list("ABCDEF")
    assert [list(c.expected) for c in plan.public] == answers
    assert len(plan.holdout) == 128 and plan == acceptance.make_plan(decision.spec)
    with pytest.raises(ValueError):
        task_of(plan.public)
    assert len(plan.properties) == 3 * len(plan.public)
    for i, case in enumerate(plan.public):
        assert all(c.expected == case.expected for c in plan.properties[3*i:3*i+3])


@pytest.mark.parametrize("text,status,field,items", BAD + [
    (NET.replace("，同额按客户编号升序", ""), "needs_clarification", "missing", ["tie_break"]),
    (NET.replace("排除取消订单，", ""), "needs_clarification", "missing", ["exclude_cancelled"]),
    (NET + "取前3名", "needs_clarification", "conflict", ["k"]),
    (NET.replace("升序", "降序"), "needs_clarification", "conflict", ["tie_break"]),
    (NET.replace("升序", ""), "needs_clarification", "missing", ["tie_break"]),
    (NET.replace("2", "几"), "needs_clarification", "missing", ["k"]),
    (NET.replace("2", "２") + "包含取消订单", "needs_clarification", "conflict", ["exclude_cancelled"]),
    (NET + "金额升序", "needs_clarification", "conflict", ["order"]),
    (NET + "另发邮件 secret-value", "unsupported", None, []),
    (NET + "只要非零客户", "unsupported", None, []),
    (NET.replace("净消费额", "消费额"), "needs_clarification", "missing", ["metric"]),
    ("", "invalid_spec", "invalid", ["text"]),
])
def test_diagnostics_only(monkeypatch, tmp_path, text, status, field, items):
    def unexpected(*args):
        pytest.fail("must stop before generation and Docker")
    monkeypatch.setattr(codegen, "generate", unexpected)
    monkeypatch.setattr(docker.DockerRunner, "doctor", unexpected)
    out = tmp_path / "diagnosis"
    assert cli.main(["generate", "--requirement", text, "--out", str(out)]) != 0
    data = read(out)
    assert data["status"] == status and not data["deliverable"]
    assert {p.name for p in out.iterdir()} == {"report.md", "report.json"}
    assert "secret-value" not in str(data)
    if field:
        assert data[field] == items and data["questions"]


@pytest.mark.parametrize("k", [1, 7, MAX_K])
def test_fresh_phrasing_and_bounds(k):
    text = f"  金额相同按客户ID从小到大；取 前 {k} 名，忽略已取消的订单，按净额降序。"
    assert parse_requirement(text).spec == RankingSpec(metric="net", k=k)
    assert parse_requirement(text.ljust(MAX_TEXT)).status == "ready"
    assert parse_requirement(text.ljust(MAX_TEXT+1)).status == "invalid_spec"
    gross = f"不计退款，按支付总额取前{k}名，同额按客户编号升序，排除取消单"
    assert parse_requirement(gross).spec == RankingSpec(metric="paid", k=k)


@pytest.mark.parametrize("k", ["-1", "+0", "3.5", str(MAX_K+1), "9"*120])
def test_bad_k(k):
    assert parse_requirement(NET.replace("2", k)).status == "invalid_spec"


@pytest.mark.parametrize("orders,customers", [
    ([(True, 1, "paid")], []), ([(1, True, "paid")], []), ([(-1, 1, "paid")], []),
    ([(1, 1.0, "paid")], []), ([(1, -1, "paid")], []), ([(1, 0, "refund")], []),
    ([(1, 1, "refund")], []), ([(1, 1, "other")], []), ([(1, 2)], []),
    ([(1, "3", "cancelled")], []), ([], [False]), ([], [-2]), ([], ["3"]),
])
def test_reject_bad_input_before_execution(orders, customers):
    with pytest.raises(ValueError):
        acceptance.RankingInput(orders=orders, customers=customers)


def test_only_frozen_spec_reaches_codegen():
    specs = [parse_requirement(t).spec for t, *_ in REQUESTS]
    sources = [codegen.generate(s) for s in specs]
    assert sources[0] == sources[3] and len(set(sources)) == 3
    for source in sources:
        assert codegen.check_source(source)
        fn, = ast.parse(source).body
        assert fn.name == "rank_customers"
        assert [a.arg for a in fn.args.args] == ["orders", "customers"]
    with pytest.raises(ValueError):
        RankingSpec(metric="net", k=True)
    with pytest.raises(ValueError):
        RankingSpec(metric="net", k=2, entry="other")


@pytest.mark.parametrize("source", [
    "def rank_customers(orders, customers):\n    import os\n    return []",
    "pass\ndef rank_customers(orders, customers): return []",
    "def rank_customers(customers, orders): return []",
    "def rank_customers(orders, customers=[]): return []",
    "def rank_customers(orders, customers): return __import__('sys')",
    "def rank_customers(orders, customers): return getattr(orders, 'sort')()",
    "def rank_customers(orders, customers):\n    def other(): pass\n    return []",
    "def rank_customers(orders, customers): return (",
])
def test_static_rejection_precedes_probe(tmp_path, monkeypatch, source):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("Docker started"))
    monkeypatch.setattr(codegen, "generate", lambda _: source)
    out = tmp_path / "rejected"
    assert cli.main(["generate", "--requirement", NET, "--out", str(out)]) != 0
    report = read(out)
    assert report["status"] == "invalid_source" and not report["deliverable"]
    assert report["static"]["reason"]


def test_unavailable_and_existing_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: {
        "status": "runner_unavailable", "error": "never expose this"})
    out = tmp_path / "unverified"
    args = ["generate", "--requirement", NET, "--out", str(out)]
    assert cli.main(args) == 2
    report = read(out)
    assert report["status"] == "runner_unavailable" and not report["deliverable"]
    assert report["static"]["passed"] and read(out, "spec.json")["origin"] == "rule_codegen"
    assert (out / "solution.py").is_file() and len(read(out, "tests.json")) == 6
    data = {p.name: p.read_bytes() for p in out.iterdir()}
    assert all(b"never expose" not in raw and NET.encode() not in raw for raw in data.values())
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("existing output"))
    assert cli.main(args) == 2
    assert data == {p.name: p.read_bytes() for p in out.iterdir()}


def transport(**changes):
    return ExecutionResult.model_validate(dict(
        status="ok", returncode=0, cleanup_verified=True, container="test-only",
        stderr="private test log", stdout="{bad protocol",
    ) | changes)


def ready(runner):
    runner.ready = True
    return simulated_probe()


@pytest.mark.parametrize("changes,status", [
    ({"status": "timeout"}, "timeout"), ({"status": "memory_limit"}, "memory_limit"),
    ({"status": "output_limit"}, "output_limit"), ({"status": "runtime_error"}, "runtime_error"),
    ({"cleanup_verified": False, "status": "runner_unavailable"}, "cleanup_failed"),
    ({"cleanup_verified": False}, "cleanup_failed"), ({}, "protocol_error"),
    ({"stdout": '{"status":"ok","rows":[]}'}, "protocol_error"),
])
def test_environment_faults_are_not_wrong_answers(tmp_path, monkeypatch, changes, status):
    monkeypatch.setattr(docker.DockerRunner, "doctor", ready)
    monkeypatch.setattr(docker, "_container", lambda *_: transport(**changes))
    out = tmp_path / "blocked"
    assert cli.main(["generate", "--requirement", NET, "--out", str(out)]) == 2
    report = read(out)
    assert report["status"] == status and not report["deliverable"]
    assert "private test log" not in str(report) and not report["holdout"]["passed"]


def test_sealed_failure_is_redacted_and_payload_is_minimal(tmp_path, monkeypatch):
    plan = acceptance.make_plan(RankingSpec(metric="net", k=2))
    batches = iter([plan.public + plan.properties, plan.holdout])
    monkeypatch.setattr(docker.DockerRunner, "doctor", ready)

    def exchange(worker, payload):
        cases = next(batches)
        data = json.loads(payload)
        assert "rank_customers" in worker and "net_sales" not in worker
        assert set(data) == {"source", "inputs"}
        assert data["inputs"] == [c.inputs.model_dump(mode="json") for c in cases]
        rows = [dict(kind="list", value=c.expected, mutated=False) for c in cases]
        if cases == plan.holdout:
            rows[0]["value"] = [876543210]
        return transport(stdout=json.dumps(dict(status="ok", rows=rows)))

    monkeypatch.setattr(docker, "_container", exchange)
    out = tmp_path / "sealed"
    assert cli.main(["generate", "--requirement", NET, "--out", str(out)]) == 1
    report = read(out)
    assert report["status"] == "wrong_answer" and report["holdout"]["status"] == "wrong_answer"
    assert not report["deliverable"] and not report.get("counterexample")
    assert report["candidate"]["sha256"] == sha256((out / "solution.py").read_bytes()).hexdigest()
    for path in out.iterdir():
        assert "876543210" not in path.read_text(encoding="utf-8")


def test_probe_cleanup_failure_blocks_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: {
        "status": "runner_unavailable", "probe_cleanup_verified": False})
    monkeypatch.setattr(docker, "_container", lambda *_: pytest.fail("unexpected run"))
    out = tmp_path / "blocked"
    assert cli.main(["generate", "--requirement", NET, "--out", str(out)]) == 2
    assert read(out)["status"] == "cleanup_failed"


@pytest.mark.parametrize("name,field,value", [
    ("spec.json", "k", 3), ("spec.json", "entry", "other"),
    ("spec.json", "exclude_cancelled", 1), ("tests.json", "expected", [True, 3]),
    ("tests.json", "customers", [False, 2]),
])
def test_recheck_rebuilds_contract_and_tests(tmp_path, monkeypatch, name, field, value):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: {"status": "runner_unavailable"})
    src = tmp_path / "original"
    assert cli.main(["generate", "--requirement", NET, "--out", str(src)]) == 2
    data = read(src, name)
    (data[0] if isinstance(data, list) else data)[field] = value
    (src / name).write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("unexpected probe"))
    assert cli.main(["generate", "--recheck", str(src), "--out", str(tmp_path / "new")]) == 2


def test_order_of_freezing_and_static_validation(monkeypatch, tmp_path):
    from evolab.generation import workflow

    events = []
    original_plan, original_generator = workflow.make_plan, codegen.generate

    def plan(spec):
        frozen = original_plan(spec)
        events.append("plan")
        return frozen

    def generate(spec):
        assert type(spec) is RankingSpec
        events.append("source")
        return original_generator(spec)

    def doctor(_):
        events.append("doctor")
        return {"status": "runner_unavailable"}

    monkeypatch.setattr(workflow, "make_plan", plan)
    monkeypatch.setattr(codegen, "generate", generate)
    monkeypatch.setattr(docker.DockerRunner, "doctor", doctor)
    assert cli.main(["generate", "--requirement", NET, "--out", str(tmp_path / "frozen")]) == 2
    assert events == ["plan", "source", "doctor"]

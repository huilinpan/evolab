"""Offline protocol and replay tests. No candidate source runs on the host."""
import json
from contextlib import contextmanager
from copy import deepcopy
from itertools import count

import pytest
from pydantic import ValidationError

from evolab import benchmark as bench, cli
from evolab.agent.archive import render, replay, save
from evolab.agent.evaluation import Journal
from evolab.agent.model import (DemoAdapter, FIRST, REVISION, ProviderAdapter, RecordedAdapter,
                                Response, Usage, simulated, source_ast)
from evolab.agent.search import Budget, reconstruct, run
from evolab.benchmarks.fixtures import BASELINE, FIXTURES
from evolab.contracts import ExecutionResult, digest
from support import simulated_probe


def proposal(parent, source=REVISION):
    return dict(action="propose", parent_id=parent, source=source,
                hypothesis="test", risk="check", expected_effect="dense")


class Script:
    name = "tests"
    origin = "test_simulation"

    def __init__(self, *answers):
        self.answers = iter(answers)
        self.requests = []

    def complete(self, req):
        self.requests.append(req)
        reply = next(self.answers)
        return reply if isinstance(reply, Response) else simulated(req, reply)


@pytest.fixture
def rig(monkeypatch):
    class Rig:
        noisy = False
        cancel = False
        failed = False
        interrupt = False
        instant = 0

        def __init__(self):
            self.gates = []
            self.sessions = []
            self.clock = count(0, 10**9)

        def doctor(self):
            return simulated_probe()

        def execute(self, candidate, cases):
            self.gates.append(candidate)
            name = f"gate-{len(self.gates)}"
            if self.failed and candidate.id.startswith(("A-", "B-")):
                return ExecutionResult(status="runner_unavailable", stderr="engine failed",
                                       container=name, cleanup_verified=False)
            rows = [dict(kind="list", value=c.expected, mutated=False) for c in cases]
            if candidate.source == FIRST:
                rows[3]["value"] = [1, 1, 1]
            return ExecutionResult(status="ok", returncode=0, cleanup_verified=True, container=name,
                                   stdout=json.dumps(dict(status="ok", rows=rows)))

        @contextmanager
        def session(self, source):
            self.sessions.append(source)
            ident = len(self.sessions)

            class Client:
                name = f"session-{ident}"

                def measure(_, cases):
                    if self.noisy and ident == 2:
                        return 90_000_000
                    if self.interrupt and ident == 4:
                        self.cancel = True
                    return 20_000_000 if source == REVISION else 30_000_000
            yield Client()

        def run(self, **kwargs):
            io = Journal(clock=lambda: next(self.clock), cancelled=lambda: self.cancel)
            result = run(runner=self, journal=io, **kwargs)
            assert reconstruct(json.loads(json.dumps(result))) == result
            return result

    obj = Rig()
    monkeypatch.setattr(bench, "session", obj.session)
    return obj


def test_ab_real_plan_and_read_only_replay(rig, tmp_path, monkeypatch, capsys):
    x = rig.run()
    a, b = x["result"]["runs"]
    assert (a["stop"], a["selected"], a["used"]["requests"]) == ("single_shot", "n0", 1)
    assert b["selected"] == "n2" and b["stop"] == "finish"
    assert [s["outcome"] for s in b["steps"]] == ["wrong_answer", "qualified_local", "finish"]
    assert [s["continue"] for s in b["steps"]] == [True, True, False]
    req = b["steps"][1]["request"]["context"]
    assert req["feedback"]["example"]["actual"] == [1, 1, 1]
    assert req["parent"]["source"] == FIRST and req["legal_parents"] == ["n1"]
    assert "seed-" not in json.dumps(req) and "execution" not in req
    assert rig.sessions == [BASELINE, BASELINE, BASELINE, REVISION]
    assert FIRST not in {s for s, _ in FIXTURES.values()} and REVISION not in {s for s, _ in FIXTURES.values()}
    assert rig.gates[-1].source == REVISION
    assert b["nodes"][2]["timing"]["prefixes"] == [136]
    assert "timing" not in a["nodes"][1] and "timing" not in b["nodes"][1]
    folder = save(x, tmp_path)
    def forbid(*args):
        pytest.fail("read-only replay dispatched work")
    monkeypatch.setattr(bench, "_measure", forbid)
    monkeypatch.setattr(bench, "exclusive", forbid)
    monkeypatch.setattr(bench.DockerRunner, "doctor", forbid)
    monkeypatch.setattr(DemoAdapter, "complete", forbid)
    assert cli.main(["search", "--runs-dir", str(tmp_path), "--replay", "latest"]) == 0
    out, err = capsys.readouterr()
    assert not err and out == render(x) == (folder / "report.md").read_text("utf8")


def test_exact_recording_and_no_fallback(rig):
    x = rig.run(strategy="A")
    responses = {e["key"]: e["value"] for e in x["events"] if e["kind"] == "model"}
    adapter = RecordedAdapter(x["config"]["model"], responses)
    assert rig.run(strategy="A", adapter=adapter)["result"]["runs"][0]["nodes"][1]["source"] == FIRST
    miss = rig.run(strategy="B", adapter=adapter)["result"]
    assert miss["stop"] == "recording_miss" and not miss["runs"][0]["selected"]


def test_baseline_and_dynamic_source_are_not_fixture_lookups(rig):
    baseline = BASELINE + "\n"
    new = REVISION + "\n"
    x = rig.run(strategy="A", baseline=baseline, adapter=Script(proposal("n0", new)))
    assert rig.sessions == [baseline, baseline, baseline, new]
    assert x["result"]["runs"][0]["selected"] == "n0"


@pytest.mark.parametrize("bad", ["not JSON", {"action":"other"}, proposal("n5"),
                                  proposal("n0", "def bad(): pass"), dict(proposal("n0"), extra=1)])
def test_a_invalid_never_retries_or_dispatches(rig, bad):
    script = Script(bad, proposal("n0"))
    a, = rig.run(strategy="A", adapter=script)["result"]["runs"]
    assert a["stop"] == "invalid_action" and len(script.requests) == 1
    assert len(rig.gates) == 2 and len(a["nodes"]) == 1


def test_linear_repair_duplicate_and_finish_cannot_override_best(rig):
    script = Script(proposal("n0"), proposal("n1"), proposal("n2", FIRST),
                    proposal("n1"), dict(action="finish", node_id="n3", reason="stop", risk="none"))
    b, = rig.run(strategy="B", adapter=script)["result"]["runs"]
    assert [s["outcome"] for s in b["steps"]] == [
        "qualified_local", "duplicate", "wrong_answer", "invalid_parent", "finish"]
    assert b["used"]["proposals"] == 4 and b["selected"] == "n1"
    assert b["nodes"][2]["reused"] == "n1" and len(rig.gates) == 4
    assert script.requests[-1].context["legal_parents"] == ["n3"]


@pytest.mark.parametrize("cap,stop,n", [
    (dict(tokens=10), "token_limit", 0), (dict(requests=1), "request_limit", 1),
    (dict(proposals=1), "proposal_limit", 1), (dict(seconds=109), "time_limit", 0),
])
def test_first_limit_wins(rig, cap, stop, n):
    script = Script(proposal("n0", FIRST), proposal("n1"))
    b, = rig.run(strategy="B", adapter=script, budget=Budget(**cap))["result"]["runs"]
    assert b["stop"] == stop and len(script.requests) == n


@pytest.mark.parametrize("key,value", [("requests", 11), ("proposals", 7), ("seconds", 601),
                                       ("tokens", 40001), ("requests", True), ("tokens", 0)])
def test_caps_cannot_be_increased(key, value):
    with pytest.raises(ValidationError):
        Budget(**{key: value})


def test_b_invalid_streak_and_repair(rig):
    bad, = rig.run(strategy="B", adapter=Script("{", "{", proposal("n0")))["result"]["runs"]
    assert bad["stop"] == "consecutive_invalid" and bad["used"]["requests"] == 2
    script = Script("{", proposal("n0"))
    fixed, = rig.run(strategy="B", adapter=script, budget=Budget(requests=2))["result"]["runs"]
    assert fixed["selected"] == "n1" and script.requests[1].context["feedback"]["status"] == "invalid_action"


@pytest.mark.parametrize("usage,stop", [(None,"usage_unknown"),
    (Usage(input_tokens=20,output_tokens=4),"provider_error"),
    (Usage(input_tokens=0,output_tokens=5000),"usage_overrun")])
def test_error_accounting(rig, usage, stop):
    script = Script(Response(text="secret",usage=usage,finish_reason="error",error="provider_error"))
    x = rig.run(strategy="B", adapter=script)
    b, = x["result"]["runs"]
    assert "secret" not in json.dumps(x)
    assert b["stop"] == stop and b["used"]["requests"] == 1
    assert b["used"]["tokens"] == (24 if stop=="provider_error" else b["steps"][0]["reserved"])


def test_provider_disabled_and_sanitized(rig):
    def no(_):
        raise RuntimeError("hidden credentials")
    adapter = ProviderAdapter("offline-test", no)
    with pytest.raises(ValueError, match="disabled"):
        rig.run(adapter=adapter)
    assert not rig.gates and "hidden" not in str(adapter.complete(None))


def test_noisy_or_cancelled_never_dispatch(rig):
    script = Script(proposal("n0"))
    rig.noisy = True
    x = rig.run(adapter=script)
    assert x["result"]["stop"] == "noise_stop" and not script.requests
    rig.cancel = True
    x = rig.run(adapter=script)
    assert x["result"]["stop"] == "cancelled" and not script.requests


def test_environment_failure_is_not_a_candidate_verdict(rig):
    rig.failed = True
    x = rig.run()
    a, = x["result"]["runs"]
    assert x["result"]["stop"] == "runner_unavailable" and a["selected"] is None
    assert len(rig.sessions) == 2


def test_cancellation_during_pair_preserves_prefix(rig):
    rig.interrupt = True
    script = Script(proposal("n0"))
    x = rig.run(strategy="B", adapter=script)
    b, = x["result"]["runs"]
    assert b["stop"] == "cancelled" and len(script.requests) == 1
    trial, = x["events"][b["nodes"][1]["timing"]["event"]]["value"]
    assert trial["failure"]["kind"] == "control" and len(trial["samples"]) == 2
    assert trial["cleanup_verified"] == [True, True]


def test_consistency_even_after_rehash(rig, tmp_path):
    x = rig.run()
    folder = save(x, tmp_path)
    for target in ("best", "usage", "proposal", "parent", "timing", "extra"):
        y = deepcopy(x)
        b = y["result"]["runs"][1]
        if target == "best":
            b["selected"] = "n0"
        if target == "usage":
            b["used"]["tokens"] = 0
        if target == "proposal":
            y["events"][b["steps"][1]["model_event"]]["value"]["text"] = "{}"
        if target == "parent":
            b["nodes"][2]["parent_id"] = "n0"
        if target == "timing":
            y["events"][b["nodes"][2]["timing"]["event"]]["value"][0]["samples"].pop()
        if target == "extra":
            y["events"].append(y["events"][-1])
        (folder / "search.json").write_text(json.dumps(y),"utf8")
        (folder / "checksum.txt").write_text(digest(y),"ascii")
        with pytest.raises(ValueError):
            replay(tmp_path,"latest")


@pytest.mark.parametrize("source", ["import math\n"+BASELINE, "def rolling_unique(a,b): pass",
    "def rolling_unique(events,window):\n    import os", "def rolling_unique(events,window=2): pass",
    "@staticmethod\n"+BASELINE, "def rolling_unique(events,window): return eval('1')"])
def test_preflight_rejects_invalid_contract(source):
    with pytest.raises(ValueError):
        source_ast(source)


def test_budget_includes_setup(rig):
    script = Script(proposal("n0"))
    result = rig.run(adapter=script, budget=Budget(seconds=1))["result"]
    assert result["stop"] == "time_limit" and not script.requests and not rig.gates


def test_six_duplicates_and_ten_requests(rig):
    duplicate = Script(*(proposal(f"n{i}", BASELINE) for i in range(6)))
    b, = rig.run(strategy="B", adapter=duplicate)["result"]["runs"]
    assert b["used"]["proposals"] == 6 and b["stop"] == "proposal_limit"
    assert len(rig.sessions) == 2 and len(rig.gates) == 2
    responses = []
    for i in range(5):
        responses.extend(["{", proposal(f"n{i}", BASELINE)])
    script = Script(*responses)
    b, = rig.run(strategy="B", adapter=script)["result"]["runs"]
    assert len(script.requests) == b["used"]["requests"] == 10
    assert b["stop"] == "request_limit" and b["used"]["tokens"] <= 40000


def test_interrupted_pair_records_retry_and_does_not_advance(rig, monkeypatch):
    original = bench.session

    @contextmanager
    def interrupted(source):
        with original(source) as client:
            if source == REVISION:
                measure = client.measure
                calls = 0

                def fail(cases):
                    nonlocal calls
                    calls += 1
                    if calls == 3:
                        raise bench.Unavailable(f"lost response from {client.name}")
                    return measure(cases)
                client.measure = fail
            yield client

    monkeypatch.setattr(bench, "session", interrupted)
    script = Script(proposal("n0"), proposal("n1"))
    x = rig.run(strategy="B", adapter=script)
    b, = x["result"]["runs"]
    assert b["stop"] == "evaluation_interrupted" and b["decision"] == "inconclusive"
    assert len(script.requests) == 1 and not b["steps"][0]["continue"]
    timing = b["nodes"][1]["timing"]
    assert timing["prefixes"] == [5, 5]
    for t in x["events"][timing["event"]]["value"]:
        assert t["failure"]["code"] == "transport_interrupted" and t["cleanup_verified"] == [True, True]


def test_recorded_usage_and_request_reservation(rig):
    script = Script(proposal("n0"))
    x = rig.run(strategy="A", adapter=script)
    a, = x["result"]["runs"]
    reserved = a["steps"][0]["reserved"]
    assert reserved == script.requests[0].input_bound + script.requests[0].max_output_tokens
    assert a["used"]["input_tokens"] + a["used"]["output_tokens"] == a["used"]["tokens"] < reserved


def test_no_random_case_or_stderr_in_feedback(rig):
    def execute(candidate, cases):
        rows = [dict(kind="list", value=c.expected, mutated=False) for c in cases]
        if candidate.id.startswith("B-"):
            rows[6]["value"] = [-1]
        return ExecutionResult(status="ok", returncode=0, cleanup_verified=True,
                               container=candidate.id, stderr="private diagnostic",
                               stdout=json.dumps(dict(status="ok", rows=rows)))
    rig.execute = execute
    script = Script(proposal("n0"), dict(action="finish", node_id="n0", reason="done", risk="none"))
    rig.run(strategy="B", adapter=script)
    assert script.requests[1].context["feedback"] == {"status": "wrong_answer"}
    assert "private diagnostic" not in str(script.requests[1].context)


def test_cli_cancellation_before_probe(tmp_path, monkeypatch, capsys):
    cancel = tmp_path / "cancel"
    cancel.touch()
    monkeypatch.setattr(bench.DockerRunner, "doctor", lambda *_: pytest.fail("unexpected probe"))
    assert cli.main(["search", "--cancel-file", str(cancel), "--runs-dir", str(tmp_path)]) == 2
    assert "cancelled" in capsys.readouterr().out
    assert replay(tmp_path, "latest")["result"]["runs"] == []

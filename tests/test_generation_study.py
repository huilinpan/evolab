"""Frozen two-family exercise. Only the Docker transport is simulated here."""
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from evolab import cli
from evolab.runner import docker
from test_generation import ready, read, transport
from test_generation_next import GLOBAL, GOOD, RANK, replay

PARTIAL = GOOD.replace("    return", "    if len(events) == 3:\n        return list(dict.fromkeys(events))\n    return")


def simulated(monkeypatch, folder):
    seen = []
    monkeypatch.setattr(docker.DockerRunner, "doctor", ready)

    def exchange(worker, payload):
        assert (folder / "manifest.json").is_file()
        job = json.loads(payload)
        src = job["source"]
        seen.append(src)
        rows = []
        for data in job["inputs"]:
            if "events" in data:
                x = data["events"]
                value = [v for i, v in enumerate(x) if not i or v != x[i-1]]
                if "dict.fromkeys(events)" in src and (src != PARTIAL or len(x) == 3):
                    value = list(dict.fromkeys(x))
            else:
                totals = dict.fromkeys(data["customers"], 0)
                for owner, cents, state in data["orders"]:
                    if state != "cancelled" and owner in totals:
                        totals[owner] += abs(cents) if "abs(" in src else cents
                ids = data["customers"] if "sorted(customers," in src else totals
                value = sorted(ids, key=lambda i: (-totals[i], 0 if "key=lambda owner: -" in src else i))[:2]
            rows.append(dict(value=value, kind="list", mutated=False))
        return transport(stdout=json.dumps(dict(status="ok", rows=rows)), container=f"test-{len(seen)}")

    monkeypatch.setattr(docker, "_container", exchange)
    return seen


def exercise(out, *src):
    return cli.main(["generation-study", *map(str, src), "--out", str(out)])


def verify(out, *extra):
    return cli.main(["generation-study", "--verify", str(out), *extra])


def test_mixed_first_pass_rate_and_distinct_seeded_repairs(monkeypatch, tmp_path):
    out = tmp_path/"study"
    seen = simulated(monkeypatch, out)
    replay(tmp_path/"collapse_runs.replay.json", PARTIAL, GOOD)
    replay(tmp_path/"rank_customers.replay.json", RANK, task="rank_customers")
    assert exercise(out, "--replay-dir", tmp_path) == 0
    s = read(out, "summary.json")
    assert s["mode"] == "replay" and s["status"] == "passed"
    assert s["requests"] == 0 and s["replays"] == 8
    assert s["first_pass"] == {"passed": 1, "total": 2}
    assert s["generated_repair"] == {"passed": 1, "total": 1}
    assert s["final_pass"] == {"passed": 2, "total": 2}
    assert s["seeded_repair"] == {"passed": 4, "total": 4}
    assert s["review"]["incremental"] == 1 and s["review"]["detected"] == 4
    assert s["review"]["false_rejects"] == 0 and s["review"]["correct"] == 2
    assert len(s["cases"]) == 8 and s["containers"] == len(seen)
    assert all(r["prompt_tokens"] is None for r in s["cases"])
    assert "未采集" in (out/"summary.md").read_text(encoding="utf8")
    assert "holdout-0" not in str(read(out, "manifest.json"))
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("verification executed a task"))
    for path in tmp_path.glob("*.replay.json"):
        path.write_text("changed")
    sha = hashlib.sha256((out/"index.json").read_bytes()).hexdigest()
    assert verify(out, "--expect", sha) == 0
    assert verify(out, "--expect", "0"*64) == 2
    assert exercise(out, "--replay-dir", tmp_path) == 2


def test_real_provider_metadata_and_no_implicit_fallback(tmp_path, monkeypatch):
    out = tmp_path/"exercise"
    simulated(monkeypatch, out)
    model = tmp_path/"mock.gguf"
    model.write_bytes(b"GGUF-test-double")
    loads = []

    class Llama:
        def __init__(self, **kwargs):
            loads.append(1)

        def create_chat_completion(self, **kwargs):
            request = json.loads(kwargs["messages"][1]["content"])
            source = GOOD if request["spec"]["entry"] == "collapse_runs" else RANK
            return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"source": source})}}],
                    "usage": {"prompt_tokens": 17, "completion_tokens": 9}}

    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=Llama, __version__="unit"))
    assert exercise(out, "--local-model", model) == 0
    s = read(out, "summary.json")
    assert len(loads) == 1 and s["mode"] == "local_model" and s["requests"] == 6 and not s["replays"]
    assert s["model_version"] == hashlib.sha256(model.read_bytes()).hexdigest()
    assert sum(r["prompt_tokens"] or 0 for r in s["cases"]) == 102
    assert sum(r["completion_tokens"] or 0 for r in s["cases"]) == 54
    assert str(model) not in str(s)
    assert verify(out) == 0


@pytest.mark.parametrize("blocked", ["model_unavailable", "runner_unavailable"])
def test_blocked_task_is_not_scored_and_remaining_are_not_started(tmp_path, monkeypatch, blocked):
    out = tmp_path/"blocked"
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: {"status": "runner_unavailable"})
    source = ("--local-model", tmp_path/"private.gguf") if blocked == "model_unavailable" else (
        "--replay-dir", Path("plans/generation"))
    assert exercise(out, *source) == 2
    s = read(out, "summary.json")
    assert s["status"] == "blocked" and s["cases"][0]["stop"] == blocked
    assert s["first_pass"]["total"] == 0 and s["seeded_repair"]["total"] == 0
    assert s["blocked"] == 1 and s["not_started"] == 7 and not s["requests"]
    assert verify(out) == 0


def test_rejection_is_counted_and_tampering_refused_after_reindex(tmp_path, monkeypatch):
    out = tmp_path/"study"
    simulated(monkeypatch, out)
    replay(tmp_path/"collapse_runs.replay.json", GLOBAL, GLOBAL)
    replay(tmp_path/"rank_customers.replay.json", RANK, task="rank_customers")
    assert exercise(out, "--replay-dir", tmp_path) == 1
    s = read(out, "summary.json")
    assert s["generated_repair"] == {"passed": 0, "total": 1}
    assert s["seeded_repair"] == {"passed": 3, "total": 4}
    assert verify(out) == 0
    for path, mutate in [
        ("summary.json", lambda v: v["first_pass"].update(passed=2)),
        ("generate-rank/report.json", lambda v: v["provider"].update(requests=1)),
        ("generate-rank/report.json", lambda v: v["attempts"][0].update(parent="invented")),
        ("generate-rank/report.json", lambda v: v["executions"].pop()),
        ("generate-rank/report.json", lambda v: v["executions"][1].update(container=v["executions"][0]["container"])),
        ("generate-rank/report.json", lambda v: v["public"][0].update(mutated=True)),
        ("generate-rank/report.json", lambda v: v["environment"].update(probe_cleanup_verified=False)),
        ("refund/report.json", lambda v: v["attempts"][0].update(failed_cases=["B"])),
        ("generate-rank/tests.json", lambda v: v.clear()),
        ("manifest.json", lambda v: v.update(mode="local_model")),
    ]:
        old = (out/path).read_bytes()
        index = read(out, "index.json")
        data = read(out, path)
        mutate(data)
        (out/path).write_text(json.dumps(data), encoding="utf8")
        index[path] = hashlib.sha256((out/path).read_bytes()).hexdigest()
        (out/"index.json").write_text(json.dumps(index), encoding="utf8")
        assert verify(out) == 2
        (out/path).write_bytes(old)
        index[path] = hashlib.sha256(old).hexdigest()
        (out/"index.json").write_text(json.dumps(index), encoding="utf8")
    assert verify(out) == 0
    (out/"generate-rank"/"solution.py").write_bytes(b"changed")
    assert verify(out) == 2


def test_conflicting_model_response_and_incomplete_usage_are_never_invented(tmp_path, monkeypatch):
    model = tmp_path/"fake.gguf"
    model.write_bytes(b"GGUF-test")
    out = tmp_path/"out"
    simulated(monkeypatch, out)

    class Double:
        def __init__(self, **kwargs):
            self.count = 0

        def create_chat_completion(self, **kwargs):
            self.count += 1
            task = json.loads(kwargs["messages"][1]["content"])["spec"]["entry"]
            content = json.dumps({"source": RANK if task == "rank_customers" else GOOD})
            if self.count == 1:
                content = '{"source":"bad",' + content[1:]
            return {"choices": [{"finish_reason": "stop", "message": {"content": content}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": True}}

    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=Double, __version__="simulation"))
    assert exercise(out, "--local-model", model) == 1
    summary = read(out, "summary.json")
    first = summary["cases"][0]
    assert first["stop"] == "invalid_response" and first["containers"] == 0
    assert first["prompt_tokens"] == 3 and first["completion_tokens"] is None
    assert summary["first_pass"] == {"passed": 1, "total": 2}
    assert verify(out) == 0

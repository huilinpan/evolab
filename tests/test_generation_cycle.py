"""One bounded run from a Chinese request to a first verified version."""
import hashlib
import json

import pytest

from evolab import cli
from evolab.generation import proposals
from evolab.runner import docker
from test_generation import ready, transport
from test_generation_next import EVENTS, GLOBAL, GOOD, EMPTY, command, replay


def simulate(monkeypatch, *, hidden_failure=False):
    seen = []
    monkeypatch.setattr(docker.DockerRunner, "doctor", ready)

    def reply(worker, payload):
        job = json.loads(payload)
        seen.append((job["source"], len(job["inputs"])))
        rows = []
        for item in job["inputs"]:
            assert set(item) == {"events"}
            x = item["events"]
            expected = [v for i, v in enumerate(x) if not i or v != x[i-1]]
            if job["source"] == GLOBAL:
                expected = list(dict.fromkeys(x))
            if job["source"] == EMPTY:
                expected = []
            if hidden_failure and len(job["inputs"]) == 128:
                expected = [99776655]
            rows.append(dict(kind="list", value=expected, mutated=False))
        return transport(stdout=json.dumps(dict(status="ok", rows=rows)), container=f"cycle-{len(seen)}")

    monkeypatch.setattr(docker, "_container", reply)
    return seen


def test_generate_and_repair_twice_preserves_versions_and_uses_one_holdout(tmp_path, monkeypatch):
    seen = simulate(monkeypatch)
    src = replay(tmp_path/"record.json", EMPTY, GLOBAL, GOOD, EMPTY)
    folder = tmp_path/"run"
    result = command(folder, "generate", "--auto-repair", "--replay", src)
    assert result["status"] == "verified" and result["repair_rounds"] == 2
    assert result["provider"]["requests"] == 0 and result["provider"]["replays"] == 3
    assert result["stop"] == "verified" and result["auto_repair"]
    assert [a["action"] for a in result["attempts"]] == ["generate", "repair", "repair"]
    assert [n for _, n in seen].count(128) == 1
    assert len(seen) == 4 and len({n for _, n in seen[:-1]}) == 1
    previous = None
    for i, (attempt, call) in enumerate(zip(result["attempts"], result["provider"]["calls"], strict=True)):
        contents = (folder/f"v{i}.py").read_bytes()
        assert attempt["parent"] == previous
        assert attempt["origin"] == "replay" and call["action"] == attempt["action"]
        assert call["elapsed_ms"] >= 0
        previous = hashlib.sha256(contents).hexdigest()
        assert previous == attempt["sha256"] == call["source_sha256"]
    assert (folder/"solution.py").read_bytes() == GOOD.encode()
    assert result["candidate"]["sha256"] == previous
    assert (folder/"changes.diff").is_file()
    assert (folder/"spec.json").is_file()
    assert "首稿" in (folder/"report.md").read_text(encoding="utf8")
    assert cli.main(["generate", "--recheck", str(folder), "--auto-repair", "--out", str(tmp_path/"bad")]) == 2
    assert not (tmp_path/"bad").exists()


def test_generation_only_stays_single_shot(tmp_path, monkeypatch):
    seen = simulate(monkeypatch)
    result = command(tmp_path/"run", "generate", "--replay", replay(tmp_path/"r.json", GLOBAL, GOOD), code=1)
    assert result["status"] == "wrong_answer" and len(seen) == 1 and "attempts" not in result


def test_local_public_projection_and_sealed_failure(tmp_path, monkeypatch):
    seen = simulate(monkeypatch, hidden_failure=True)
    requests = []

    def respond(self, request, call):
        requests.append(request)
        return {"source": GLOBAL if len(requests) == 1 else GOOD}

    monkeypatch.setattr(proposals.Provider, "_infer", respond)
    report = command(tmp_path/"run", "generate", "--local-model", "mock.gguf", "--auto-repair", code=1)
    assert len(requests) == 2 and len(seen) == 3
    assert set(requests[0]) == {"examples", "format", "spec"}
    assert set(requests[1]) == {"source", "public_failure", "format", "spec"}
    assert requests[1]["source"] == GLOBAL and requests[1]["public_failure"]["basis"] == "observed"
    assert report["stop"] == "holdout_failed" and not report["deliverable"]
    assert "99776655" not in str(report) + str(requests)
    assert "holdout" not in str(requests)


@pytest.mark.parametrize("responses,stop,code", [
    ([GLOBAL, GLOBAL, GOOD], "duplicate", 1),
    ([GLOBAL, EMPTY, GOOD], "regression", 1),
    ([GLOBAL, {"source": GOOD, "tests": []}], "invalid_response", 2),
    ([GLOBAL], "replay_miss", 2),
    (["import os"], "invalid_source", 1),
])
def test_cycle_stops(tmp_path, monkeypatch, responses, stop, code):
    seen = simulate(monkeypatch)
    result = command(tmp_path/"run", "generate", "--auto-repair", "--replay",
                     replay(tmp_path/"r.json", *responses), code=code)
    assert result["stop"] == stop and not result["deliverable"]
    assert all(n != 128 for _, n in seen)
    assert result["provider"]["replays"] <= 2
    assert result["provider"]["requests"] == 0


def test_first_pass_and_disabled_runner(tmp_path, monkeypatch):
    seen = simulate(monkeypatch)
    result = command(tmp_path/"first", "generate", "--auto-repair")
    assert result["candidate"]["origin"] == "rule_codegen"
    assert result["stop"] == "verified" and result["repair_rounds"] == 0 and len(seen) == 2
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: {"status": "runner_unavailable"})
    down = command(tmp_path/"down", "generate", "--auto-repair", "--replay",
                   replay(tmp_path/"r.json", GOOD, GLOBAL), code=2)
    assert down["stop"] == "runner_unavailable" and down["provider"]["replays"] == 1
    assert len(seen) == 2


def test_reject_duplicate_response_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("invalid replay started Docker"))
    f = tmp_path / "ambiguous.json"
    f.write_text('{"task":"collapse_runs","version":1,"responses":[{"source":"bad","source":'
                 + json.dumps(GOOD) + '}]}')
    result = command(tmp_path / "out", "generate", "--replay", str(f), code=2)
    assert result["status"] == "replay_miss"


def test_conflicting_spec_fields_are_not_silently_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("invalid spec started Docker"))
    f = tmp_path/"bad.json"
    f.write_text('{"task":"rank_customers","task":"collapse_runs"}')
    result = command(tmp_path/"out", "generate", "--spec", str(f), text=None, code=2)
    assert result["status"] == "invalid_spec"

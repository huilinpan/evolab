"""Exercise dispatch and replay with simulated transports only."""
from contextlib import contextmanager
from copy import deepcopy
import json

import pytest

from evolab import benchmark
from evolab.benchmarks import controls
from evolab.evidence import read_json
from evolab.runner.docker import Unavailable
from test_readiness import draft
from test_search import rig


@pytest.fixture
def harness(monkeypatch, rig):
    @contextmanager
    def session(source, task):
        rig.sessions.append((task, source))
        side = len(rig.sessions)
        class Client:
            name = f"session-{side}"

            def measure(self, cases):
                assert all(c.task == task for c in cases)
                if rig.failed and task == "T02":
                    raise Unavailable("connection failure")
                if rig.noisy and task == "T01" and side == 2:
                    return 10_000_000
                return 30_000_000
        yield Client()
    monkeypatch.setattr(benchmark, "session", session)
    monkeypatch.setattr(controls, "DockerRunner", lambda:rig)
    return rig


@pytest.mark.parametrize("mode", ["stable", "noise", "interruption", "gate"])
def test_dispatch_and_review(mode, harness, draft, tmp_path, monkeypatch):
    root = tmp_path/"new"
    harness.noisy = mode == "noise"
    harness.failed = mode == "interruption"
    if mode == "gate":
        original = harness.execute
        def broken(candidate, cases):
            result = original(candidate, cases)
            return result.model_copy(update={"cleanup_verified": False})
        monkeypatch.setattr(harness, "execute", broken)
    summary = controls.collect(root, draft)
    calls = (len(harness.gates),len(harness.sessions))
    if mode == "gate":
        assert calls == (1,0) and len(summary["missing"]) == 5
    elif mode == "interruption":
        assert calls == (4,6) and len(summary["missing"]) == 4
        assert summary["tasks"][1]["state"] == "control_failed"
        assert len(read_json(root/"T02.json")["attempts"]) == 2
    else:
        assert calls == (12,12) and not summary["missing"]
        assert summary["stable"] == (5 if harness.noisy else 6)
        if harness.noisy:
            assert summary["tasks"][0]["state"] == "noise_stop"
        for i in range(0,12,2):
            assert harness.sessions[i] == harness.sessions[i+1]
        assert all(g["pairs"] == 10 and g["repeats"] == 2 for t in summary["tasks"] for g in t["groups"])
    assert (summary["status"] == "stable") == (mode == "stable")
    with pytest.raises(FileExistsError):
        controls.collect(root, draft)
    monkeypatch.setattr(controls, "DockerRunner", lambda: pytest.fail("unexpected docker"))
    assert summary == controls.review(root, draft)
    assert calls == (len(harness.gates),len(harness.sessions))


def test_evidence_mismatch(harness, draft, tmp_path):
    root = tmp_path/"new"
    controls.collect(root, draft)
    for name, field in [("T01", "sample"), ("T01", "gate"), ("T01", "binding"),
                        ("summary", "stable"), ("design", "plan")]:
        file = root/(name+".json")
        original = read_json(file)
        obj = deepcopy(original)
        if field == "sample":
            obj["attempts"][0]["samples"][0]["ns"] += 1
        elif field == "gate":
            obj["gates"]["baseline"]["cleanup_verified"] = False
        elif field == "binding":
            obj["attempts"][0]["binding"] = "0"*64
        elif field == "stable":
            obj["stable"] -= 1
        else:
            obj["design"]["plan_sha256"] = "0"*64
        file.write_text(json.dumps(obj))
        with pytest.raises(ValueError):
            controls.review(root, draft)
        file.write_text(json.dumps(original))
    (root/"extra").touch()
    with pytest.raises(ValueError):
        controls.review(root, draft)

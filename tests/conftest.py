"""Synthetic clocks and sessions for paired timing tests."""
import json
from contextlib import contextmanager
from itertools import count

import pytest

from evolab import benchmark as bench
from evolab.contracts import ExecutionResult
from support import simulated_probe


@pytest.fixture
def fake(monkeypatch):
    calls = []

    class Fake:
        def doctor(self):
            return simulated_probe()

        def execute(self, candidate, cases):
            rows = [dict(kind="list", value=c.expected, mutated=False) for c in cases]
            if candidate.id == "lossy_set":
                rows[0]["value"] = [-1]
            return ExecutionResult(status="ok", returncode=0, cleanup_verified=True,
                                   container="gate-" + candidate.id,
                                   stdout=json.dumps(dict(status="ok", rows=rows)))

        def measure(self, cases):
            calls.append((self.name, len(cases)))
            return 30_000_000

    @contextmanager
    def start(source):
        agent = Fake()
        agent.name = str(len(calls))
        calls.append((agent.name, "start"))
        yield agent

    monkeypatch.setattr(bench, "DockerRunner", Fake)
    monkeypatch.setattr(bench, "session", start)
    clock = count()
    monkeypatch.setattr(bench, "perf_counter_ns", lambda: next(clock) + len(calls) * 30_000_000)
    return Fake, calls


@pytest.fixture
def provider_prefix(fake):
    """Stop a simulated provider route at its very first model boundary."""
    from evolab.agent import deepseek as ds
    from evolab.agent.evaluation import Journal
    from evolab.agent.model import ProviderAdapter, Request
    from evolab.agent.search import Budget, _drive
    from evolab.benchmarks.tasks import TASKS

    config = dict(id="20261219T120000000000Z-12345678", strategy="ABC", model=ds.STRUCTURED,
                  origin="provider", baseline=TASKS["D01"].baseline, limits=Budget().model_dump(),
                  memory=True, task="D01")
    record = _drive(config, Journal(clock=count(0, 10**9).__next__), fake[0](),
                    ProviderAdapter(ds.STRUCTURED, lambda req: None))
    first = record["result"]["runs"][0]["steps"][0]
    return Request.model_validate(first["request"]), config, record["events"][:first["model_event"]]

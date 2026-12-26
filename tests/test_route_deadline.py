"""Recovery at the handoff clocks. Only the fixture sessions consume simulated time."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from evolab import benchmark
from evolab.agent import recovery
from evolab.agent.evaluation import Journal
from evolab.agent.history import events
from evolab.agent.model import DemoAdapter
from evolab.agent.search import Budget, reconstruct, run
from evolab.agent.storage import Recorder, database, recover
from test_search import rig


class Interrupted(Exception):
    pass


SECOND = 10**9


@pytest.fixture
def handoff(rig, monkeypatch):
    now = 0
    original_session = benchmark.session

    @contextmanager
    def session(source):
        with original_session(source) as client:
            measure = client.measure

            def timed(cases):
                nonlocal now
                duration = measure(cases)
                now += duration
                return duration

            client.measure = timed
            yield client

    monkeypatch.setattr(benchmark, "session", session)

    def exercise(db, point, downtime, check_cost, response_cost=0):
        nonlocal now

        class Cut(Recorder):
            phase = None

            def observe(self, event, subject):
                super().observe(event, subject)
                if subject == "identical" and event["kind"] == "timing":
                    self.phase = "calibration"
                elif self.phase and event["kind"] == "clock":
                    self.phase = {"calibration": "setup_clock", "setup_clock": "route_clock"}.get(self.phase)
                if self.phase == point:
                    raise Interrupted

            def lock_route(self, result):
                super().lock_route(result)
                if point == "between_routes" and result["strategy"] == "B":
                    raise Interrupted

        writer = Cut(db)
        with pytest.raises(Interrupted):
            run(strategy="BC" if point == "between_routes" else "B", budget=Budget(seconds=12),
                runner=rig, journal=Journal(recorder=writer, clock=lambda: now))
        key = writer.run_id
        prefix = events(db, key)
        handoff_time = now
        now += downtime
        started = datetime.strptime(key.split("-")[0], "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)

        class UTC(datetime):
            @classmethod
            def now(cls, tz=None):
                return started + timedelta(microseconds=now//1000)

        def verify_idle():
            nonlocal now
            now += check_cost

        calls = []
        complete = DemoAdapter.complete

        def dispatch(adapter, req):
            nonlocal now
            calls.append((req.strategy, now))
            now += response_cost
            return complete(adapter, req)

        monkeypatch.setattr(recovery, "datetime", UTC)
        monkeypatch.setattr(DemoAdapter, "complete", dispatch)
        rig.confirm_idle = verify_idle
        record = recovery.resume(db, key, runner=rig, clock=lambda: now)
        assert record == recover(db, key) == reconstruct(record)
        stream = events(db, key)
        assert stream[:len(prefix)] == prefix
        return record["result"], calls, stream[len(prefix):], handoff_time

    return exercise


@pytest.mark.parametrize("point", ["calibration", "setup_clock", "route_clock"])
@pytest.mark.parametrize("downtime,check_cost,reply,requests", [
    (10, 0, 0, 0),  # expired before recovery
    (8, 1, 0, 0),   # checks reach the exact deadline
    (7, 1, 1, 1),   # one request fits, no gate may start after settlement
    (3, 1, 0, 3),   # charging downtime twice would cut off a valid search
])
def test_first_route_wall_budget(handoff, point, downtime, check_cost, reply, requests):
    with database() as db:
        result, calls, suffix, when = handoff(db, point, downtime*SECOND, check_cost*SECOND, reply*SECOND)
        assert when == 3*SECOND
        assert len(calls) == len([e for e in suffix if e["kind"] == "model_intent"]) == requests
        assert all(t < 12*SECOND for _, t in calls)
        assert db.execute("SELECT COUNT(*) FROM attempts WHERE state='settled'").fetchone() == (requests,)
        if requests == 3:
            assert result["status"] == "completed" and result["runs"][0]["selected"] == "n2"
        else:
            assert result["stop"] == "time_limit"
            assert all(r["selected"] is None for r in result["runs"])
            assert not any(e["kind"] in ("gate_started", "timing_started") for e in suffix)
            assert not db.execute("SELECT 1 FROM measurements WHERE strategy='B'").fetchone()


@pytest.mark.parametrize("gap,expected", [(0, 4), (9, 0)])
def test_bc_excludes_previous_work_but_charges_the_handoff(handoff, gap, expected):
    with database() as db:
        result, calls, _, when = handoff(db, "between_routes", gap*SECOND, 0)
        b, c = result["runs"]
        assert b["selected"] == "n2" and b["used"]["requests"] == 3
        assert when == result["setup_ns"] + b["elapsed_ns"]
        assert len(calls) == expected and all(s == "C" for s, _ in calls)
        if expected:
            assert result["elapsed_ns"] > 12*SECOND
            assert result["setup_ns"] + c["elapsed_ns"] < 12*SECOND
            assert c["selected"] == "n2" and result["status"] == "completed"
        else:
            assert c["selected"] is None and result["stop"] == "time_limit"
            assert not db.execute("SELECT 1 FROM attempts WHERE strategy='C'").fetchone()

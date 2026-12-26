"""Crash at actual transaction boundaries. No model or candidate code runs outside fixtures."""
from contextlib import contextmanager
from datetime import datetime, timedelta
from itertools import count
from threading import Thread
import json

import pytest

from evolab import benchmark, cli
from evolab.agent import recovery
from evolab.agent.archive import replay, save
from evolab.agent.evaluation import Journal
from evolab.agent.history import events
from evolab.agent.model import DemoAdapter
from evolab.agent.recovery import inspect, resume
from evolab.agent.scheduler import schedule
from evolab.agent.search import Budget, run
from evolab.agent.storage import Recorder, database, recover
from evolab.runner.docker import Unavailable
from support import simulated_probe
from test_search import rig
from test_tasks import simulation


class Crash(BaseException):
    pass


@pytest.fixture
def lab(rig, monkeypatch):
    # The simulated sessions take tens of virtual seconds, even in a fast test.
    # The run ID uses real UTC. Restore the elapsed virtual time at restart.
    class VirtualUTC(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(microseconds=next(rig.clock)//1000)

    monkeypatch.setattr(recovery, "datetime", VirtualUTC)
    rig.calls = []
    rig.checks = []
    rig.confirm_idle = lambda: rig.checks.append("idle")
    real = DemoAdapter.complete

    def track(adapter, request):
        rig.calls.append(request.key)
        return real(adapter, request)

    monkeypatch.setattr(DemoAdapter, "complete", track)
    return rig


def interrupt(db, lab, where, strategy="B"):
    class Cut(Recorder):
        def reserve(self, step, used):
            if where == "before":
                raise Crash
            super().reserve(step, used)
            if where == "pending":
                raise Crash

        def settle(self, *args):
            super().settle(*args)
            if where == "settled":
                raise Crash

        def dispatch(self, kind, name, key):
            super().dispatch(kind, name, key)
            if where == (kind, name):
                raise Crash

        def observe(self, event, name):
            super().observe(event, name)
            if where == ("after", event["kind"], name):
                raise Crash

        def finish(self, record):
            if where == "seal":
                raise Crash
            super().finish(record)

    lab.clock = count(0,100_000_000)
    writer = Cut(db)
    with pytest.raises(Crash):
        run(strategy=strategy, runner=lab, journal=Journal(recorder=writer,clock=lab.clock.__next__))
    return writer.run_id


@pytest.mark.parametrize("where,status", [
    ("before","ready"), ("settled","ready"), (("gate","B-n1"),"review_gate"),
    (("timing","B-n2"),"review_timing"), (("timing","identical"),"review_timing"),
    (("after","gate","B-n2"),"ready"), (("after","timing","B-n2"),"ready"), ("seal","ready")])
def test_resume_original_without_double_spend_or_duplicate_samples(lab,tmp_path,where,status):
    path = tmp_path/"db"
    with database(path) as db:
        key = interrupt(db, lab, where)
        prefix = events(db, key)
    with database(path, readonly=True) as db:
        plan = inspect(db, key)
        assert plan["status"] == status
    with database(path) as db:
        if "review" in plan:
            for token in (None, "wrong"):
                with pytest.raises(ValueError, match="review"):
                    resume(db,key,review=token,runner=lab)
            assert not lab.checks
        r = resume(db,key,review=plan.get("review"),runner=lab,clock=lab.clock.__next__)
        assert r == recover(db,key) == resume(db,key,runner=lab)
        assert r["result"]["status"] == "completed"
        assert [row["selected"] for row in r["result"]["runs"]] == ["n2"]
        assert len(lab.calls) == len(set(lab.calls)) == 3
        assert [c.id for c in lab.gates] == ["baseline","identical","B-n1","B-n2"]
        assert len(lab.sessions) == 4
        assert events(db,key)[:len(prefix)] == prefix
        assert len(inspect(db,key)["restarts"]) == 1
        assert db.execute("SELECT COUNT(*) FROM attempts WHERE state='settled'").fetchone() == (3,)
        assert db.execute("SELECT COUNT(*) FROM measurements WHERE valid").fetchone() == (236,)
        if status == "review_timing":
            node = plan["node"]
            assert db.execute("SELECT DISTINCT attempt FROM measurements WHERE node=?",(node,)).fetchall() == [(2,)]
            assert any(e["kind"]=="timing" and e["value"][0]["state"]=="abandoned" for e in r["events"])
        save(r,tmp_path)
        assert replay(tmp_path,key) == r


def test_unconfirmed_usage_keeps_reservation_without_dispatch(lab):
    with database() as db:
        key = interrupt(db,lab,"pending")
        before = events(db,key)
        plan = inspect(db,key)
        assert plan["status"] == "paused_unknown" and plan["unsettled"][0]["reserved"] > 0
        for _ in range(2):
            with pytest.raises(ValueError,match="paused_unknown"):
                resume(db,key,runner=lab)
        assert not lab.calls and not lab.checks and before == events(db,key)
        assert db.execute("SELECT state FROM runs").fetchone() == ("paused_unknown",)


@pytest.mark.parametrize("tamper", ["UPDATE routes SET used='{}'", "DELETE FROM measurements WHERE sample=2",
    "UPDATE events SET sha='damaged' WHERE seq=1", "UPDATE attempts SET reserved=0",
    "UPDATE task_versions SET version='bad'", "UPDATE timing_budget SET request='bad' WHERE seq=(SELECT max(seq) FROM events)"])
def test_damage_before_dispatch(lab,tamper):
    with database() as db:
        key = interrupt(db,lab,("timing","B-n2"))
        token = inspect(db,key)["review"]
        db.execute(tamper)
        with pytest.raises(ValueError):
            resume(db,key,runner=lab,review=token)
        assert not lab.checks and len(lab.calls)==2


def test_cleanup_and_environment_required(lab,monkeypatch):
    with database() as db:
        key = interrupt(db,lab,("gate","B-n1"))
        plan = inspect(db,key)
        def busy():
            raise Unavailable("unresolved")
        with monkeypatch.context() as mp:
            mp.setattr(lab,"confirm_idle",busy)
            with pytest.raises(Unavailable,match="unresolved"):
                resume(db,key,runner=lab,review=plan["review"])
        monkeypatch.setattr(lab,"doctor",lambda:dict(simulated_probe(), server="linux 25.99"))
        with pytest.raises(ValueError,match="environment mismatch"):
            resume(db,key,runner=lab,review=plan["review"])
        assert inspect(db,key)==plan and len(lab.gates)==2


def test_second_crash_never_gets_third_attempt(lab,monkeypatch):
    with database() as db:
        key = interrupt(db,lab,("timing","B-n2"))
        token = inspect(db,key)["review"]
        def crash(*args,**kwargs):
            raise Crash
        monkeypatch.setattr(benchmark,"_measure",crash)
        with pytest.raises(Crash):
            resume(db,key,review=token,runner=lab)
        assert inspect(db,key)["status"]=="retry_exhausted"
        with pytest.raises(ValueError,match="exhausted"):
            resume(db,key,review=token,runner=lab)
        assert not db.execute("SELECT 1 FROM measurements WHERE node='n2'").fetchone()


def test_crash_during_internal_retry_consumes_last_attempt(lab,monkeypatch):
    original = benchmark.session

    @contextmanager
    def disconnect(code):
        if len(lab.sessions)==4:
            raise Crash
        with original(code) as client:
            if len(lab.sessions)==4:
                def fail(cases):
                    raise benchmark.Unavailable(f"lost response from {client.name}")
                client.measure = fail
            yield client

    monkeypatch.setattr(benchmark,"session",disconnect)
    with database() as db:
        key = interrupt(db,lab,"never")
        assert inspect(db,key)["status"]=="retry_exhausted"
        with pytest.raises(ValueError,match="exhausted"):
            resume(db,key,runner=lab)
        assert len(lab.sessions)==4


def test_probe_halts_immediately():
    calls = []
    class Broken:
        def doctor(self):
            calls.append(1)
            return dict(simulated_probe(),status="runner_unavailable",error="unclean",
                        probe_cleanup_verified=False)
    with database() as db:
        trace = []
        runs = schedule(db,["D01","D02","D03"],"B",Budget(),trace,runner_factory=Broken)
        assert calls==[1] and [j.get("not_started") for j in trace]==[None,True,True]
        assert [recover(db,r["config"]["id"])["result"]["stop"] for r in runs]==[
            "runner_unavailable","cancelled","cancelled"]


def test_partial_gate_start_fails_closed(tmp_path,monkeypatch):
    original = Thread.start
    def start(thread):
        if thread.name=="gate_1":
            raise RuntimeError("no second thread")
        return original(thread)
    calls = []
    monkeypatch.setattr(Thread,"start",start)
    from evolab.runner.docker import DockerRunner
    monkeypatch.setattr(DockerRunner,"doctor",lambda self:simulated_probe())
    monkeypatch.setattr(DockerRunner,"execute",lambda *args:calls.append(1))
    assert cli.main(["schedule","--tasks","D02","D03","--runs-dir",str(tmp_path)])==2
    trace = json.loads(next(tmp_path.glob("schedule-*.json")).read_text())
    assert not calls
    assert [j.get("not_started") for j in trace["jobs"]]==[None,None,True,True]
    with benchmark.exclusive(), database(tmp_path/"history.sqlite3",readonly=True) as db:
        for key in trace["runs"]:
            assert recover(db,key)["result"]["stop"]=="cancelled"
        assert not db.execute("SELECT 1 FROM attempts").fetchone()


def test_cannot_reclaim_live_lease():
    with benchmark.exclusive(), pytest.raises(Unavailable,match="timing lock"):
        with benchmark.exclusive(reclaim=True):
            pytest.fail("two owners")


def test_recover_one_failed_scheduled_task_without_touching_peer(simulation, monkeypatch):
    from evolab.benchmarks.tasks import task_of
    labs = {t: simulation(t) for t in ["D02","D03"]}
    ticks = count(0,100_000_000)
    monkeypatch.setattr(benchmark,"session", lambda src, *, task: labs[task].session(src, task=task))

    class Runner:
        def doctor(self):
            return simulated_probe()

        def execute(self,candidate,cases):
            if task_of(cases)=="D02" and candidate.id=="B-n1":
                raise OSError("stopped in gate")
            return labs[task_of(cases)].execute(candidate,cases)

    with database() as db:
        with pytest.raises(OSError, match="stopped in gate"):
            schedule(db,list(labs),"B",Budget(),[],runner_factory=Runner,clock=ticks.__next__)
        keys=dict(db.execute("SELECT task,run_id FROM runs JOIN task_versions USING(fingerprint)"))
        peer = recover(db,keys["D03"])
        assert peer["result"]["stop"] == "cancelled"
        key = keys["D02"]
        agent = labs["D02"]
        agent.confirm_idle = lambda: None
        plan = inspect(db,key)
        assert plan["status"]=="review_gate"
        r = resume(db,key,review=plan["review"],runner=agent,clock=ticks.__next__)
        assert recover(db,key)==r and r["result"]["status"]=="completed"
        assert recover(db,keys["D03"])==peer
        assert db.execute("SELECT COUNT(*) FROM attempts WHERE run_id=?", (key,)).fetchone()==(3,)


def test_legacy_timing_unknown_retry_count_does_not_restart(lab):
    with database() as db:
        key = interrupt(db,lab,("timing","B-n2"))
        db.execute("DROP TABLE timing_budget")
        assert inspect(db,key)["status"]=="legacy_review"
        with pytest.raises(ValueError, match="legacy_review"):
            resume(db,key,runner=lab)
        assert not lab.checks


def test_elapsed_downtime_not_reset(lab,monkeypatch):
    class Expired(datetime):
        @classmethod
        def now(cls,tz=None):
            return datetime.now(tz)+timedelta(hours=1)
    monkeypatch.setattr(recovery,"datetime",Expired)
    with database() as db:
        key = interrupt(db,lab,"before")
        with pytest.raises(ValueError,match="time_limit"):
            resume(db,key,runner=lab)
        assert not lab.checks and not lab.calls


def test_recovery_guard_corruption(lab):
    with database() as db:
        key = interrupt(db,lab,("timing","B-n2"))
        resume(db,key,runner=lab,review=inspect(db,key)["review"],clock=lab.clock.__next__)
        db.execute("UPDATE recovery_log SET body='{}'")
        with pytest.raises(ValueError,match="recovery history"):
            inspect(db,key)
        db.execute("UPDATE timing_budget SET retry=NULL")
        with pytest.raises(ValueError,match="timing budget"):
            recover(db,key)

"""Parallel offline search with deterministic sessions and independent SQLite readers."""
from contextlib import contextmanager
from dataclasses import replace
from itertools import count
import json
import sqlite3
from threading import Barrier, Event, get_ident

import pytest

from evolab import benchmark, cli
from evolab.agent import history, scheduler
from evolab.agent.archive import replay
from evolab.agent.search import Budget
from evolab.agent.storage import database, recover
from evolab.benchmarks.tasks import TASKS
from test_history import persisted, rig
from test_tasks import simulation


def test_no_output_inside_snapshot(persisted, tmp_path, monkeypatch):
    path, _, key = persisted
    seen = []

    def check(*args, **kwargs):
        with sqlite3.connect(path, timeout=0) as other:
            other.execute("BEGIN EXCLUSIVE")
        other.close()
        seen.append(True)

    monkeypatch.setattr(history, "print", check, raising=False)
    monkeypatch.setattr(history, "save", check)
    for args in [["list"], ["events", key], ["replay", key], ["export", key, "--out", str(tmp_path)]]:
        seen.clear()
        assert cli.main(["history", "--db", str(path), *args]) == 0
        assert len(seen) >= (2 if args[0] == "export" else 1)


def test_workspace_lock_and_validation(monkeypatch, tmp_path, persisted):
    path, _, key = persisted
    root = tmp_path / "empty"
    for tasks in [["D01"], ["D02", "D02"]]:
        assert cli.main(["schedule", "--tasks", *tasks, "--runs-dir", str(root)]) == 2
    with benchmark.exclusive():
        monkeypatch.chdir(tmp_path)
        for args in (["doctor"], ["bench", "--offline"], ["search"],
                     ["verify", "--task", "D01", "--candidates", "fixtures", "--offline"],
                     ["schedule", "--tasks", "D01", "D02"]):
            assert cli.main(args if args == ["doctor"] else [*args, "--runs-dir", str(root)]) == 2
        assert cli.main(["history", "--db", str(root/"db"), "import", "missing"]) == 2
        assert cli.main(["history", "--db", str(path), "replay", key]) == 0
    assert not root.exists()


def test_schedule_cancel_before_probe(tmp_path):
    flag = tmp_path / "stop"
    flag.touch()
    args = ["schedule", "--tasks", *TASKS, "--runs-dir", str(tmp_path), "--cancel-file", str(flag)]
    assert cli.main(args) == 2
    audit = json.loads(next(tmp_path.glob("schedule-*.json")).read_text())
    assert not audit["jobs"] and len(audit["runs"]) == 3
    with database(tmp_path/"history.sqlite3", readonly=True) as db:
        for key in audit["runs"]:
            record = recover(db, key)
            assert record == replay(tmp_path, key)
            assert record["result"]["stop"] == "cancelled"


@pytest.fixture
def lab(simulation, monkeypatch):
    tasks = ["D02", "D03"]
    labs = {task: simulation(task) for task in tasks}
    barrier = Barrier(2, timeout=10)
    stop = Event()
    owner = get_ident()
    timing = Event()
    ticks = count(0, 100_000_000)

    class Runner:
        def doctor(self):
            return labs["D02"].doctor()

        def execute(self, candidate, cases):
            assert get_ident() != owner and not timing.is_set()
            if candidate.id in ("baseline", "identical", "B-n1"):
                barrier.wait()
            task = "D02" if hasattr(cases[0], "orders") else "D03"
            return labs[task].execute(candidate, cases)

    measure = benchmark._measure

    def exclusive(*args, **kwargs):
        assert not timing.is_set() and get_ident() == owner
        timing.set()
        try:
            return measure(*args, **kwargs)
        finally:
            timing.clear()

    monkeypatch.setattr(benchmark, "_measure", exclusive)
    monkeypatch.setattr(benchmark, "session", lambda src, *, task: labs[task].session(src, task=task))

    def schedule(db, trace, **kw):
        return scheduler.schedule(db, tasks, "B", Budget(**kw), trace,
                                  runner_factory=Runner, clock=ticks.__next__, cancelled=stop.is_set)
    return schedule, labs, stop


def test_parallel_candidates_single_writer_exclusive_pairs(lab):
    schedule, labs, _ = lab
    trace = []
    with database() as db:
        owners = set()
        db.set_trace_callback(lambda statement: owners.add(get_ident()))
        records = schedule(db, trace)
        assert owners == {get_ident()}
        for record in records:
            key = record["config"]["id"]
            assert record == recover(db, key)
            assert record["result"]["status"] == "completed"
            assert record["result"]["runs"][0]["selected"] == "n2"
            assert db.execute("SELECT COUNT(*) FROM measurements WHERE run_id=? AND node='n1'",
                              (key,)).fetchone() == (0,)
            assert db.execute("SELECT COUNT(*) FROM attempts WHERE run_id=? AND state='settled'",
                              (key,)).fetchone() == (3,)
    assert len({job["generation"] for job in trace}) == len(trace)
    assert all(job["accepted"] for job in trace)
    first = [j for j in trace if j["subject"] == "B-n1"]
    assert len(first) == 2 and max(j["start_ns"] for j in first) < min(j["end_ns"] for j in first)
    assert sum(j["kind"] == "timing" for j in trace) == 4
    for a in trace:
        for b in trace:
            if a is not b and "timing" in (a["kind"], b["kind"]):
                assert a["end_ns"] <= b["start_ns"] or b["end_ns"] <= a["start_ns"]


def test_deadline_before_queued_timing(lab):
    schedule, labs, _ = lab
    with database() as db:
        records = schedule(db, [], seconds=1)
        for record in records:
            assert recover(db, record["config"]["id"])["result"]["stop"] == "time_limit"
        assert not db.execute("SELECT 1 FROM attempts").fetchone()
        assert not db.execute("SELECT 1 FROM measurements WHERE valid").fetchone()


def test_timeout_precedes_later_cancellation(lab, monkeypatch):
    schedule, _, stop = lab
    execute = scheduler._execute

    def cancel_after_timeout(job):
        result = execute(job)
        if job.kind == "timing" and job.slot == "D02":
            assert result[1][-1]["failure"]["detail"] == "time_limit"
            stop.set()
        return result

    monkeypatch.setattr(scheduler, "_execute", cancel_after_timeout)
    with database() as db:
        records = schedule(db, [], seconds=3)
        assert [r["result"]["stop"] for r in records] == ["time_limit", "cancelled"]
        for record in records:
            assert recover(db, record["config"]["id"]) == record
        assert not db.execute("SELECT 1 FROM measurements WHERE valid").fetchone()


def test_worker_exception_releases_peers(lab, monkeypatch):
    schedule, labs, _ = lab
    execute = labs["D02"].execute

    def broken(candidate, cases):
        if candidate.id == "B-n1":
            raise OSError("worker stopped")
        return execute(candidate, cases)

    monkeypatch.setattr(labs["D02"], "execute", broken)
    with database() as db:
        with pytest.raises(OSError, match="worker stopped"):
            schedule(db, [])
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone() == (2,)
        key, = db.execute("SELECT run_id FROM runs WHERE state='cancelled'").fetchone()
        assert recover(db, key)["result"]["stop"] == "cancelled"


def test_partial_controller_startup_fails_before_writing(lab, monkeypatch):
    schedule, _, _ = lab
    submit = scheduler.ThreadPoolExecutor.submit

    def partial_start(pool, fn, *args):
        if args == ("D03",):
            raise RuntimeError("cannot start thread")
        return submit(pool, fn, *args)

    monkeypatch.setattr(scheduler.ThreadPoolExecutor, "submit", partial_start)
    with database() as db:
        with pytest.raises(OSError, match="cannot start search controllers"):
            schedule(db, [])
        assert not db.execute("SELECT 1 FROM runs").fetchone()


def test_retry_keeps_invalid_prefix_separate(lab, monkeypatch):
    schedule, labs, _ = lab
    session = labs["D02"].session

    @contextmanager
    def interrupt(source, *, task):
        with session(source, task=task) as side:
            if len(labs["D02"].sides) == 4:
                read = side.measure
                calls = count(1)

                def limited(cases):
                    if next(calls) == 3:
                        raise benchmark.Unavailable(f"lost response from {side.name}")
                    return read(cases)
                side.measure = limited
            yield side

    monkeypatch.setattr(labs["D02"], "session", interrupt)
    with database() as db:
        records = schedule(db, [])
        for record in records:
            assert recover(db, record["config"]["id"]) == record
        rows = db.execute("""SELECT attempt,valid,COUNT(*) FROM measurements
            WHERE run_id=? AND node='n2' GROUP BY attempt,valid ORDER BY attempt""",
                          (records[0]["config"]["id"],)).fetchall()
        assert rows == [(1, 0, 5), (2, 1, 136)]


def test_cancel_during_pair_does_not_start_peer_session(lab, monkeypatch):
    schedule, labs, stop = lab
    session = labs["D02"].session

    @contextmanager
    def interrupt(source, *, task):
        with session(source, task=task) as side:
            read = side.measure

            def limited(cases):
                if len(labs["D02"].sides) == 4:
                    stop.set()
                return read(cases)
            side.measure = limited
            yield side

    monkeypatch.setattr(labs["D02"], "session", interrupt)
    with database() as db:
        records = schedule(db, [])
        for record in records:
            assert recover(db, record["config"]["id"])["result"]["stop"] == "cancelled"
            assert record["result"]["runs"][0]["selected"] is None
        assert len(labs["D03"].sides) == 2
        assert db.execute("SELECT valid FROM measurements WHERE node='n2'").fetchall() == [(0,)]


def test_unverified_cleanup_stops_other_work(lab, monkeypatch):
    schedule, labs, _ = lab
    execute = labs["D02"].execute

    def fail(candidate, cases):
        result = execute(candidate, cases)
        if candidate.id == "B-n1":
            return result.model_copy(update={"cleanup_verified": False, "status": "runner_unavailable"})
        return result

    monkeypatch.setattr(labs["D02"], "execute", fail)
    with database() as db:
        records = schedule(db, [])
        assert [r["result"]["stop"] for r in records] == ["runner_unavailable", "cancelled"]
        assert not db.execute("SELECT 1 FROM measurements WHERE node!='identical'").fetchone()
        for record in records:
            assert recover(db, record["config"]["id"]) == record


def test_writer_error_does_not_deadlock_or_resend(lab):
    schedule, _, _ = lab
    with database() as db:
        db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON attempts
                      BEGIN SELECT RAISE(ABORT,'settlement'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="settlement"):
            schedule(db, [])
        assert db.execute("SELECT state FROM attempts").fetchall() == [("pending",)] * 2
        assert db.execute("SELECT state FROM runs").fetchall() == [("paused_unknown",)] * 2


def test_stale_and_duplicate_result():
    ticket = scheduler.Ticket("D01", "1", "run", "B", "B-n1", 8, "gate", "digest")
    call = scheduler.Call("D01", "gate", None, ticket)
    for other in (replace(ticket, generation="old"), replace(ticket, run_id="other"),
                  replace(ticket, observation=7), replace(ticket, strategy="C")):
        with pytest.raises(ValueError, match="stale"):
            call.accept(other, 1)
    call.accept(ticket, 2)
    with pytest.raises(ValueError, match="stale"):
        call.accept(ticket, 3)
    assert call.reply.result() == 2


def test_wrong_generation_never_reaches_sqlite(lab, monkeypatch):
    schedule, _, _ = lab
    execute = scheduler._execute

    def late(job):
        ticket, *rest = execute(job)
        if job.kind == "timing" and ticket.subject == "B-n2":
            ticket = replace(ticket, generation="expired")
        return (ticket, *rest)

    monkeypatch.setattr(scheduler, "_execute", late)
    with database() as db:
        with pytest.raises(ValueError, match="stale"):
            schedule(db, [])
        assert not db.execute("SELECT 1 FROM measurements WHERE node='n2'").fetchone()
        assert not db.execute("SELECT 1 FROM candidates WHERE node='n2'").fetchone()

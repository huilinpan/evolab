"""Validate a committed prefix by reconstruction, then continue the same offline run."""
from datetime import datetime, timezone
import json
from time import monotonic_ns

from evolab.agent.evaluation import Journal
from evolab.agent.history import events
from evolab.agent.model import DemoAdapter
from evolab.agent.query_demo import QueryDemo
from evolab.agent.search import _drive
from evolab.agent.storage import Recorder, _rows, _run, _wire, check_timing_budget, database, recover, transaction
from evolab.contracts import digest
from evolab.runner.docker import DockerRunner, validate_probe


class _Frontier(Exception):
    """Read-only dry run reached its first uncommitted operation."""


def _exists(db, name):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone()


def _history(db, key, stream):
    rows = []
    if _exists(db, "recovery_log"):
        for index, seq, raw, sha in db.execute(
                "SELECT generation,seq,body,sha FROM recovery_log WHERE run_id=? ORDER BY generation", (key,)):
            if (index != len(rows)+1 or not 0 <= seq < len(stream)
                    or sha != digest([key,index,seq,stream[seq]["sha"],raw])):
                raise ValueError("inconsistent recovery history")
            rows.append(dict(generation=index, seq=seq, **json.loads(raw)))
    return rows


def _timing_guard(db, key, tail):
    if not _exists(db, "timing_budget"):
        return "untracked"
    row = db.execute("SELECT request,retry FROM timing_budget WHERE run_id=? AND seq=?",
                     (key, tail["seq"])).fetchone()
    if not row:
        return "untracked"
    if row[0] != tail["body"]["key"]:
        raise ValueError("timing dispatch mismatch")
    return "exhausted" if row[1] is not None else "available"


def _plan(db, key, stream, config, sealed):
    tail = stream[-1]
    attempts = [dict(strategy=s, turn=t, request_sha=h, reserved=n, state=state)
                for s,t,h,n,state in db.execute("""SELECT strategy,turn,request_sha,reserved,state
                    FROM attempts WHERE run_id=? AND state!='settled' ORDER BY intent_seq""", (key,))]
    log = _history(db, key, stream)
    status = "ready"
    if attempts:
        status = "paused_unknown"
    elif sealed:
        status = "sealed"
    elif tail["version"] != 2:
        status = "legacy_review"
    elif tail["kind"] == "timing_started":
        state = _timing_guard(db, key, tail)
        status = {"available":"review_timing", "exhausted":"retry_exhausted",
                  "untracked":"legacy_review"}[state]
        if any(r["seq"] == tail["seq"] and r["reason"] == "process_interruption" for r in log):
            status = "retry_exhausted"
    elif tail["kind"] == "gate_started":
        status = "review_gate"
    elif tail["kind"] == "clock" and not any(e["kind"] == "probe" for e in stream):
        status = "review_probe"
    elif config["origin"] != "handwritten_simulation":
        status = "offline_adapter_required"
    report = dict(run_id=key, sealed=sealed, status=status, seq=tail["seq"], tail=tail["kind"],
                  strategy=tail["strategy"], node=tail["node"], unsettled=attempts, restarts=log)
    if status.startswith("review_"):
        report["review"] = digest([key,tail["sha"],log])
    return report


class _PrefixWriter:
    """One Recorder call commits one event in v2. Switch connections only after verification."""

    def __init__(self, shadow, count, frontier):
        self.writer = Recorder(shadow)
        self.count = count
        self.frontier = frontier

    def __getattr__(self, method):
        def write(*args):
            if self.writer.seq == self.count:
                self.frontier(method)
            return getattr(self.writer, method)(*args)
        return write


class _Continuation(Journal):
    def __init__(self, observations, **kwargs):
        super().__init__(observations, **kwargs)
        self.count = len(observations)
        self.deadline = None

    def stop(self, deadline):
        self.deadline = deadline
        return super().stop(deadline)

    def take(self, kind, key, produce, *, subject=None):
        if len(self.events) < self.count:
            return super().take(kind, key, produce, subject=subject)
        self.saved = None

        def live():
            self.recorder.frontier(kind)
            return produce()
        return super().take(kind, key, live, subject=subject)


def _compare(db, check, key):
    tail, kind = check.execute("SELECT seq,kind FROM events WHERE run_id=? ORDER BY seq DESC LIMIT 1",
                               (key,)).fetchone()
    check_timing_budget(db, check, key, pending=tail if kind == "timing_started" else None)
    for (name, actual), (_, expected) in zip(_rows(db,key), _rows(check,key), strict=True):
        if actual != expected:
            raise ValueError(f"inconsistent prefix table {name}")


def _switch(db, key, stream, plan, writer, io, runner, review):
    status = plan["status"]
    if status not in ("ready", "review_gate", "review_timing", "review_probe"):
        raise ValueError(f"resume blocked: {status}")
    if review != plan.get("review"):
        raise ValueError("inspect history recovery and confirm the current review token")
    if io.cancelled():
        raise ValueError("resume cancelled")
    runner.confirm_idle()
    prior = next((e["body"]["value"] for e in stream if e["kind"] == "probe"), None)
    probe = None
    if prior and prior["status"] == "ready":
        probe = runner.doctor()
        validate_probe(probe)
        if ({k:v for k,v in probe.items() if k != "probe_container"}
                != {k:v for k,v in prior.items() if k != "probe_container"}):
            raise ValueError("recovery environment mismatch")
    if io.cancelled():
        raise ValueError("resume cancelled")
    tail = stream[-1]
    reason = {"review_timing":"process_interruption", "review_gate":"unconfirmed_gate",
              "review_probe":"unconfirmed_probe"}.get(status, "committed_prefix")
    raw = _wire(dict(reason=reason, review=review, cleanup_checked=True,
                     probe=probe, elapsed_ns=io.clock()-io.start))
    generation = len(plan["restarts"]) + 1
    seq = tail["seq"]
    with transaction(db):
        # Recheck under the write lock. Another process may have used a different checkout.
        _compare(db, writer.db, key)
        if _history(db, key, stream) != plan["restarts"]:
            raise ValueError("stale recovery generation")
        db.execute("""CREATE TABLE IF NOT EXISTS recovery_log(
            run_id TEXT, generation INTEGER, seq INTEGER, body TEXT, sha TEXT,
            PRIMARY KEY(run_id,generation), FOREIGN KEY(run_id,seq) REFERENCES events)""")
        db.execute("INSERT INTO recovery_log VALUES(?,?,?,?,?)",
                   (key,generation,seq,raw,digest([key,generation,seq,tail["sha"],raw])))
        if status == "review_timing":
            if _timing_guard(db, key, tail) != "available":
                raise ValueError("timing retry exhausted")
            io.abandoned_key = tail["body"]["key"]
            db.execute("UPDATE timing_budget SET retry=? WHERE run_id=? AND seq=?",
                       (_wire(dict(state="abandoned", reason=reason, samples=[])),key,seq))
    writer.db = db


def _continue(db, key, *, execute, review=None, runner=None, clock=monotonic_ns, cancelled=lambda: False):
    raw, checksum = _run(db, key)
    config = json.loads(raw)
    stream = events(db, key)
    plan = _plan(db, key, stream, config, checksum is not None)
    if checksum is not None:
        record = recover(db, key)
        if execute and plan["unsettled"]:
            raise ValueError("resume blocked: paused_unknown")
        return record if execute else plan
    if stream[-1]["version"] != 2:
        if execute:
            raise ValueError("legacy prefix requires review")
        return plan
    fields = {"id","strategy","baseline","memory","model","origin","limits"}
    if config["id"] != key or set(config) not in (fields, fields | {"task"}, fields | {"task","policy"}):
        raise ValueError("invalid recovery config")
    task = config.get("task", "D01")
    adapter = DemoAdapter() if task == "D01" else QueryDemo(task)
    observations = [e["body"] for e in stream if e["observation"] is not None]
    with database() as shadow:
        def frontier(kind):
            writer = bridge.writer
            if writer.db is db:
                return
            if writer.seq != len(stream) or len(io.events) != len(observations):
                raise ValueError("inconsistent recovery boundary")
            _compare(db, shadow, key)
            if not execute:
                raise _Frontier
            if plan["unsettled"] or kind == "model":
                raise ValueError("resume blocked: paused_unknown")
            if (config["origin"], config["model"]) != (adapter.origin, adapter.name):
                raise ValueError("only the original built-in offline adapter can resume")
            # Wall budget includes downtime. Never move behind a recorded clock.
            started = datetime.strptime(key.split("-")[0], "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
            age = int((datetime.now(timezone.utc)-started).total_seconds()*1e9)
            if age < 0:
                raise ValueError("run starts in the future")
            io.start = clock() - max(io.now, age)
            if kind in ("reserve","dispatch","gate","probe") and io.deadline is not None and age >= io.deadline:
                raise ValueError("resume blocked: time_limit")
            _switch(db, key, stream, plan, writer, io, runner, review)
            if kind in ("reserve","dispatch","gate","probe") and io.stop(io.deadline):
                raise ValueError("resume blocked by recorded stop")
            if kind in ("reserve","dispatch","gate","probe") and clock()-io.start >= io.deadline:
                raise ValueError("resume blocked: time_limit")
            if kind == "clock" and observations and observations[-1]["value"] == {"status":"not_started"}:
                io._stop_cancel = True
            elif kind == "clock" and io.cancel:
                io._stop_cancel = True
            if kind == "clock" and observations and observations[-1]["kind"] == "timing":
                failure = observations[-1]["value"][-1].get("failure", {})
                if failure.get("kind") == "control":
                    io._stop_cancel = failure["detail"] == "cancelled"

        bridge = _PrefixWriter(shadow, len(stream), frontier)
        io = _Continuation(observations, recorder=bridge, clock=clock, cancelled=cancelled)
        try:
            record = _drive(config, io, runner, adapter)
        except _Frontier:
            return plan
        if not execute or bridge.writer.db is not db:
            raise ValueError("incomplete recovery boundary")
    return record


def inspect(db, key):
    return _continue(db, key, execute=False)


def resume(db, key, *, review=None, runner=None, clock=monotonic_ns, cancelled=lambda: False):
    """Caller holds the exclusive workspace lock. No online adapter is accepted."""
    if db.in_transaction:
        raise ValueError("resume requires independent durable transactions")
    return _continue(db, key, execute=True, review=review, runner=runner or DockerRunner(),
                     clock=clock, cancelled=cancelled)

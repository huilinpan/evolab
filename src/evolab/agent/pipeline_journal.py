"""Durable, single-owner pipeline dispatch. One reservation per physical attempt."""
import json
import os
import sqlite3
from contextlib import contextmanager
from time import time_ns
from uuid import uuid4

from evolab.agent.scheduler import Ticket
from evolab.agent.storage import transaction
from evolab.contracts import digest
from evolab.evidence import decode_json, read_json, write_once


class Stop(Exception):
    """A control boundary, distinct from an invalid candidate or runner failure."""


@contextmanager
def lease(folder):
    # The OS releases this lease on a crash. Cancellation uses a separate SQLite transaction.
    with (folder/"owner.lock").open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("pipeline already active") from exc
        yield


def _wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",",":"))


SCHEMA = """
CREATE TABLE run (id TEXT PRIMARY KEY, config_sha TEXT NOT NULL, state TEXT NOT NULL);
CREATE TABLE attempts (
    seq INTEGER PRIMARY KEY, slot TEXT NOT NULL, stage TEXT NOT NULL, binding TEXT NOT NULL,
    generation TEXT UNIQUE NOT NULL, units INTEGER NOT NULL, status TEXT NOT NULL,
    start_ns INTEGER NOT NULL, end_ns INTEGER, result TEXT, result_sha TEXT, usage TEXT
);
CREATE UNIQUE INDEX one_completion ON attempts(slot) WHERE status='done';
CREATE TABLE events (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, slot TEXT, instant INTEGER NOT NULL);
"""


class Journal:
    @classmethod
    def create(cls, folder, config):
        if type(config.get("budget")) is not int or not 1 <= config["budget"] <= 64:
            raise ValueError("budget must be between 1 and 64")
        path = folder/"state.sqlite"
        path.touch(exist_ok=False)
        write_once(folder/"run.json",config,compact=True)
        db = sqlite3.connect(path)
        try:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO run VALUES(?,?,'active')",(uuid4().hex,digest(config)))
            db.commit()
        finally:
            db.close()
        return cls(folder)

    def __init__(self, folder):
        path = folder/"state.sqlite"
        if not path.is_file() or path.is_symlink() or (folder/"run.json").is_symlink():
            raise ValueError("invalid pipeline directory")
        self.config = read_json(folder/"run.json")
        self.db = sqlite3.connect(path,isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA trusted_schema=OFF")
        try:
            row, = self.db.execute("SELECT * FROM run")
            self.run_id = row["id"]
            self.binding = row["config_sha"]
            if digest(self.config) != self.binding:
                raise ValueError("pipeline input changed")
        except BaseException:
            self.close()
            raise
        self.retry = False
        self.pause_after = None
        self.dispatched = 0

    def close(self):
        self.db.close()

    @property
    def state(self):
        return self.db.execute("SELECT state FROM run").fetchone()[0]

    def _event(self, kind, slot=None):
        self.db.execute("INSERT INTO events(kind,slot,instant) VALUES(?,?,?)",(kind,slot,time_ns()))

    def events(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM events ORDER BY seq")]

    def checkpoint(self):
        if self.state != "active":
            raise Stop(self.state)

    def _invalidate(self, reason):
        self.db.execute("UPDATE attempts SET status=?,end_ns=? WHERE status='pending'",(reason,time_ns()))

    def recover(self):
        with transaction(self.db):
            self.checkpoint()
            self._invalidate("interrupted")
            self._event("resume")

    def cancel(self):
        with transaction(self.db):
            if self.state == "active":
                self.db.execute("UPDATE run SET state='cancelled'")
                self._invalidate("cancelled")
                self._event("cancel")

    def finish(self):
        with transaction(self.db):
            self.checkpoint()
            if self.db.execute("SELECT 1 FROM attempts WHERE status='pending'").fetchone():
                raise Stop("pending")
            self.db.execute("UPDATE run SET state='complete'")
            self._event("complete")

    def _previous(self, slot, stage, request):
        row = self.db.execute("SELECT * FROM attempts WHERE slot=? ORDER BY seq DESC LIMIT 1",
                              (slot,)).fetchone()
        if row and (row["stage"] != stage or row["binding"] != digest(request)):
            raise ValueError("checkpoint request mismatch")
        return row

    def cached(self, slot, stage, request):
        row = self._previous(slot,stage,request)
        if row and row["status"] == "done":
            value = decode_json(row["result"].encode())
            if not isinstance(value,dict) or digest(value) != row["result_sha"]:
                raise ValueError("checkpoint result mismatch")
            return value
        return None

    def reserve(self, slot, stage, request, *, units=1, retry=False, preflight=None):
        if type(units) is not int or units not in (0,1):
            raise ValueError("invalid reservation")
        with transaction(self.db):
            self.checkpoint()
            prior = self._previous(slot,stage,request)
            if prior:
                if prior["status"]=="done" or prior["units"] != units:
                    raise ValueError("invalid redispatch")
                if prior["status"]=="pending":
                    raise Stop("pending")
                if not retry or prior["status"] not in ("timeout","interrupted"):
                    raise Stop("retry_required")
            used = self.db.execute("SELECT coalesce(sum(units),0) FROM attempts").fetchone()[0]
            denied = "budget_exhausted" if used + units > self.config["budget"] else None
            if not denied and preflight is not None:
                # Check role and token quotas in the same transaction as the reservation.
                denied = preflight(stage, self.summary()["attempts"])
            if denied:
                self._event("not_started",slot)
            else:
                generation = uuid4().hex
                binding = digest(request)
                row = self.db.execute(
                    "INSERT INTO attempts(slot,stage,binding,generation,units,status,start_ns) "
                    "VALUES(?,?,?,?,?,'pending',?)",(slot,stage,binding,generation,units,time_ns()))
                self._event("retry" if prior else "dispatch",slot)
                return Ticket("pipeline",self.binding,self.run_id,"offline-first",slot,row.lastrowid,
                              stage,binding,generation)
        raise Stop(denied)

    def settle(self, ticket, result, *, outcome="done", usage=None):
        if outcome not in ("done","timeout") or not isinstance(result,dict):
            raise ValueError("invalid settlement")
        with transaction(self.db):
            row = self.db.execute("SELECT * FROM attempts WHERE seq=?",(ticket.observation,)).fetchone()
            if (not row or self.state!="active" or row["status"]!="pending" or
                    ticket != Ticket("pipeline",self.binding,self.run_id,"offline-first",row["slot"],
                                     row["seq"],row["stage"],row["binding"],row["generation"])):
                self._event("late",ticket.subject)
                return False
            self.db.execute("UPDATE attempts SET result=?,result_sha=?,status=?,usage=?,end_ns=? WHERE seq=?",
                            (_wire(result),digest(result),outcome,_wire(usage),time_ns(),row["seq"]))
            self._event(outcome,row["slot"])
            return True

    def take(self, slot, stage, request, operation, *, units=1, preflight=None):
        self.checkpoint()
        saved = self.cached(slot,stage,request)
        if saved is not None:
            return saved
        if units and self.pause_after is not None and self.dispatched >= self.pause_after:
            self._event("pause",slot)
            raise Stop("paused")
        ticket = self.reserve(slot,stage,request,units=units,retry=self.retry,preflight=preflight)
        self.dispatched += units
        try:
            value = operation(ticket) if preflight is not None else operation()
        except TimeoutError:
            value = {"timed_out":True}
        outcome = "timeout" if value.get("timed_out") else "done"
        if not self.settle(ticket,value,outcome=outcome,usage=value.get("usage")):
            self.checkpoint()
            raise Stop("stale")
        if outcome == "timeout":
            raise Stop("timeout")
        return value

    def summary(self):
        rows = []
        for row in self.db.execute("SELECT * FROM attempts ORDER BY seq"):
            info = dict(row)
            payload = info.pop("result")
            if payload:
                body = decode_json(payload.encode())
                if digest(body) != row["result_sha"]:
                    raise ValueError("changed attempt result")
                if "cost" in body:
                    info["cost"] = body["cost"]
            info["usage"] = json.loads(row["usage"]) if row["usage"] else None
            info["usage_state"] = ("not_applicable" if not row["units"] or row["stage"]=="plan"
                                   or info.get("cost",{}).get("origin")=="replay" else
                                   "unknown" if info["usage"] is None else "reported")
            rows.append(info)
        return dict(run_id=self.run_id,budget=self.config["budget"],spent=sum(r["units"] for r in rows),
                    not_started=[e["slot"] for e in self.events() if e["kind"]=="not_started"],
                    attempts=rows)

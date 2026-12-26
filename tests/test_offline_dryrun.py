"""Synthetic R5 exercise only. No worker, provider, benchmark or real confirmation."""
from collections import Counter
from copy import deepcopy
from itertools import permutations
import json
from pathlib import Path
import runpy
import sqlite3
from types import SimpleNamespace

import pytest

from evolab.agent import model, preflight, readiness, recovery, scheduler, search
from evolab.benchmarks.tasks import PUBLIC
from evolab.contracts import Candidate, digest


def placeholder(task, number):
    spec = PUBLIC[task]
    return f"def {spec.entry}({', '.join(spec.args)}):\n    return [{number}]\n"


def fixture_plan():
    draft = runpy.run_path(str(Path(__file__).parents[1]/"plans/e19/plan.py"))["plan"]()
    assert not draft["execution_enabled"] and not draft["paid_enabled"] and draft["started"] == 0
    # Carry the order and limits only. Never use the real tasks' workload or sources.
    return dict(schema="test-only-synthetic-v1", planned=draft["planned"],
                execution_enabled=False, paid_enabled=False, started=0,
                schedule=draft["schedule"], strategies=draft["strategies"],
                tasks=[dict(id=key,source_sha256=Candidate(id="n0",source=placeholder(key,0)).sha256)
                       for key in PUBLIC])


class PowerLoss(Exception):
    pass


class Stream:
    """One transaction per synthetic observation, replayed from the same identity."""
    def __init__(self, db, key, crash):
        frozen = db.execute("SELECT trace FROM completed WHERE slot=?", (key,)).fetchone()
        self.db, self.key, self.frozen, self.crash = db, key, frozen, crash
        self.saved = []
        for seq, body, sha in db.execute(
                "SELECT seq,body,sha FROM events WHERE slot=? ORDER BY seq",(key,)):
            event = json.loads(body)
            if seq != len(self.saved) or sha != digest([key,event]):
                raise ValueError("corrupt prefix")
            self.saved.append(event)
        if frozen and digest(self.saved) != frozen[0]:
            raise ValueError("changed completed stream")

    def frontier(self, kind):
        if self.frozen:
            raise ValueError("incomplete locked prefix")

    def observe(self, event, subject=None):
        seq = event["seq"]
        if seq < len(self.saved):
            if event != self.saved[seq]:
                raise ValueError("replayed a different event")
            return
        with self.db:
            self.db.execute("INSERT INTO events VALUES(?,?,?,?)",
                            (self.key,seq,json.dumps(event),digest([self.key,event])))
        if self.crash and event["kind"]=="model":
            raise PowerLoss

    def settle(self, event, step, used):
        self.observe(event)

    # Production tables aren't touched. The test journal only needs observations.
    def ignore(self, *args):
        pass
    route = reserve = dispatch = propose = step = lock_route = ignore


class Fixture:
    def __init__(self, row, stream, fault, sent):
        self.row, self.fault, self.sent = row, fault, sent
        task = row["task"]
        self.baseline = placeholder(task,0)
        self.spec = SimpleNamespace(id=task, version="synthetic",description="fixture",
            examples=[], constraints={},contract_sha256=digest(task),profiles=[],sizes=[])
        self.io = recovery._Continuation(stream.saved, recorder=stream,
            clock=lambda: (len(self.io.events)+1)*1000,
            cancelled=lambda: fault=="cancel" and len(self.io.events)>=4)

    def complete(self, req):
        self.sent.append((self.row["sequence"],req.turn))
        if self.fault=="empty" or req.turn>=3:
            return model.simulated(req,dict(action="finish",node_id=req.context["best_id"],
                                         reason="fixture",risk="synthetic"))
        n = 1 if self.fault=="duplicate" else req.turn
        proposal = dict(action="propose",parent_id=req.context["legal_parents"][-1],
                        hypothesis=f"option {req.turn}",expected_effect="fixture",risk="synthetic",
                        source=placeholder(self.spec.id,n))
        if req.strategy=="C":
            proposal["parent_reason"]="fixture"
        return model.simulated(req,proposal)

    def _receipt(self, kind, subject, source, value):
        index = len(self.io.events)
        ticket = scheduler.Ticket(self.spec.id,"synthetic",str(self.row["sequence"]),
            self.row["strategy"],subject,index,kind,digest(source),generation="test")
        def respond():
            call = scheduler.Call(subject,kind,None,ticket)
            call.accept(ticket,value)
            return call.reply.result()
        return self.io.take(kind,digest(vars(ticket)),respond,subject=subject)

    def gate(self, name, source):
        status = "runner_unavailable" if self.fault=="runner" else "eligible"
        return self._receipt("gate",name,source,dict(status=status,feedback={"status":status},
                                                   event=len(self.io.events)))

    def pair(self, name, source, gate, deadline):
        score = 1.25 if name.endswith("1") else 1.5
        mock = dict(decision="qualified_local",retest=dict(G=score,worst=score,
                    interval=[score,score],loads={"synthetic":{"median":score}}))
        record = self._receipt("timing",name,source,dict(summary=mock,failure_code=None,
                                                      event=len(self.io.events)))
        self.io.tick()
        return record


def exercise(path, plan, *, faults=None, crash=None, sent=None):
    if (plan["schema"]!="test-only-synthetic-v1" or plan["execution_enabled"]
            or plan["paid_enabled"] or plan["started"]):
        raise ValueError("synthetic only")
    # Bind to the actual draft's order before creating a checkpoint store.
    if digest(plan) != digest(fixture_plan()):
        raise ValueError("changed test plan")
    if sent is None:
        sent=[]
    faults = faults or {}
    scope = digest([plan,sorted(faults.items())])
    db = sqlite3.connect(path)
    try:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY, scope TEXT, seal TEXT);
            CREATE TABLE IF NOT EXISTS completed (slot TEXT PRIMARY KEY, trace TEXT);
            CREATE TABLE IF NOT EXISTS events (slot TEXT, seq INTEGER, body TEXT, sha TEXT,
                                               PRIMARY KEY(slot,seq));
        """)
        with db:
            db.execute("INSERT OR IGNORE INTO meta VALUES (1,?,NULL)",(scope,))
        bound, seal = db.execute("SELECT scope,seal FROM meta WHERE id=1").fetchone()
        if scope != bound or seal is not None:
            raise ValueError("different or already sealed exercise")
        slots, audit = [], []
        halt = None
        groups = plan["schedule"]
        for i in range(0,len(groups),3):
            group = groups[i:i+3]
            noisy = faults.get(group[0]["sequence"])=="noise"
            for row in group:
                sequence, strategy = row["sequence"], row["strategy"]
                identity = {k:row[k] for k in ("sequence","task","repeat","strategy")}
                if halt or noisy:
                    slots.append(dict(**identity,decision="not_started",reason=halt or "noise_stop",
                                      selected=None,source_sha256=None,run_id=None))
                    continue
                key = digest([scope,identity])
                stream = Stream(db,key,crash==sequence)
                fixture = Fixture(row,stream,faults.get(sequence),sent)
                policy = plan["strategies"][strategy]
                expected = preflight.preview(fixture,strategy,policy)
                route = search._search(fixture,fixture,"offline-preview",strategy,
                                       search.Budget(**policy["limits"]),0,True)
                fixture.io.seal()
                steps = route["steps"]
                assert steps[0]["request_hash"] == expected["sha256"]
                assert "memory" not in steps[0]["request"]["context"]
                assert steps[0]["best_before"]=="n0"
                node = next((n for n in route["nodes"] if n["id"]==route["selected"]),None)
                if not node:
                    halt = route["stop"]
                slots.append(dict(**identity,decision=route["decision"],reason=halt,
                    selected=route["selected"],source_sha256=node["sha256"] if node else None,
                    run_id=f"20000101T000000000000Z-{i//3:08x}"))
                audit.append(dict(sequence=sequence,stream=key,steps=[s["outcome"] for s in steps],
                    first_request=expected["sha256"],observations=len(fixture.io.events),
                    gate_count=sum(e["kind"]=="gate" for e in fixture.io.events),
                    last_tick=fixture.io.now,trace=digest(fixture.io.events)))
                with db:
                    db.execute("INSERT OR IGNORE INTO completed VALUES(?,?)",(key,audit[-1]["trace"]))
        locked = readiness.lock_digest(plan,slots)
        with db:
            db.execute("UPDATE meta SET seal=? WHERE id=1",(locked,))
        return dict(synthetic=True,formal_started=0,plan=digest(plan),slots=slots,locked=locked,audit=audit)
    finally:
        db.close()


class Confirmation:
    """A separate test-only store. Only this fixture generates synthetic outcomes."""
    def __init__(self, directory, plan, locked):
        self.path, self.plan, self.locked = directory/"first.json", deepcopy(plan), locked

    def _expected(self, slots):
        if readiness.lock_digest(self.plan,slots)!=self.locked:
            raise ValueError("wrong lock")
        receipts=[]
        for item in slots:
            if item["selected"] is None:
                continue
            receipt={k:item[k] for k in ("sequence","run_id","selected","source_sha256")}
            receipt["outcome"]=("passed","failed","unavailable")[item["sequence"]%3]
            receipts.append(receipt)
        return dict(synthetic=True,plan=digest(self.plan),locked=self.locked,receipts=receipts)

    def issue(self, slots):
        envelope = self._expected(slots)
        with self.path.open("x",encoding="utf8") as f:
            json.dump(envelope,f)
        return envelope

    def verify(self, slots, envelope):
        expected = digest(self._expected(slots))
        if (type(envelope) is not dict or envelope.get("synthetic") is not True
                or digest(envelope) != expected or digest(json.loads(self.path.read_bytes())) != expected):
            raise ValueError("different plan or changed receipt")
        readiness.check_receipts(self.plan,slots,self.locked,envelope["receipts"])


@pytest.fixture(scope="module")
def spec():
    return fixture_plan()


def test_replay_interrupted_and_sealed(tmp_path,spec):
    expected = exercise(tmp_path/"clean.db",spec)
    db, sent = tmp_path/"interrupted.db", []
    with pytest.raises(PowerLoss):
        exercise(db,spec,crash=17,sent=sent)
    with pytest.raises(ValueError):
        exercise(db,spec,faults={5:"runner"})
    resumed = exercise(db,spec,sent=sent)
    assert expected==resumed and len(set(sent))==len(sent)==126
    assert len(resumed["slots"])==54 and len({r["stream"] for r in resumed["audit"]})==54
    for repeat in (1,2,3):
        strategies="".join(s["strategy"] for s in resumed["slots"] if s["repeat"]==repeat)
        assert {strategies[i:i+3] for i in range(0,18,3)}==set(map("".join,permutations("ABC")))
    for task in PUBLIC:
        strategies=[r["strategy"] for r in resumed["slots"] if r["task"]==task]
        assert all(sorted(strategies[i::3])==list("ABC") for i in range(3))
    with pytest.raises(ValueError):
        exercise(db,spec)
    with pytest.raises(ValueError):
        preflight.preflight(spec,None)
    with pytest.raises(ValueError):
        exercise(tmp_path/"bad.db",dict(spec,schema="e20-draft-v1"))
    with pytest.raises(ValueError,match="changed test plan"):
        exercise(tmp_path/"changed.db",dict(spec,schedule=spec["schedule"][::-1]))


@pytest.mark.parametrize("failure",["runner","cancel"])
def test_interrupt_stops_dispatch(tmp_path,spec,failure):
    sent=[]
    result=exercise(tmp_path/"fault.db",spec,faults={4:failure},sent=sent)
    assert result["slots"][3]["decision"]=="inconclusive"
    assert result["slots"][3]["reason"]=={"runner":"runner_unavailable","cancel":"cancelled"}[failure]
    assert max(seq for seq,_ in sent)==4
    assert all(s["decision"]=="not_started" for s in result["slots"][4:])


def test_decline_duplicate_and_noise(tmp_path,spec):
    result=exercise(tmp_path/"fault.db",spec,faults={2:"empty",3:"duplicate",4:"noise"})
    assert result["slots"][1]["decision"]=="keep_baseline"
    assert result["audit"][1]["steps"]==["finish"]
    assert result["audit"][2]["steps"]==["qualified_local","duplicate","finish"]
    assert result["audit"][2]["gate_count"]==1
    assert [r["reason"] for r in result["slots"][3:6]]==["noise_stop"]*3
    assert len(result["slots"])==54 and result["slots"][6]["selected"]


def test_prefix_rejects_corruption_and_duplicate(tmp_path,spec):
    path=tmp_path/"events.db"
    with pytest.raises(PowerLoss):
        exercise(path,spec,crash=2)
    db=sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO events SELECT * FROM events LIMIT 1")
    db.execute("UPDATE events SET sha='bad'")
    db.commit()
    db.close()
    with pytest.raises(ValueError,match="corrupt prefix"):
        exercise(path,spec)


def test_resume_cannot_repeat_a_committed_slot(tmp_path,spec):
    path=tmp_path/"truncated.db"
    with pytest.raises(PowerLoss):
        exercise(path,spec,crash=2)
    db=sqlite3.connect(path)
    db.execute("DELETE FROM events WHERE slot IN (SELECT slot FROM completed)")
    db.commit()
    db.close()
    sent=[]
    with pytest.raises(ValueError,match="changed completed stream"):
        exercise(path,spec,sent=sent)
    assert sent==[]


def test_confirmation_is_separate_and_single_use(tmp_path,spec):
    trial=exercise(tmp_path/"run.db",spec)
    slots=trial["slots"]
    assert "receipts" not in trial
    confirm=Confirmation(tmp_path,spec,trial["locked"])
    with pytest.raises(ValueError):
        confirm.issue(slots[::-1])
    changed=deepcopy(slots)
    changed[1]["selected"]="n1"
    with pytest.raises(ValueError):
        confirm.issue(changed)
    first=confirm.issue(slots)
    confirm.verify(slots,first)
    saved=confirm.path.read_bytes()
    for marker in (None, False, 1, "true"):
        changed=deepcopy(first)
        if marker is None:
            del changed["synthetic"]
        else:
            changed["synthetic"]=marker
        confirm.path.write_text(json.dumps(changed))
        with pytest.raises(ValueError):
            confirm.verify(slots,json.loads(confirm.path.read_bytes()))
    for i in (0, 1, 2, 53):
        changed=deepcopy(first)
        row=changed["receipts"][i]
        row["outcome"]="failed" if row["outcome"]=="passed" else "passed"
        confirm.path.write_text(json.dumps(changed))
        with pytest.raises(ValueError):
            confirm.verify(slots,json.loads(confirm.path.read_bytes()))
    confirm.path.write_bytes(saved)
    confirm.verify(slots,first)
    assert Counter(r["outcome"] for r in first["receipts"])==dict(passed=18,failed=18,unavailable=18)
    with pytest.raises(FileExistsError):
        Confirmation(tmp_path,spec,trial["locked"]).issue(slots)
    with pytest.raises(ValueError):
        confirm.verify(slots,dict(first,plan="0"*64))
    for other in (first["receipts"][:-1],first["receipts"][::-1],first["receipts"]+[first["receipts"][0]]):
        with pytest.raises(ValueError):
            readiness.check_receipts(spec,slots,trial["locked"],other)

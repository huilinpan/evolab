"""Durability tests. Candidate execution, model responses and timing are simulated."""
from itertools import count
import json
import os
import sqlite3

import pytest

from evolab import benchmark, cli
from evolab.agent.archive import render, save
from evolab.agent.evaluation import Journal
from evolab.agent.history import events
from evolab.agent.model import DemoAdapter, Response
from evolab.agent.search import run
from evolab.agent.storage import Recorder, database, ingest, recover
from test_search import rig, Script


def search(db, rig, **kwargs):
    return run(runner=rig, journal=Journal(clock=count(0,100_000_000).__next__,
               recorder=Recorder(db),cancelled=lambda:rig.cancel), **kwargs)


@pytest.fixture
def persisted(rig, tmp_path):
    path = tmp_path / "runs.sqlite3"
    with database(path) as db:
        x = search(db,rig,strategy="BC")
    return path, x, x["config"]["id"]


def test_live_reopen_and_cursor(persisted, tmp_path, monkeypatch, capsys):
    path, record, key = persisted
    stamp = path.stat().st_mtime_ns
    def never(*args, **kwargs):
        pytest.fail("replay dispatched work")
    monkeypatch.setattr(benchmark,"exclusive",never)
    monkeypatch.setattr(benchmark,"session",never)
    monkeypatch.setattr(benchmark.DockerRunner,"doctor",never)
    monkeypatch.setattr(DemoAdapter,"complete",never)
    with database(path,readonly=True) as db:
        assert recover(db,key)==record
        log = events(db,key)
        assert [item["seq"] for item in log]==list(range(len(log)))
        assert log[0]["kind"]=="started" and log[-1]["kind"]=="finished"
        assert events(db,key,6)==log[7:] and events(db,key,len(log)-1)==[]
        assert [e["body"] for e in log if e["observation"] is not None]==record["events"]
        assert all(e["task"]=="D01" and e["task_version"]=="1.0.0" for e in log)
        assert all(e["version"]==2 for e in log)
        for item in log:
            if item["kind"] in ("gate_started","timing_started"):
                result=log[item["seq"]+1]
                assert result["kind"]+"_started"==item["kind"]
                assert result["body"]["key"]==item["body"]["key"]
        proposals=[e for e in log if e["kind"]=="proposed"]
        assert [e["body"]["used"]["proposals"] for e in proposals]==[1,2,1,2,3]
        assert db.execute("SELECT count(*) FROM measurements").fetchone()==(508,)
        assert db.execute("SELECT count(*) FROM attempts WHERE state='settled'").fetchone()==(7,)
        assert db.execute("SELECT count(*) FROM candidates WHERE node='n1'").fetchone()==(2,)
        assert db.execute("SELECT count(*) FROM measurements WHERE node='n1'").fetchone()==(0,)
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM runs")
    args = ["history","--db",str(path)]
    assert cli.main(args+["replay",key])==0
    assert capsys.readouterr().out==render(record)
    assert cli.main(args+["export",key,"--out",str(tmp_path)])==0
    assert cli.main(args+["export",key,"--out",str(tmp_path)])==2
    assert path.stat().st_mtime_ns==stamp


def test_atomic_import_and_exactly_once(persisted,tmp_path):
    path, x, key = persisted
    folder = save(x,tmp_path/"archive")
    with database(path) as db:
        assert ingest(db,folder)=="unchanged"
        assert db.execute("SELECT count(*) FROM attempts").fetchone()==(7,)
        x["config"]["origin"]="other_simulation"
        other=save(x,tmp_path/"other")
        with pytest.raises(ValueError,match="conflicting"):
            ingest(db,other)
        assert recover(db,key)["config"]["origin"]!="other_simulation"
    with database() as db:
        db.execute("CREATE TRIGGER fail BEFORE INSERT ON candidates BEGIN SELECT RAISE(ABORT,'fail'); END")
        with pytest.raises(sqlite3.IntegrityError):
            ingest(db,folder)
        for table in ("runs","task_versions","attempts","events","routes"):
            assert not list(db.execute(f"SELECT * FROM {table}"))
        db.execute("DROP TRIGGER fail")
        assert ingest(db,folder)=="imported"
        assert ingest(db,folder)=="unchanged"


def test_import_bad_report(persisted,tmp_path):
    _, x, _ = persisted
    folder=save(x,tmp_path)
    (folder/"report.md").write_text("conflicting",encoding="utf8")
    with database() as db, pytest.raises(ValueError,match="artifact"):
        ingest(db,folder)


@pytest.mark.parametrize("sql",[
    "UPDATE routes SET selected='n0'",
    "UPDATE candidates SET parent='n4' WHERE node='n1'",
    "UPDATE attempts SET reserved=0",
    "DELETE FROM measurements WHERE sample=0",
    "DELETE FROM artifacts WHERE path='checksum.txt'",
    "UPDATE task_versions SET version='bad'",
    "DELETE FROM events WHERE seq=2",
    "UPDATE events SET version=99 WHERE seq=1",
])
def test_damage_rejected(persisted, sql, capsys):
    path, _, key = persisted
    with database(path) as db:
        db.execute(sql)
    assert cli.main(["history","--db",str(path),"replay",key])==2
    out,err=capsys.readouterr()
    assert not out and err and "Traceback" not in err


def test_crash_after_reservation_no_redispatch(rig,tmp_path):
    path=tmp_path/"crash.sqlite3"
    calls=[]
    class Interrupted:
        name="script"
        origin="test_simulation"
        def complete(self,req):
            calls.append(req.key)
            with database(path,readonly=True) as reader:
                assert reader.execute("SELECT state FROM runs").fetchone()==("paused_unknown",)
                assert reader.execute("SELECT state FROM attempts").fetchone()==("pending",)
            raise KeyboardInterrupt
    with database(path) as db, pytest.raises(KeyboardInterrupt):
        search(db,rig,adapter=Interrupted(),strategy="B")
    with database(path,readonly=True) as db:
        key,=db.execute("SELECT run_id FROM runs").fetchone()
        assert events(db,key)[-1]["kind"]=="model_intent"
        usage=json.loads(db.execute("SELECT used FROM routes").fetchone()[0])
        assert usage["requests"]==1 and usage["tokens"]==db.execute("SELECT reserved FROM attempts").fetchone()[0]
        with pytest.raises(ValueError,match="unfinished"):
            recover(db,key)
        assert len(calls)==1


def test_intent_and_event_commit_before_dispatch_or_neither(rig):
    script=Script("unused")
    with database() as db:
        db.execute("CREATE TRIGGER fail BEFORE INSERT ON attempts BEGIN SELECT RAISE(ABORT,'fail'); END")
        with pytest.raises(sqlite3.IntegrityError):
            search(db,rig,strategy="B",adapter=script)
        assert not script.requests
        assert not db.execute("SELECT 1 FROM events WHERE kind='model_intent'").fetchone()
        assert json.loads(db.execute("SELECT used FROM routes").fetchone()[0])["tokens"]==0


def test_billing_unknown_is_a_sealed_pause(rig):
    error=Response(text="",usage=None,finish_reason="error",error="provider_error")
    script=Script(error,"unused")
    with database() as db:
        x=search(db,rig,strategy="BC",adapter=script)
        assert db.execute("SELECT state, stop FROM runs").fetchone()==("paused_unknown","usage_unknown")
        assert db.execute("SELECT state,usage FROM attempts").fetchone()==("unknown",None)
        assert recover(db,x["config"]["id"])==x and len(script.requests)==1


@pytest.mark.parametrize("reason",["cancelled","noise_stop"])
def test_stopped_prefix_is_not_a_win(rig,reason):
    rig.interrupt=reason=="cancelled"
    rig.noisy=reason=="noise_stop"
    with database() as db:
        x=search(db,rig,strategy="B")
        assert recover(db,x["config"]["id"])["result"]["stop"]==reason
        assert not db.execute("SELECT 1 FROM routes WHERE selected IS NOT NULL").fetchone()
        if rig.interrupt:
            assert db.execute("SELECT count(*) FROM measurements WHERE valid=0").fetchone()==(2,)


def test_unknown_database_and_readonly_open(tmp_path,capsys):
    path=tmp_path/"unknown.sqlite3"
    assert cli.main(["history","--db",str(path),"list"])==2 and not path.exists()
    db=sqlite3.connect(path)
    db.execute("PRAGMA user_version=77")
    db.close()
    before=path.read_bytes()
    with pytest.raises(ValueError):
        with database(path):
            pytest.fail()
    assert path.read_bytes()==before


def test_timing_lock_blocks_database_creation(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    with benchmark.exclusive():
        assert cli.main(["search","--runs-dir","blocked"])==2
        assert not (tmp_path/"blocked").exists()


@pytest.mark.docker
@pytest.mark.skipif(os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="live Docker required")
def test_cli_persists_live_baseline_rejection(tmp_path, capsys):
    from evolab.agent.query_demo import SCRIPTS
    source = tmp_path / "baseline.py"
    source.write_text(SCRIPTS["D02"].sources[0], encoding="utf8")
    assert cli.main(["search","--task","D02","--runs-dir",str(tmp_path),
                     "--baseline",str(source),"--offline"]) == 2
    capsys.readouterr()
    with database(tmp_path/"history.sqlite3",readonly=True) as db:
        key, = db.execute("SELECT run_id FROM runs").fetchone()
        x = recover(db,key)
        assert x["result"]["stop"] == "baseline_failed"
        assert x["result"]["baseline"]["status"] == "wrong_answer"
        assert not db.execute("SELECT 1 FROM attempts").fetchone()
        assert not db.execute("SELECT 1 FROM measurements").fetchone()
        assert [e["kind"] for e in events(db,key) if e["node"]=="baseline"] == ["gate_started","gate"]
        assert render(x) == (tmp_path/key/"report.md").read_text("utf8")

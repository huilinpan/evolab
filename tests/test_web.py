"""Local read-only UI, explicit offline dispatch, evidence and SSE tests."""
import json
from threading import Event

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient

from evolab import benchmark
from evolab.agent.archive import render
from evolab.agent.model import DemoAdapter
from evolab.agent.storage import database, recover
from evolab.web import service
from evolab.web.app import create_app
from evolab.web.views import budgets
from test_history import persisted, rig
from test_recovery import interrupt

HEAD = {"X-EvoLab":"offline", "Idempotency-Key":"once"}
BODY = {"task":"D01","strategy":"B"}


def client(app):
    return TestClient(app,base_url="http://127.0.0.1")


def ids(response):
    assert response.status_code==200 and response.headers["content-type"].startswith("text/event-stream")
    assert "event: end" in response.text
    return [int(line[4:]) for line in response.text.splitlines() if line.startswith("id: ")]


def test_readonly_and_resume_cursor(tmp_path, persisted, monkeypatch):
    path, record, key = persisted
    original = path.read_bytes()
    def never(*a, **kw):
        pytest.fail("replay dispatched work")
    monkeypatch.setattr(DemoAdapter,"complete",never)
    monkeypatch.setattr(benchmark.DockerRunner,"doctor",never)
    monkeypatch.setattr(benchmark,"exclusive",never)
    url = "/runs/"+key
    with client(create_app(tmp_path/"new",[path])) as c:
        assert c.get("/").status_code == 200 and c.get("/assets/app.js").status_code == 200
        assert c.get("/runs").json()["allow_run"] is False
        view = c.get(url).json()
        assert view["certification"]=="verified" and not view["can_resume"]
        assert c.get(url+"/report").text==render(record)
        assert [r["selected"] for r in view["routes"]]==[r["selected"] for r in record["result"]["runs"]]
        assert "source" not in view["routes"][0]["nodes"][0]
        assert "stdout" not in json.dumps(view)
        end = len(view["events"])
        assert ids(c.get(url+"/events")) == list(range(end))
        assert ids(c.get(url+"/events?after=9",headers={"Last-Event-ID":"17"})) == list(range(18,end))
        assert ids(c.get(url+"/events?after=17",headers={"Last-Event-ID":"9"})) == list(range(18,end))
        assert ids(c.get(url+f"/events?after={end-1}")) == []
        assert c.get(url+"/events?after=-2").status_code==422
        assert c.get(url+"/events",headers={"Last-Event-ID":"x"}).status_code==422
        assert c.post("/runs",json=BODY,headers=HEAD).status_code==403
        assert c.post(url+"/resume",json={},headers=HEAD).status_code==403
        assert c.get("/runs/absent").status_code == 404
    assert original==path.read_bytes() and not (tmp_path/"new").exists()


def test_invalid_archive_never_shows_scores(tmp_path,persisted):
    path,_,key = persisted
    with database(path) as db:
        db.execute("UPDATE routes SET selected='fake'")
    with client(create_app(tmp_path/"own",[path],allow_run=True)) as c:
        url="/runs/"+key
        view=c.get(url).json()
        assert view["original_state"]=="completed" and view["certification"]=="rejected"
        assert view["routes"]==[] and view["events"]==[]
        assert c.get(url+"/report").status_code==409
        assert c.post(url+"/resume",json={},headers=HEAD).status_code==403


def test_route_budget_clocks():
    def clock(t):
        return {"kind":"clock","body":{"value":[t,False]}}
    def opened(s):
        return {"kind":"route_started","strategy":s,"body":{"seconds":5}}
    end={"kind":"route_closed"}
    total,routes=budgets([clock(391000000),clock(8648808000),opened("B"),clock(8663808000),end])
    b=routes["B"]
    assert b["elapsed_ns"]==15000000 and b["charged_ns"]==total==8663808000
    assert b["deadline_ns"]==5000000000 and b["remaining_ns"]==0
    _,routes=budgets([clock(453000000),clock(460000000),opened("B"),clock(3891000000),end,
                      clock(8340612000),{"kind":"route_started","strategy":"C","body":{"seconds":8}},
                      clock(9168612000),end])
    c=routes["C"]
    assert c["deadline_ns"]==11438000000 and c["remaining_ns"]==2269388000
    assert c["charged_ns"]==5730612000 and c["elapsed_ns"]==828000000


def test_create_idempotency_cancel_reopen(tmp_path,rig,monkeypatch):
    entered, release = Event(),Event()
    original = service.run
    doctor = rig.doctor
    def hold():
        entered.set()
        assert release.wait(10)
        return doctor()
    monkeypatch.setattr(rig,"doctor",hold)
    monkeypatch.setattr(service,"run",lambda **kw:original(**kw,runner=rig))
    with client(create_app(tmp_path,allow_run=True)) as c:
        try:
            r=c.post("/runs",json=BODY,headers=HEAD)
            assert r.status_code==202 and entered.wait(5)
            url="/runs/"+r.json()["id"]
            assert c.get(url).json()["active"]
            assert c.post("/runs",json=BODY,headers=HEAD).json()==r.json()
            assert c.post("/runs",json=dict(BODY,strategy="C"),headers=HEAD).status_code==409
            assert c.post("/runs",json=BODY,headers={**HEAD,"Idempotency-Key":"other"}).status_code==409
            assert c.post(url+"/cancel",json={},headers=HEAD).status_code==202
        finally:
            release.set()
        seq=ids(c.get(url+"/events"))
        result=c.get(url).json()
        assert seq==list(range(len(result["events"])))
        assert result["original_stop"]=="cancelled" and not result["active"]
    with client(create_app(tmp_path,allow_run=True)) as c:
        assert c.post("/runs",json=BODY,headers=HEAD).json()==r.json()
        assert len(c.get("/runs").json()["runs"])==1
    with database(tmp_path/"history.sqlite3",readonly=True) as db:
        assert not db.execute("SELECT 1 FROM attempts").fetchall()


def test_pending_never_retried(tmp_path,rig,monkeypatch):
    path=tmp_path/"history.sqlite3"
    with database(path) as db:
        key=interrupt(db,rig,"pending")
    monkeypatch.setattr(service,"resume",lambda *a,**k:pytest.fail("resent"))
    with client(create_app(tmp_path,allow_run=True)) as c:
        url="/runs/"+key
        data=c.get(url).json()
        assert data["recovery"]["status"]=="paused_unknown"
        assert data["recovery"]["unsettled"][0]["reserved"]==3543
        for _ in range(2):
            assert c.post(url+"/resume",json={},headers=HEAD).status_code==409
        assert c.get(url).json()==data


def test_resume_unconfirmed_gate(tmp_path,rig,monkeypatch):
    path=tmp_path/"history.sqlite3"
    with database(path) as db:
        key=interrupt(db,rig,("gate","B-n1"))
    original=service.resume
    rig.confirm_idle=lambda:None
    monkeypatch.setattr(service,"resume",lambda *a,**kw:original(*a,**kw,runner=rig,clock=rig.clock.__next__))
    with client(create_app(tmp_path,allow_run=True)) as c:
        url="/runs/"+key
        plan=c.get(url).json()["recovery"]
        assert c.post(url+"/resume",json={},headers=HEAD).status_code==409
        assert c.post(url+"/resume",json={"review":"0"*64},headers=HEAD).status_code==409
        assert c.post(url+"/resume",json={"review":plan["review"]},headers=HEAD).status_code==202
        assert ids(c.get(url+"/events?after="+str(plan["seq"])))[0]==plan["seq"]+1
        result=c.get(url).json()
        assert result["restarts"]==1 and result["certification"]=="verified"
        assert c.post(url+"/resume",json={},headers=HEAD).status_code==409
    with database(path,readonly=True) as db:
        assert recover(db,key)["result"]["stop"]=="completed"
        assert db.execute("SELECT count(*) FROM attempts").fetchone()==(3,)


def test_explicit_offline_only(tmp_path):
    with client(create_app(tmp_path,allow_run=True)) as c:
        assert c.post("/runs",json=BODY).status_code==403
        assert c.post("/runs",json=BODY,headers={"X-EvoLab":"offline"}).status_code==422
        assert c.post("/runs",json=BODY,headers={**HEAD,"Origin":"https://example.org"}).status_code==403
        for update in ({"source":"pass"},{"task":"T01"},{"strategy":"P"},{"model":"unknown"},
                       {"budget":{"tokens":40001}},{"budget":{"seconds":True}}):
            assert c.post("/runs",json={**BODY,**update},headers=HEAD).status_code==422
    assert not (tmp_path/"history.sqlite3").exists()

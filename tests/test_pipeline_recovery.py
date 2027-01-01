"""Each provider attempt reserves once. A superseded reply never creates a node."""
import sqlite3
from dataclasses import replace

import pytest


@pytest.fixture
def api():
    from evolab.agent import pipeline_journal
    return pipeline_journal


def journal(api,path,budget=4):
    return api.Journal.create(path, {"version":1,"budget":budget,"input":"demo"})


def test_shares_budget_across_stages(api,tmp_path):
    db=journal(api,tmp_path)
    for i, stage in enumerate(["plan","generate","repair","search"]):
        key="op"+str(i)
        ticket=db.reserve(key,stage,{"i":i})
        assert db.settle(ticket,{"n":i},usage={"completion_tokens":5})
        assert db.cached(key,stage,{"i":i})=={"n":i}
    with pytest.raises(api.Stop,match="budget_exhausted"):
        db.reserve("next","search",{})
    assert db.summary()["spent"]==4
    assert db.summary()["not_started"]==["next"]
    assert len(db.summary()["attempts"])==4
    assert db.take("verify","gate",{},lambda:{"ok":True},units=0)=={"ok":True}
    db.close()


@pytest.mark.parametrize("state",["timeout","interrupted"])
def test_recovery_needs_explicit_budgeted_retry(api,tmp_path,state):
    db=journal(api,tmp_path,2)
    old=db.reserve("op","generate",{"request":1})
    if state=="timeout":
        assert db.settle(old,{"error":"timeout"},outcome="timeout")
    db.close()
    db=api.Journal(tmp_path)
    db.recover()
    with pytest.raises(api.Stop,match="retry_required"):
        db.reserve("op","generate",{"request":1})
    new=db.reserve("op","generate",{"request":1},retry=True)
    assert not db.settle(old,{"source":"late"})
    assert not db.settle(replace(new,run_id="wrong"),{"source":"wrong run"})
    assert db.settle(new,{"source":"one"})
    assert not db.settle(new,{"source":"duplicate"})
    assert db.cached("op","generate",{"request":1})=={"source":"one"}
    assert db.summary()["spent"]==2
    assert db.summary()["attempts"][0]["usage_state"]=="unknown"
    assert [r["status"] for r in db.summary()["attempts"]]==[state,"done"]
    assert sum(e["kind"]=="late" for e in db.events())==3
    db.close()


def test_cancel_during_dispatch_is_terminal(api,tmp_path):
    db=journal(api,tmp_path)
    ticket=db.reserve("op","repair",{})
    other=api.Journal(tmp_path)
    other.cancel()
    other.close()
    assert not db.settle(ticket,{"source":"late"})
    with pytest.raises(api.Stop,match="cancelled"):
        db.reserve("next","generate",{})
    assert db.summary()["spent"]==1 and db.summary()["attempts"][0]["status"]=="cancelled"
    assert not db.cached("op","repair",{})
    db.close()


def test_cancelled_callback_is_not_applied(api,tmp_path):
    db=journal(api,tmp_path)
    def cancel():
        db.cancel()
        return {"answer":1}
    with pytest.raises(api.Stop,match="cancelled"):
        db.take("op","search",{},cancel)
    assert db.summary()["spent"]==1 and not db.cached("op","search",{})
    db.close()


def test_duplicate_handlers_and_quota(api,tmp_path):
    db=journal(api,tmp_path,1)
    first=db.reserve("op","generate",{})
    with pytest.raises(api.Stop,match="pending"):
        db.reserve("op","generate",{},retry=True)
    db.settle(first,{},outcome="timeout")
    with pytest.raises(api.Stop,match="budget_exhausted"):
        db.reserve("op","generate",{},retry=True)
    assert db.summary()["spent"]==1
    db.close()


def test_prefix_replay_and_request_binding(api,tmp_path):
    db=journal(api,tmp_path)
    f=lambda:{"text":"candidate"}
    assert db.take("k","generate",{},f)==f()
    db.close()
    db=api.Journal(tmp_path)
    db.recover()
    assert db.take("k","generate",{},lambda:pytest.fail("regenerated"))==f()
    assert db.summary()["spent"]==1
    for kind,payload in [("generate",{"edited":True}),("search",{})]:
        with pytest.raises(ValueError):
            db.cached("k",kind,payload)
    with pytest.raises(ValueError):
        db.reserve("k","generate",{})
    db.close()


def test_keyboard_interrupt_keeps_reservation(api,tmp_path):
    db=journal(api,tmp_path)
    def failed():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        db.take("op","generate",{},failed)
    db.close()
    db=api.Journal(tmp_path)
    db.recover()
    assert db.summary()["attempts"][0]["status"]=="interrupted"
    assert db.summary()["spent"]==1
    db.close()


def test_result_drift_and_config_drift_rejected(api,tmp_path):
    db=journal(api,tmp_path)
    db.take("op","generate",{},lambda:{"v":1})
    db.close()
    with sqlite3.connect(tmp_path/"state.sqlite") as con:
        con.execute("update attempts set result='{}'")
    with pytest.raises(ValueError):
        api.Journal(tmp_path).cached("op","generate",{})
    (tmp_path/"run.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        api.Journal(tmp_path)


def test_lease_prevents_parallel_resume(api,tmp_path):
    with api.lease(tmp_path):
        with pytest.raises(ValueError):
            with api.lease(tmp_path):
                pytest.fail("second owner")
    with api.lease(tmp_path):
        pass

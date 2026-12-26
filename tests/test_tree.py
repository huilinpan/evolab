"""E18 checks use synthetic observations, never execute candidate code."""
import json
from statistics import median

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from evolab.agent.model import Response
from evolab.agent.storage import database
from evolab.web.app import create_app
from evolab.web.tree import patch
from test_history import persisted, rig, search
from test_recovery import interrupt
from test_search import Script, proposal
from test_web import client


def test_branch_comparison_and_measurement_basis(tmp_path, persisted):
    path, record, key = persisted
    before = path.read_bytes()
    url = "/runs/" + key
    with client(create_app(tmp_path/"own", [path])) as c:
        result = c.get(url).json()
        r = result["routes"][-1]
        assert all("source" not in n and "patch" not in n for n in r["nodes"])
        assert [(n["id"], n["parent"]) for n in r["nodes"]] == [
            ("n0", None), ("n1", "n0"), ("n2", "n0"), ("n3", "n1")]
        path3 = url + "/tree/C/n3"
        data = c.get(path3).json()
        other = c.get(path3+"?base=baseline").json()
        assert data["base"] == "n1" and other["base"] == "n0"
        assert data["proposal"]["parent_reason"] and other["patch"] != data["patch"]
        assert "-    active = set()" in data["patch"] and "+    active = {}" in data["patch"]
        assert data["gate"] == "eligible"
        assert "request" not in json.dumps(data)
        assert c.get(url+"/tree/C/n0").json()["baseline"] == record["config"]["baseline"]
        assert c.get(url+"/tree/C/n1").json()["performance"] is None
        assert c.get(url+"/tree/B/n3").status_code == 404
        assert c.get(url+"/tree/A/n0").status_code == 404
        assert c.get(path3+"?base=n2").status_code == 422
        stats = data["performance"]
        assert stats["phase"] == "retest" and len(stats["loads"]) == 4
        with database(path, readonly=True) as db:
            for load in stats["loads"]:
                for side in ("base", "test"):
                    times = db.execute("""SELECT ns,repeats FROM measurements WHERE run_id=?
                        AND strategy='C' AND node='n3' AND stage='pair' AND phase='retest'
                        AND valid=1 AND load=? AND side=?""", (key,load["name"],side)).fetchall()
                    assert len(times) == load["pairs"] == 10
                    assert load[side+"_ns"] == median(n / repeats for n, repeats in times)
        assert [s["node"] for s in r["ledger"]] == ["n1","n2","n3",None]
        assert r["ledger"][-1]["outcome"] == "finish"
        for name, total in r["used"].items():
            assert total == sum(s["delta"][name] for s in r["ledger"])
    assert before == path.read_bytes()


def test_invalid_or_open_run_never_returns_code(tmp_path, persisted, rig):
    path, _, key = persisted
    with database(path) as db:
        db.execute("UPDATE candidates SET parent='n0' WHERE node='n3'")
        pending = interrupt(db, rig, "pending")
    with client(create_app(tmp_path/"own", [path])) as c:
        for k in (key, pending):
            for node in ("n0", "n1"):
                result = c.get(f"/runs/{k}/tree/B/{node}")
                assert result.status_code == 409 and "def " not in result.text


def test_duplicate_and_non_node_charges(tmp_path, rig):
    path = tmp_path/"db"
    with database(path) as db:
        record = search(db, rig, strategy="B", adapter=Script(
            proposal("n0"), proposal("n1"), proposal("n0"),
            dict(action="finish", node_id="n2", reason="done", risk="none")))
    url = "/runs/"+record["config"]["id"]
    with client(create_app(tmp_path/"own", [path])) as c:
        data = c.get(url+"/tree/B/n2").json()
        assert data["reused"] == "n1" and data["patch"] == ""
        assert data["gate"] is None and data["performance"] is None
        steps = c.get(url).json()["routes"][0]["ledger"]
        assert [s["outcome"] for s in steps] == ["qualified_local","duplicate","invalid_parent","finish"]
        assert steps[2]["node"] is None and steps[2]["delta"]["tokens"] > 0


def test_unknown_is_held_not_billed(tmp_path, rig):
    path = tmp_path/"db"
    with database(path) as db:
        record = search(db,rig,strategy="B",adapter=Script(
            Response(text="",usage=None,finish_reason="error",error="provider_error")))
    with client(create_app(tmp_path/"own", [path])) as c:
        r = c.get("/runs/"+record["config"]["id"]).json()["routes"][0]
        step, = r["ledger"]
        assert step["held"] == step["cumulative"] == r["used"]["tokens"] > 0
        assert step["node"] is None and r["selected"] is None


def test_unified_diff_preserves_missing_lf_and_unicode():
    text = patch("x = '甲'\r\ny = 2", "x = '甲'\r\ny = 3\n", "example")
    assert text == ("--- a/example.py\n+++ b/example.py\n@@ -1,2 +1,2 @@\n"
                    " x = '甲'\r\n-y = 2\n\\ No newline at end of file\n+y = 3\n")

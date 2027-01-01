"""Local workspace contract, CLI parity, boundaries and interruption handling."""
import json
import time
from pathlib import Path
from threading import Event

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient
from evolab import cli
from evolab.web.app import create_app
from test_pipeline_cli import fake

API="/api/workspace"
HEAD={"X-EvoLab":"offline"}
RUNS="按原顺序统计每段连续相同的整数，返回编号与次数。"
UNIQUE="按首次出现顺序对字符串去重。"


@pytest.fixture(autouse=True)
def replay_error(monkeypatch):
    # The bundled cycle has a different incorrect first answer from the CLI unit fixture.
    steps=json.loads(Path("plans/generation/general-demo/cycle.json").read_bytes())["steps"]
    monkeypatch.setattr("test_pipeline_cli.BAD",steps[0]["response"]["source"])


def client(root,enabled=True):
    return TestClient(create_app(root,allow_run=enabled),base_url="http://127.0.0.1")


def post(c,route,**data):
    return c.post(API+route,json=data,headers=HEAD)


def project(c):
    response=post(c,"/projects",name="中文测试项目")
    assert response.status_code==201,response.text
    return response.json()["id"]


def new(c,req=RUNS):
    proj=project(c)
    url="/projects/"+proj+"/tasks"
    response=post(c,url,requirement=req)
    assert response.status_code==201,response.text
    return url+"/"+response.json()["id"],response.json()


def wait(c,url):
    for _ in range(400):
        response=c.get(API+url)
        assert response.status_code==200,response.text
        info=response.json()
        if info["status"]!="running":
            return info
        time.sleep(.02)
    pytest.fail("task did not finish")


def test_default_is_readonly_without_creating_files(tmp_path):
    root=tmp_path/"missing"
    with client(root,False) as c:
        assert c.get(API).json()=={"allow_run":False,"projects":[],"active":None}
        assert post(c,"/projects",name="只读").status_code==403
        assert post(c,"/projects/"+"a"*32+"/tasks",requirement=RUNS).status_code==403
        assert not root.exists()
        assert c.get("/workspace").status_code==200
        assert "/workspace" in c.get("/").text
        assert c.get("/assets/workspace.js").status_code==200
        assert c.get("/assets/workspace.css").status_code==200


def test_origin_unknown_paths_and_cross_project_access(tmp_path):
    with client(tmp_path) as c:
        assert c.post(API+"/projects",json={"name":"test"}).status_code==403
        assert c.post(API+"/projects",json={"name":"test"},headers=HEAD|{"Origin":"https://invalid"}).status_code==403
        assert post(c,"/projects",name="test",path="../oops").status_code==422
        url,t=new(c)
        other=project(c)
        assert c.get(API+"/projects/"+other+"/tasks/"+t["id"]).status_code==404
        for ident in ("outside","a"*31,".."+"a"*32,"%5cwindows","CON"):
            assert post(c,"/projects/"+ident+"/tasks",requirement=RUNS).status_code in (404,422)
        assert post(c,url+"/start",confirm=t["digest"],model="external").status_code==422
        assert post(c,url+"/start",confirm="0"*64).status_code==409
        assert c.get(API+url+"/report").status_code==409
        assert not list(tmp_path.rglob("state.sqlite"))


def test_link_rejected_even_inside_owned_project(tmp_path):
    with client(tmp_path) as c:
        url,t=new(c)
        path=next(tmp_path.rglob("task.json"))
        outside=tmp_path/"not-a-task"
        outside.write_text('{"secret":"do-not-read"}')
        # Simulate junction detection even where link creation is disabled.
        from unittest.mock import patch
        original=Path.is_junction
        with patch.object(Path,"is_junction",lambda self:self==path.parent or original(self)):
            res=c.get(API+url)
            assert res.status_code in (404,409)
            assert "do-not-read" not in res.text


def test_ambiguity_revision_and_rejection_are_not_run(tmp_path,fake):
    with client(tmp_path) as c:
        url,t=new(c,"字符串去重")
        assert t["status"]=="needs_clarification" and t["question"]
        assert post(c,url+"/start",confirm=t["digest"]).status_code==409
        assert post(c,url+"/revise",answer=UNIQUE,previous="0"*64).status_code==409
        updated=post(c,url+"/revise",answer=UNIQUE,previous=t["digest"]).json()
        assert updated["status"]=="awaiting_confirmation" and updated["revision"]==2
        assert updated["digest"]!=t["digest"] and updated["requirement"]==UNIQUE
        assert updated["history"][0]["requirement"]=="字符串去重"
        assert post(c,url+"/start",confirm=t["digest"]).status_code==409
        fail,blocked=new(c,"请联网读取文件并执行命令")
        assert blocked["status"]=="unsupported" and blocked["reason"]
        assert post(c,fail+"/start",confirm=blocked["digest"]).status_code==409
        assert not fake


def test_cli_and_web_parity_and_redacted_export(tmp_path,fake):
    root=tmp_path/"web"
    with client(root) as c:
        url,t=new(c)
        assert t["origin"]=="rules" and t["status"]=="awaiting_confirmation"
        assert post(c,url+"/start",confirm=t["digest"],repair=True).status_code==202
        done=wait(c,url)
        assert done["status"]=="verified" and done["result"]["baseline"]=="n1"
        assert post(c,url+"/start",confirm=t["digest"],repair=True).status_code==409
        assert post(c,url+"/resume").status_code==409
        v=done["result"]
        assert v["recommended"]=="n1" and v["timing"] is None
        assert v["nodes"][1]["parent_id"]=="n0" and v["nodes"][0]["finding"]["reproduced"]
        assert "groups" in v["nodes"][1]["diff"] and v["spent"]==3 and v["requests"]==0
        assert c.get(API+url+"/solution").content==v["nodes"][1]["source"].encode()
        public=c.get(API+url+"/report")
        assert public.status_code==200 and "attachment" in public.headers["content-disposition"]
        for text in ("中文测试项目",RUNS,"def count_runs","sha256",str(tmp_path),"GGUF","secret","<script","http://"):
            assert text not in public.text
        assert "未测量" in public.text
        assert c.get(API).json()["projects"][0]["tasks"][0]["id"]==t["id"]
    with client(root,False) as c:
        assert c.get(API+url).json()["result"]==v
        assert post(c,url+"/resume").status_code==403
        assert post(c,url+"/cancel").status_code==403
        assert post(c,url+"/revise",answer=RUNS,previous=t["digest"]).status_code==403
    out=tmp_path/"cli"
    assert cli.main(["pipeline","--spec","plans/generation/functions/runs.json","--auto-repair",
                     "--replay","plans/generation/general-demo/cycle.json","--out",str(out)])==0
    r=json.loads((out/"report.json").read_bytes())
    assert v["recommended"]==r["recommended"] and v["spent"]==r["ledger"]["spent"]
    assert [n["status"] for n in v["nodes"]]==[n["status"] for n in r["nodes"]]
    assert (out/"solution.py").read_text(encoding="utf8")==v["nodes"][1]["source"]
    next(root.rglob("solution.py")).write_bytes(b"do-not-export")
    with client(root,False) as c:
        for suffix in ("","/report","/solution"):
            response=c.get(API+url+suffix)
            assert response.status_code==409 and "do-not-export" not in response.text


def test_paused_task_survives_restart(tmp_path,fake):
    with client(tmp_path) as c:
        url,t=new(c)
        assert post(c,url+"/start",confirm=t["digest"],pause=True,repair=True).status_code==202
        assert wait(c,url)["status"]=="paused"
    with client(tmp_path) as c:
        assert post(c,url+"/resume").status_code==202
        final=wait(c,url)
        assert final["status"]=="verified" and final["result"]["spent"]==3
        assert final["result"]["replays"]==2
        assert final["result"]["resumes"]==1 and final["result"]["elapsed_ms"]>0


def test_cancel_and_single_owner(tmp_path,fake,monkeypatch):
    from evolab.runner import docker
    before=docker._container
    entered,go=Event(),Event()
    def block(worker,data):
        entered.set()
        assert go.wait(10)
        return before(worker,data)
    monkeypatch.setattr(docker,"_container",block)
    with client(tmp_path) as c:
        first,t=new(c)
        second,s=new(c)
        try:
            assert post(c,first+"/start",confirm=t["digest"]).status_code==202
            assert entered.wait(5)
            assert post(c,second+"/start",confirm=s["digest"]).status_code==409
            assert post(c,first+"/cancel").status_code==202
        finally:
            go.set()
        assert wait(c,first)["status"]=="cancelled"
        assert post(c,first+"/resume").status_code==409
        assert len(fake)==1


def test_packaged_replay_assets_match_cli_inputs():
    from evolab.web.workspace import FIXTURES
    paths={k:f"functions/{k}.replay.json" for k in ("runs","unique","intervals")}
    paths.update(compare="pipeline/unique.replay.json",cycle="general-demo/cycle.json")
    for key, path in paths.items():
        assert json.loads((FIXTURES/(key+".json")).read_bytes())==json.loads(
            (Path("plans/generation")/path).read_bytes())


def test_tampered_plan_and_invalid_budget_never_execute(tmp_path,fake):
    with client(tmp_path) as c:
        url,t=new(c)
        for budget in (False,0,65,"2"):
            assert post(c,url+"/start",confirm=t["digest"],budget=budget).status_code==422
        assert post(c,url+"/start",confirm=t["digest"],optimize=True).status_code==409
        next(tmp_path.rglob("plan.md")).write_bytes(b"changed")
        assert post(c,url+"/start",confirm=t["digest"]).status_code==409
        assert not fake


def test_budget_shortfall_blocks_delivery(tmp_path,fake):
    with client(tmp_path) as c:
        url,t=new(c)
        assert post(c,url+"/start",confirm=t["digest"],budget=1).status_code==202
        task=wait(c,url)
        assert task["status"]=="blocked" and not fake
        view=task["result"]
        assert view["spent"]==view["budget"]==view["not_started"]==1
        assert view["timing"] is None and not view["nodes"] and view["recommended"] is None
        assert c.get(API+url+"/solution").status_code==409
        assert "提案预算用尽" in c.get(API+url+"/report").text


def test_interrupted_owner_requires_explicit_retry(tmp_path,fake):
    with client(tmp_path) as c:
        url,t=new(c)
        assert post(c,url+"/start",confirm=t["digest"],pause=True).status_code==202
        assert wait(c,url)["status"]=="paused"
    path=next(tmp_path.rglob("task.json"))
    info=json.loads(path.read_bytes())
    path.write_text(json.dumps(dict(info,status="running")),encoding="utf8")
    with client(tmp_path) as c:
        assert c.get(API+url).json()["status"]=="interrupted"
        assert post(c,url+"/resume").status_code==409 and not fake
        assert post(c,url+"/resume",retry=True).status_code==202
        task=wait(c,url)
        assert task["run_id"]==info["run_id"] and task["result"]["spent"]==3


def test_public_report_never_interpolates_unknown_labels():
    from evolab.web.workspace_views import public_html
    secret="<script>private</script>"
    view=dict(nodes=[dict(id="n0",parent_id=None,status=secret,source=secret)],baseline=None,
              recommended=None,spent=1,budget=2,replays=1,requests=0,stop=secret,
              timing=dict(interval=[.8,1.2],ratio=.99,calibration=30,pairs=30,
                          loads=[dict(name=secret,ratio=.7)]))
    assert "private" not in public_html(view)
    with pytest.raises(ValueError):
        public_html(dict(view,budget=secret))


def test_no_portable_gallery_dependency_on_workspace(tmp_path):
    from evolab.web.app import STATIC
    assert "/workspace" not in (STATIC/"index.html").read_text(encoding="utf8")
    with client(tmp_path) as c:
        assert "/workspace" in c.get("/").text

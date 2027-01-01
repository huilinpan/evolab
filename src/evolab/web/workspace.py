"""Offline workspace. CLI and Web run the same pipeline, provider and SQLite journal."""
import argparse
from contextlib import closing, contextmanager
import hashlib
from pathlib import Path
import sqlite3
from threading import Event
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from evolab.agent.pipeline_journal import Journal
from evolab.generation import pipeline, pipeline_archive
from evolab.web.workspace_store import Workspace, revision, save, checked
from evolab.web.workspace_views import result, public_html

FIXTURES = Path(__file__).parent/"fixtures"
PROJECT = "/projects/{project}"
TASK = PROJECT+"/tasks/{key}"


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("*", check_fields=False)
    @classmethod
    def valid(cls, value):
        if isinstance(value,str) and (not value.strip() or not value.isprintable()):
            raise ValueError("expected single line text")
        return value.strip() if isinstance(value,str) else value


class Project(Body):
    name: str = Field(min_length=1,max_length=64)


class Requirement(Body):
    requirement: str = Field(min_length=1,max_length=1024)


class Revision(Body):
    previous: str = Field(pattern=r"^[a-f0-9]{64}$")
    answer: str = Field(min_length=1,max_length=1024)


class Launch(Body):
    confirm: str = Field(pattern=r"^[a-f0-9]{64}$")
    repair: bool = True
    optimize: bool = False
    pause: bool = False
    budget: int = Field(default=16,ge=1,le=64)


class Resume(Body):
    retry: bool = False


def require(ok, detail="任务状态或确认摘要已变化，请重新核对"):
    if not ok:
        raise HTTPException(409,detail)


def command(path, task, body):
    parser = argparse.ArgumentParser()
    pipeline.configure(parser.add_subparsers())
    if isinstance(body,Launch):
        require(task["status"]=="awaiting_confirmation" and body.confirm==task["digest"])
        kind = task["kind"]
        args = ["--out",str(path/"run"),"--from-plan",str(path/"plan"),"--confirm",body.confirm,
                "--budget",str(body.budget),"--review"]
        if body.repair:
            args.append("--auto-repair")
        if body.optimize:
            require(kind=="unique" and body.repair,"本地比较回放仅适用于开启修复的去重任务")
            kind = "compare"
            args.extend(["--samples","2","--search","1","--optimize"])
        elif kind=="runs" and body.repair:
            kind = "cycle"
        args.extend(["--replay",str(FIXTURES/(kind+".json"))])
        if body.pause:
            args.extend(["--pause-after","1"])
    else:
        require(task["status"] in ("paused","interrupted","timeout"))
        require(task["status"]=="paused" or body.retry,"中断后需明确同意重试")
        args = ["--resume",str(path/"run")]
        if body.retry:
            args.append("--retry")
    return parser.parse_args(["pipeline",*args])


def work(service, path, task, args):
    folder = path/"run"
    state = dict(status="interrupted")
    def opened(db):
        with service.lock:
            require(db.config["provider"]["origin"]=="replay" and
                    db.config["approved"]["plan_sha256"]==task["digest"] and
                    task.get("run_id",db.run_id)==db.run_id)
            task["run_id"] = db.run_id
            save(path/"task.json",task)
            if service.cancel.is_set():
                db.cancel()
    try:
        pipeline.execute(args,on_open=opened)
        with closing(Journal(folder)) as db:
            if db.state=="complete":
                token = hashlib.sha256((folder/"index.json").read_bytes()).hexdigest()
                report = pipeline_archive.verify(folder,token)
                state = dict(status=report["status"],index_sha256=token)
            elif db.state=="cancelled":
                state = dict(status="cancelled")
            elif db.events()[-1]["kind"]=="pause":
                state = dict(status="paused")
            elif db.events()[-1]["kind"]=="timeout":
                state = dict(status="timeout")
    except Exception:
        # No host paths or exception text in API responses. Keep the durable prefix for retry.
        if not (folder/"state.sqlite").is_file():
            state = dict(status="failed")
    finally:
        with service.lock:
            try:
                if service.cancel.is_set() and state["status"] in ("paused","interrupted","timeout"):
                    with closing(Journal(folder)) as db:
                        db.cancel()
                        if db.state=="cancelled":
                            state = dict(status="cancelled")
                save(path/"task.json",dict(task,**state))
            finally:
                service.active = None


def mount(app, service, static):
    store = Workspace(service)
    api = APIRouter(prefix="/api/workspace")

    @contextmanager
    def access(*, write=False):
        if write and not service.enabled:
            raise HTTPException(403,"只读模式，未启用本机执行")
        try:
            with service.lock:
                yield
        except (OSError,ValueError,KeyError,TypeError,IndexError,sqlite3.Error,RecursionError,AttributeError) as exc:
            raise HTTPException(409,"项目记录或验证证据不完整，已停止操作") from exc

    @app.get("/workspace")
    def workspace():
        return FileResponse(static/"workspace.html")

    @api.get("")
    def listing():
        with access():
            return store.listing()

    @api.post("/projects",status_code=201)
    def create_project(body: Project):
        with access(write=True):
            info = dict(id=uuid4().hex,name=body.name)
            path = store.root/info["id"]
            path.mkdir(parents=True)
            save(path/"project.json",info)
            return info

    @api.post(PROJECT+"/tasks",status_code=201)
    def create_task(project: str, body: Requirement):
        with access(write=True):
            path = store.project(project)[0]/uuid4().hex
            path.mkdir()
            return revision(path, project, body.requirement)

    @api.post(TASK+"/revise")
    def revise(project: str, key: str, body: Revision):
        with access(write=True):
            path, task = store.task(project,key)
            require(body.previous==task["digest"])
            return revision(path,project,body.answer,task)

    def launch(project, key, body):
        with access(write=True):
            require(service.active is None,"本机已有运行，请等待结束")
            path, task = store.task(project,key)
            args = command(path,task,body)
            if args.resume:
                with closing(Journal(args.resume)) as db:
                    require(db.state!="cancelled" and db.config["provider"]["origin"]=="replay"
                            and task.get("run_id")==db.run_id)
            else:
                require(not args.out.exists())
                task["options"] = body.model_dump(exclude={"confirm"})
            task["status"] = "running"
            save(path/"task.json",task)
            service.cancel = Event()
            service.active = key
            service.pool.submit(work,service,path,task,args)
            return dict(id=key)

    @api.post(TASK+"/start",status_code=202)
    def start(project: str, key: str, body: Launch):
        return launch(project,key,body)

    @api.post(TASK+"/resume",status_code=202)
    def resume(project: str, key: str, body: Resume):
        return launch(project,key,body)

    @api.post(TASK+"/cancel",status_code=202)
    def cancel(project: str, key: str, body: Body):
        with access(write=True):
            path, task = store.task(project,key)
            require(task["status"]=="running" and service.active==key)
            if task.get("run_id"):
                for name in ("state.sqlite","run.json","state.sqlite-journal","state.sqlite-wal","state.sqlite-shm"):
                    checked(path/"run"/name)
                with closing(Journal(path/"run")) as db:
                    require(db.run_id==task["run_id"] and db.state=="active")
                    db.cancel()
            service.cancel.set()
            return dict(id=key)

    @api.get(TASK)
    def detail(project: str,key: str):
        with access():
            path, task = store.task(project,key)
            if task["status"] in ("verified","blocked"):
                task["result"] = result(path/"run",task)
            return task

    @api.get(TASK+"/report")
    def report(project: str,key: str):
        with access():
            path, task = store.task(project,key)
            require(task["status"] in ("verified","blocked"))
            data = public_html(result(path/"run",task))
            return Response(data,media_type="text/html",
                            headers={"Content-Disposition":'attachment; filename="evolab-report.html"'})

    @api.get(TASK+"/solution")
    def solution(project: str,key: str):
        with access():
            path, task = store.task(project,key)
            require(task["status"]=="verified")
            view = result(path/"run",task)
            source = next(n["source"] for n in view["nodes"] if n["id"]==view["recommended"])
            return Response(source,media_type="text/plain",
                            headers={"Content-Disposition":'attachment; filename="solution.py"'})

    app.include_router(api)

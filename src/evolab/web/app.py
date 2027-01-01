"""Local FastAPI interface. Archive identifiers never become client-selected paths."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from evolab.agent.archive import render
from evolab.agent.history import events
from evolab.agent.search import Budget
from evolab.agent.storage import database, recover
from evolab.web.service import Service
from evolab.web.workspace import mount
from evolab.web.tree import inspect_node
from evolab.benchmarks.tasks import TASKS
from evolab.web.views import detail, event_line, snapshot, EVIDENCE_ERRORS

STATIC = Path(__file__).parent / "static"


class Launch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task: Literal["D01","D02","D03"]
    strategy: Literal["A","B","C","AB","BC","ABC"]
    budget: Budget = Field(default_factory=Budget)


class Restart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


def frame(name, body, seq=None):
    prefix = f"id: {seq}\n" if seq is not None else ""
    return prefix + f"event: {name}\ndata: {json.dumps(body, ensure_ascii=False, allow_nan=False)}\n\n"


def delta(path, key, after):
    with database(path, readonly=True) as db:
        return [event_line(e) for e in events(db,key,after)]


def create_app(root, archives=(), *, allow_run=False, patch_review=None):
    service = Service(root, archives, allow_run)

    @asynccontextmanager
    async def lifespan(app):
        yield
        await run_in_threadpool(service.close)

    app = FastAPI(title="EvoLab", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost","127.0.0.1"])
    app.state.service = service
    mount(app, service, STATIC)
    if patch_review is not None:
        from evolab.web.patch_review import mount as mount_review
        mount_review(app,*patch_review)

    @app.middleware("http")
    async def local(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            return PlainTextResponse("local access only", 403)
        if request.method == "POST" and request.headers.get("x-evolab") != "offline":
            return PlainTextResponse("offline confirmation required", 403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/")
    def index():
        # Keep the portable gallery byte-compatible and free of live-service links.
        page = (STATIC/"index.html").read_text("utf8")
        link = '<a class="nav" style="display:inline-flex;align-items:center;text-decoration:none;white-space:nowrap" href="/workspace">代码工作台</a>'
        narrow = '<style>@media(max-width:550px){header .top{gap:8px;flex-wrap:wrap;height:auto;padding:10px 0}header nav{order:5;width:100%;height:32px;justify-content:space-between}}</style>'
        if patch_review is not None:
            link += '<a href="/patch-review" class="nav" style="display:inline-flex;align-items:center;white-space:nowrap">补丁评审</a>'
        return HTMLResponse(page.replace("</nav>",link+"</nav>").replace("</head>",narrow+"</head>"))

    @app.get("/assets/{name}")
    def asset(name: Literal["style.css","app.js","tree.js","tree.css","workspace.css","workspace.js"]):
        return FileResponse(STATIC/name, media_type="text/javascript" if name.endswith(".js") else "text/css")

    @app.get("/runs")
    def listing():
        return dict(allow_run=allow_run, active=service.active,
                    runs=[dict(info,archive=path!=service.db) for path,info in service.list_runs().values()])

    @app.get("/runs/{key}")
    def read(key: str):
        path = service.locate(key)
        following = service.active == key
        with snapshot(path) as db:
            view = detail(db,key)
        return dict(view, active=following or service.active==key, failed=key in service.failed,
                    can_resume=allow_run and path==service.db and not service.active and not view["sealed"])

    @app.get("/runs/{key}/tree/{strategy}/{node}")
    def comparison(key: str, strategy: str, node: str, base: Literal["parent", "baseline"] = "parent"):
        with snapshot(service.locate(key)) as db:
            try:
                record = recover(db, key)
                entry = TASKS[record["config"].get("task", "D01")].entry
                result = inspect_node(record, strategy, node, base, entry)
            except EVIDENCE_ERRORS as exc:
                raise HTTPException(409, "记录尚未封存或复算未通过") from exc
        if result is None:
            raise HTTPException(404, "找不到该路线或节点")
        return result

    @app.get("/runs/{key}/report")
    def report(key: str):
        with snapshot(service.locate(key)) as db:
            try:
                body = render(recover(db,key))
            except EVIDENCE_ERRORS as exc:
                raise HTTPException(409, "记录尚未封存或复算未通过") from exc
        return PlainTextResponse(body, media_type="text/markdown",
                                 headers={"Content-Disposition":f'attachment; filename="{key}.md"'})

    @app.get("/runs/{key}/events")
    async def stream(key: str, after: int = Query(-1, ge=-1, le=2147483647),
                     last_event_id: int | None = Header(None, ge=0, le=2147483647)):
        path = await run_in_threadpool(service.locate,key)
        cursor = max(after, -1 if last_event_id is None else last_event_id)

        async def generate():
            seq = cursor
            idle = 0
            while True:
                following = service.active == key
                try:
                    rows = await run_in_threadpool(delta,path,key,seq)
                except EVIDENCE_ERRORS:
                    yield frame("invalid", {"message":"事件校验失败"})
                    return
                for row in rows:
                    seq = row["seq"]
                    yield frame("observation",row,seq)
                if not following:
                    yield frame("end",dict(after=seq, failed=key in service.failed))
                    return
                idle = 0 if rows else idle+1
                if idle >= 15:
                    yield ": heartbeat\n\n"
                    idle = 0
                await asyncio.sleep(.5)

        return StreamingResponse(generate(),media_type="text/event-stream",
                                 headers={"X-Accel-Buffering":"no"})

    @app.post("/runs", status_code=202)
    def create(spec: Launch, idempotency_key: str = Header(pattern=r"^[a-zA-Z0-9_-]{1,100}$")):
        return {"id":service.submit(token=idempotency_key,spec=spec)}

    @app.post("/runs/{key}/cancel", status_code=202)
    def cancel(key: str):
        service.stop(key)
        return {"id":key}

    @app.post("/runs/{key}/resume", status_code=202)
    def restart(key: str, spec: Restart):
        return {"id":service.submit(key=key,review=spec.review)}

    return app

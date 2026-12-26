"""One local execution owner. Only the worker thread writes the search database."""
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event, Lock

from fastapi import HTTPException

from evolab import benchmark
from evolab.agent.archive import save
from evolab.agent.evaluation import Journal
from evolab.agent.recovery import resume
from evolab.agent.search import run
from evolab.agent.storage import Recorder, database, transaction
from evolab.runner.docker import Unavailable
from evolab.web.views import catalog


class Service:
    def __init__(self, root, archives, enabled):
        self.root = root.resolve()
        self.db = self.root / "history.sqlite3"
        self.enabled = enabled
        self.sources = [p.resolve() for p in archives]
        if self.db in self.sources or any(not p.is_file() for p in self.sources):
            raise ValueError("supply distinct existing archives outside the execution directory")
        self.lock = Lock()
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="evolab")
        self.active = None
        self.cancel = Event()
        self.failed = set()
        self.list_runs()

    def list_runs(self):
        runs = {}
        for path in self.sources + ([self.db] if self.db.is_file() else []):
            for info in catalog(path):
                key = info["id"]
                if key in runs:
                    raise ValueError("ambiguous archive run id")
                runs[key] = (path, info)
        return runs

    def locate(self, key):
        item = self.list_runs().get(key)
        if item is None:
            raise HTTPException(404, "运行不存在")
        return item[0]

    def _lookup(self, token, payload):
        if not self.db.exists():
            return None
        with database(self.db, readonly=True) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='web_requests'").fetchone():
                return None
            row = db.execute("SELECT payload,run_id FROM web_requests WHERE token=?", (token,)).fetchone()
            if row and row[0] != payload:
                raise HTTPException(409, "同一幂等键对应了不同参数")
            return row[1] if row else None

    def submit(self, *, key=None, review=None, token=None, spec=None):
        with self.lock:
            if not self.enabled:
                raise HTTPException(403, "只读模式，未启用本机执行")
            if key is not None:
                if self.locate(key) != self.db:
                    raise HTTPException(403, "历史来源只允许回放")
            else:
                payload = spec.model_dump_json()
                existing = self._lookup(token, payload)
                if existing:
                    return existing
            if self.active is not None:
                raise HTTPException(409, "本机已有运行，请等待结束")
            self.cancel = Event()
            ready = Future()
            self.active = key or "starting"
            self.pool.submit(self._work, ready, key, review, token, spec)
            try:
                return ready.result()
            except (ValueError, Unavailable) as exc:
                raise HTTPException(409, str(exc)) from exc
            except Exception as exc:
                raise HTTPException(503, "本机执行启动失败") from exc

    def _work(self, ready, key, review, token, spec):
        service = self

        class Live(Recorder):
            def start(self, config, manifest, seed):
                with transaction(self.db):
                    super().start(config, manifest, seed)
                    self.db.execute("""CREATE TABLE IF NOT EXISTS web_requests(
                        token TEXT PRIMARY KEY, payload TEXT, run_id TEXT UNIQUE REFERENCES runs)""")
                    self.db.execute("INSERT INTO web_requests VALUES(?,?,?)",
                                    (token,spec.model_dump_json(),self.run_id))
                service.active = self.run_id
                ready.set_result(self.run_id)

        try:
            with benchmark.exclusive(reclaim=key is not None), database(self.db) as db:
                if key is None:
                    record = run(task=spec.task, strategy=spec.strategy, budget=spec.budget,
                                 journal=Journal(recorder=Live(db), cancelled=self.cancel.is_set))
                else:
                    # Acknowledge queueing only. resume rechecks the prefix, time
                    # and environment before a recovery generation can commit.
                    from evolab.agent.recovery import inspect
                    plan = inspect(db, key)
                    if plan["sealed"] or plan["status"] not in ("ready","review_gate","review_probe","review_timing"):
                        raise ValueError("当前状态禁止继续执行")
                    if plan.get("review") != review:
                        raise ValueError("请重新核对中断记录")
                    ready.set_result(key)
                    record = resume(db,key,review=review,cancelled=self.cancel.is_set)
                save(record, self.root)
                self.failed.discard(self.active)
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                self.failed.add(self.active)
        finally:
            with self.lock:
                self.active = None

    def stop(self, key):
        with self.lock:
            if self.active != key or key == "starting":
                raise HTTPException(409, "仅能取消本服务正在执行的运行")
            self.cancel.set()

    def close(self):
        self.cancel.set()
        self.pool.shutdown(wait=True)

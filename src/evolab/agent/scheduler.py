"""Offline searches share a single SQLite owner. Only gate jobs can overlap."""
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from queue import Queue
from threading import Event, get_ident
from time import monotonic_ns, perf_counter_ns
from typing import Callable
from uuid import uuid4

from evolab.agent.evaluation import Journal
from evolab.agent.search import run
from evolab.agent.storage import Recorder
from evolab.benchmarks.tasks import TASKS
from evolab.runner.docker import DockerRunner


@dataclass(frozen=True)
class Ticket:
    task: str
    version: str
    run_id: str
    strategy: str
    subject: str | None
    observation: int
    kind: str
    key: str
    generation: str = field(default_factory=lambda: uuid4().hex)


@dataclass
class Call:
    slot: str
    kind: str
    operation: Callable | None
    ticket: Ticket | None = None
    reply: Future = field(default_factory=Future)

    def accept(self, ticket, value):
        if self.reply.done() or ticket != self.ticket:
            raise ValueError("stale or misrouted scheduler result")
        self.reply.set_result(value)


class _Channel:
    """A controller has at most one outstanding call and never holds a connection."""

    def __init__(self, slot, inbox, retry):
        self.slot, self.inbox = slot, inbox
        # Only _measure invokes this callback, on the owner's thread between attempts.
        self.retry = retry
        self.strategy = "shared"

    def ask(self, kind, operation, ticket=None):
        call = Call(self.slot, kind, operation, ticket)
        self.inbox.put(call)
        return call.reply.result()

    def start(self, config, manifest, seed):
        self.run_id, self.version = config["id"], manifest["version"]
        self.ask("write", lambda writer: writer.start(config, manifest, seed))

    def route(self, strategy, *args):
        self.strategy = strategy
        self.ask("write", lambda writer: writer.route(strategy, *args))

    def __getattr__(self, name):
        if name not in ("dispatch", "observe", "reserve", "settle", "propose", "step",
                        "lock_route", "finish"):
            raise AttributeError(name)
        return lambda *args: self.ask("write", lambda writer: getattr(writer, name)(*args))


class _Journal(Journal):
    def take(self, kind, key, produce, *, subject=None):
        channel = self.recorder
        ticket = Ticket(channel.slot, channel.version, channel.run_id, channel.strategy,
                        subject, len(self.events), kind, key)
        # The original journal still commits the intent before handing off the work.
        return super().take(kind, key, lambda: channel.ask(kind, produce, ticket), subject=subject)


def _execute(call):
    start = perf_counter_ns()
    try:
        value = call.operation()
        return call.ticket, value, start, perf_counter_ns(), get_ident(), None
    except BaseException as exc:
        return call.ticket, None, start, perf_counter_ns(), get_ident(), exc


def _unclean(kind, value):
    if kind == "probe":
        return value.get("probe_cleanup_verified") is False
    if kind == "gate":
        return not value["cleanup_verified"]
    if kind == "timing":
        return any(not all(trial["cleanup_verified"]) for trial in value)
    return False


def _serve(jobs, gates, trace, halt):
    # submit() can enqueue a callable before Thread.start raises. No gate may
    # cross this barrier until every submission in the wave has succeeded.
    ready = Event()
    futures = []
    if jobs[0].kind == "gate":
        def guarded(job):
            ready.wait()
            return None if halt.is_set() else _execute(job)

        try:
            for job in jobs:
                futures.append(gates.submit(guarded, job))
        except (RuntimeError, OSError):
            halt.set()
        finally:
            ready.set()
        results = [future.result() for future in futures]
        results.extend([None] * (len(jobs) - len(results)))

    for index, job in enumerate(jobs):
        if job.kind == "gate":
            result = results[index]
        elif job.kind == "probe" and halt.is_set():
            result = None
        else:
            result = _execute(job)
        if result is None:
            trace.append(dict(**asdict(job.ticket), accepted=False, not_started=True,
                              reason="gate_pool_unavailable" if job.kind == "gate" else "peer_stopped"))
            job.accept(job.ticket, {"status": "not_started"})
            continue
        ticket, value, start, end, worker, error = result
        row = dict(**asdict(job.ticket), start_ns=start, end_ns=end, worker=worker)
        try:
            if error is not None:
                raise error
            if _unclean(job.kind, value):
                halt.set()
                row["cleanup_unverified"] = True
            job.accept(ticket, value)
            row["accepted"] = True
        except BaseException as exc:
            halt.set()
            row.update(accepted=False, error=type(exc).__name__)
            if not job.reply.done():
                job.reply.set_exception(exc)
        if job.kind != "clock":
            trace.append(row)


def schedule(db, tasks, strategy, budget, trace, *, cancelled=lambda: False,
             runner_factory=DockerRunner, clock=monotonic_ns):
    """Caller owns the workspace lock. One bounded controller per distinct task."""
    if not 2 <= len(tasks) <= len(TASKS) or len(set(tasks)) != len(tasks) or not set(tasks) <= TASKS.keys():
        raise ValueError("schedule requires two or three distinct tasks")
    inbox, halt, ready = Queue(), Event(), Event()
    writers = {task: Recorder(db) for task in tasks}

    def controller(task):
        # No caller can block on the owner until every thread has started.
        ready.wait()
        if startup_failed:
            return
        try:
            io = _Journal(recorder=_Channel(task, inbox, writers[task].retry), clock=clock,
                          cancelled=lambda: halt.is_set() or cancelled())
            return run(task=task, strategy=strategy, budget=budget, journal=io, runner=runner_factory())
        except BaseException:
            halt.set()
            raise
        finally:
            inbox.put(Call(task, "done", None))

    with (ThreadPoolExecutor(len(tasks), thread_name_prefix="search") as controllers,
          ThreadPoolExecutor(len(tasks), thread_name_prefix="gate") as gates):
        startup_failed = True
        try:
            runs = [controllers.submit(controller, task) for task in tasks]
            startup_failed = False
        except RuntimeError as exc:
            raise OSError("cannot start search controllers") from exc
        finally:
            ready.set()
        waiting = {}
        while writers:
            if len(waiting) < len(writers):
                call = inbox.get()
                if call.kind == "done":
                    del writers[call.slot]
                elif call.kind == "write":
                    try:
                        call.reply.set_result(call.operation(writers[call.slot]))
                    except BaseException as exc:
                        halt.set()
                        call.reply.set_exception(exc)
                else:
                    waiting[call.slot] = call
                continue
            # Finish outstanding dispatches before sampling the next budget clock.
            # Timing is issued one job at a time, including retries and teardown.
            kind = next(k for k in ("model", "probe", "gate", "timing", "clock")
                        if any(c.kind == k for c in waiting.values()))
            jobs = [waiting[t] for t in tasks if t in waiting and waiting[t].kind == kind]
            if kind == "timing":
                jobs = jobs[:1]
            for job in jobs:
                del waiting[job.slot]
            _serve(jobs, gates, trace, halt)
        return [future.result() for future in runs]

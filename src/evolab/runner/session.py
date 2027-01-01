"""One isolated, persistent process per side of a local paired experiment."""
import json
import subprocess
import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from time import monotonic, perf_counter_ns
from uuid import uuid4

from evolab.benchmarks.tasks import inputs, task_of
from evolab.contracts import ExecutionResult
from evolab.evaluator.judge import judge
from evolab.runner.docker import (
    COLLAPSE_WORKER, FUNCTION_WORKER, IMAGE, OPTIONS, OUTPUT_BYTES, PROTOCOL_BYTES, RANKING_WORKER,
    WALL_SECONDS, worker_for, Unavailable, _docker,
)

LOG_DRAIN_SECONDS = 5
MAX_REPLY_DEPTH = 64


class Rejected(Exception):
    """A task failed a functional or resource check."""

    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or code)


class CleanupFailure(Unavailable):
    """No further measurements may start after an unconfirmed cleanup."""


def _validate_reply(reply):
    """Enforce the worker protocol independently of the platform JSON recursion limit."""
    if not isinstance(reply, dict):
        raise Rejected("protocol_error", "invalid protocol frame")
    stack = [iter(reply.values())]
    while stack:
        for item in stack[-1]:
            if isinstance(item, (list, dict)):
                if len(stack) >= MAX_REPLY_DEPTH:
                    raise Rejected("protocol_error", "invalid protocol frame")
                stack.append(iter(item.values() if isinstance(item, dict) else item))
                break
        else:
            stack.pop()


@contextmanager
def _pipe_io(pipe, channel):
    """Closing a Python buffered pipe can race its reader during teardown."""
    try:
        yield
    except ValueError as exc:
        if not getattr(pipe, "closed", False):
            raise
        raise Unavailable(f"{channel} pipe closed: {exc}") from exc


class Session:
    def __init__(self, proc, name, pool):
        self.proc = proc
        self.name = name
        self.pool = pool
        self.log_exceeded = threading.Event()
        self._overflow_at = None
        self.log = pool.submit(self.read_log)

    def read_log(self):
        total = 0
        while True:
            with _pipe_io(self.proc.stderr, "stderr"):
                block = self.proc.stderr.read1(8192)
            if not block:
                return
            total += len(block)
            if total > OUTPUT_BYTES:
                self._overflow_at = monotonic()
                self.log_exceeded.set()
                if self.proc.poll() is None:
                    self.proc.kill()
                break

    def _rpc(self, request):
        start = perf_counter_ns()
        wire = json.dumps(request, separators=(",", ":")).encode() + b"\n"
        with _pipe_io(self.proc.stdin, "stdin"):
            self.proc.stdin.write(wire)
            self.proc.stdin.flush()
        with _pipe_io(self.proc.stdout, "stdout"):
            frame = self.proc.stdout.readline(PROTOCOL_BYTES + 2)
        if len(frame) > PROTOCOL_BYTES + 1:
            raise Rejected("protocol_limit")
        if not frame.endswith(b"\n"):
            raise Unavailable(f"lost response from {self.name}")
        try:
            decoded = json.loads(frame)
        except (ValueError, RecursionError) as exc:
            raise Rejected("protocol_error", "invalid protocol frame") from exc
        elapsed = perf_counter_ns() - start
        _validate_reply(decoded)
        return decoded, elapsed

    def request(self, request):
        if self.log_exceeded.is_set():
            raise Rejected("output_limit")
        deadline = monotonic() + WALL_SECONDS

        def check_limits():
            # Freeze the outcome on the RPC thread. A kill caused by an
            # earlier overflow can itself produce EOF or a broken pipe.
            if self.log_exceeded.is_set():
                observed = self._overflow_at
                if observed is not None and observed <= deadline:
                    raise Rejected("output_limit")
            if monotonic() > deadline:
                raise Rejected("timeout")

        def run(payload):
            try:
                result = self._rpc(payload)
            except (Unavailable, Rejected, OSError):
                check_limits()
                raise
            check_limits()
            return result

        future = self.pool.submit(run, request)
        try:
            done, _ = wait((self.log, future), timeout=max(0, deadline - monotonic()),
                           return_when=FIRST_COMPLETED)
            # A later log limit belongs to shutdown. Always consume an
            # already completed RPC, including a frame still awaiting judge.
            # Only the RPC can establish a disconnect. EOF or an error on
            # stderr cannot grant a retry when stdout is still pending.
            if self.log in done and future not in done:
                if self.log_exceeded.is_set() and not future.done():
                    check_limits()
                wait((future,), timeout=max(0, deadline - monotonic()))
            if not future.done():
                raise Rejected("timeout")
            response, ns = future.result()
            if "source" in request and response == {"status": "ready"}:
                self._check_open()
            return response, ns
        except TimeoutError as exc:
            raise Rejected("timeout") from exc
        except OSError as exc:
            raise Unavailable(f"transport interrupted: {self.name}") from exc

    def _check_open(self):
        """Only a successful reply can be superseded by stderr EOF."""
        if self.log_exceeded.is_set():
            raise Rejected("output_limit")
        if self.log.done():
            raise Unavailable(f"lost response from {self.name}")

    def finish(self):
        # EOF lets the worker flush and Docker forward both streams. A response
        # on stdout alone cannot prove that the final stderr bytes have arrived.
        try:
            self.proc.stdin.close()
            code = self.proc.wait(timeout=WALL_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            if self.log_exceeded.is_set():
                raise Rejected("output_limit") from exc
            raise Unavailable(f"attach did not exit: {self.name}") from exc
        self.log.result(timeout=WALL_SECONDS)
        if self.log_exceeded.is_set():
            raise Rejected("output_limit")
        if code:
            raise Unavailable(f"attach exit {code}: {self.name}")

    def measure(self, cases):
        task = getattr(self, "task", "D01")
        if not isinstance(task, str):
            from evolab.generation.generated_timing import measure
            return measure(self, cases)
        if task in ("rank_customers", "collapse_runs"):
            payload_inputs = [c.inputs.model_dump(mode="json") for c in cases]
        else:
            if task_of(cases) != task:
                raise ValueError("timing task mismatch")
            payload_inputs = inputs(cases)
        response, ns = self.request({"inputs": payload_inputs})
        # Keep the controller's reference comparison outside the timed interval.
        result = ExecutionResult(status="ok", stdout=json.dumps(response))
        verdict = judge(result, cases)
        if verdict.status != "eligible":
            raise Rejected(verdict.status, f"{verdict.status} at {verdict.case_id}: {verdict.detail}")
        self._check_open()
        return ns


@contextmanager
def _observe(faults, stage):
    """Keep local exceptions even if a later finally block raises again."""
    try:
        yield
    except (Unavailable, Rejected, OSError) as exc:
        # A failed Future can raise the same exception from finish and shutdown.
        if not faults or faults[-1][1] is not exc:
            faults.append((stage, exc))
        raise


def _shutdown(proc, client, faults):
    """Record the bounded drain wait even if the reader finishes later."""
    try:
        with _observe(faults, "close"):
            if proc.poll() is None:
                proc.kill()
            proc.wait()
    finally:
        with _observe(faults, "close"):
            client.log.result(timeout=LOG_DRAIN_SECONDS)


def _final_log(client, faults):
    """Run after the pool joins. The drain timeout is not the final observation."""
    try:
        if isinstance(client.log, Future):
            error = client.log.exception()
            if error is not None and not any(exc is error for _, exc in faults):
                with _observe(faults, "close"):
                    raise error
    finally:
        exceeded = getattr(client, "log_exceeded", None)
        if exceeded is not None and exceeded.is_set():
            with _observe(faults, "close"):
                raise Rejected("output_limit")


def _remove(name, created):
    query = ("ps", "-aq", "--filter", f"name=^/{name}$", "--filter", "label=evolab.scope=d01")
    try:
        if created or _docker(*query):
            _docker("rm", "-f", name)
            if _docker(*query):
                raise Unavailable("still present")
    except (Unavailable, OSError) as exc:
        raise CleanupFailure(f"cleanup unverified for {name}: {exc}") from exc


@contextmanager
def _process(name, faults):
    """Preserve attach errors even if a later Docker removal also fails."""
    stage = "load"
    propagated = None
    try:
        with subprocess.Popen(
            ["docker", "start", "-a", "-i", name], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as proc:
            stage = "close"
            try:
                yield proc
            except OSError as exc:
                # The request or shutdown path already owns this exception.
                propagated = exc
                raise
    except OSError as exc:
        if exc is not propagated:
            faults.append((stage, exc))
        raise


@contextmanager
def _attached(source, name, faults, task, *, repository_receipt=None):
    created = False
    client = None
    try:
        with _observe(faults, "load"):
            if repository_receipt is None:
                if not isinstance(task, str):
                    worker = FUNCTION_WORKER
                elif task == "rank_customers":
                    worker = RANKING_WORKER
                elif task == "collapse_runs":
                    worker = COLLAPSE_WORKER
                else:
                    worker = worker_for(task)
            else:
                from pathlib import Path
                from hashlib import sha256
                project_timer = source.get("project",{}).get("schema")=="project-timing-v1"
                script = "multifile_timing.txt" if project_timer else "repo_timing.txt"
                worker = Path(__file__).with_name(script).read_text("utf8")
                if sha256(worker.encode()).hexdigest() != repository_receipt["worker"]:
                    raise Unavailable("repository worker drift")
            cid = _docker("create", "-i", "--name", name, *OPTIONS, IMAGE,
                          "python", "-I", "-S", "-B", "-c", worker, "--stream")
        created = True
        if repository_receipt is not None:
            repository_receipt["instance"] = cid
            if _docker("inspect","--format","{{.Id}} {{.Image}}",name) != cid+" "+repository_receipt["image"]:
                raise Unavailable("repository timing instance mismatch")
        with ThreadPoolExecutor(max_workers=2) as pool, _process(name, faults) as proc:
            client = Session(proc, name, pool)
            client.task = task
            try:
                with _observe(faults, "load"):
                    header = {"source": source}
                    if repository_receipt is None and not isinstance(task, str):
                        header.update(entry=task.entry, args=task.args, limits=task.limits.model_dump())
                    ack, _ = client.request(header)
                    if ack != {"status": "ready"}:
                        raise Rejected("load_failed", "candidate did not load")
                # Exceptions from the caller are already recorded by its side.
                yield client
                with _observe(faults, "close"):
                    client.finish()
                    if repository_receipt is not None:
                        state = json.loads(_docker("inspect","--format","{{json .State}}",cid))
                        if (state["Status"]!="exited" or state["OOMKilled"] or state["ExitCode"]!=0
                                or state["Error"]):
                            raise Unavailable("repository timer exit failure")
                        repository_receipt["clean_exit"] = True
            finally:
                _shutdown(proc, client, faults)
    finally:
        try:
            if client is not None:
                _final_log(client, faults)
        finally:
            _remove(name, created)
            if repository_receipt is not None and created:
                repository_receipt["removed"] = True


@contextmanager
def session(source, *, task="D01"):
    name = "evolab-d01-" + uuid4().hex
    faults = []
    try:
        with _attached(source, name, faults, task) as client:
            yield client
    except (Unavailable, Rejected, OSError) as exc:
        # Also expose identities allocated before __enter__ could return.
        if not hasattr(exc, "container"):
            exc.container = name
        if faults:
            if faults[-1][1] is exc:
                faults.pop()
            exc.prior_faults = faults
        raise

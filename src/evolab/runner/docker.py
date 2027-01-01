"""Local Linux containers only. No host fallback, mounts, or pulls during a run."""
import json
import os
import platform
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from string import Template

from evolab.benchmarks.tasks import PUBLIC, inputs, signature, task_of
from evolab.contracts import Candidate, ExecutionResult, validate_environment

HERE = Path(__file__).parent
IMAGE = (HERE / "image.txt").read_text(encoding="utf-8").strip()
_TEMPLATE = Template((HERE / "worker.txt").read_text(encoding="utf-8"))
_D01 = (HERE / "worker_d01.txt").read_text(encoding="utf-8").rstrip()
_QUERIES = Template((HERE / "worker_queries.txt").read_text(encoding="utf-8").rstrip())
_PUBLIC = Template((HERE / "worker_public.txt").read_text(encoding="utf-8").rstrip())


def worker_for(task):
    # Only the fixed registry supplies template values. Candidate source travels on stdin.
    spec = signature(task)
    template = _PUBLIC if task in PUBLIC else _QUERIES
    body = _D01 if task == "D01" else template.substitute(data=spec.args[0], queries=spec.args[1])
    return _TEMPLATE.substitute(entry=spec.entry, evaluate=body)


WORKER = worker_for("D01")
# Fixed signature outside the benchmark registry. The query worker restores
# each order as a tuple and tracks both lists across all calls in the batch.
RANKING_WORKER = _TEMPLATE.substitute(
    entry="rank_customers", evaluate=_QUERIES.substitute(data="orders", queries="customers"))
COLLAPSE_WORKER = _TEMPLATE.substitute(
    entry="collapse_runs", evaluate=(HERE / "worker_events.txt").read_text(encoding="utf-8"))
PROBE = (HERE / "probe.txt").read_text(encoding="utf-8")
FUNCTION_WORKER = (HERE / "worker_function.txt").read_text(encoding="utf-8")
WALL_SECONDS = 10
OUTPUT_BYTES = 65536
PROTOCOL_BYTES = 4 * 1024 * 1024
OPTIONS = [
    "--pull=never", "--network=none", "--read-only", "--user=65534:65534",
    "--cap-drop=ALL", "--security-opt=no-new-privileges", "--log-driver=none",
    "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m",
    "--cpus=1", "--memory=512m", "--memory-swap=512m", "--pids-limit=32",
    "--label=evolab.scope=d01",
]


class Unavailable(RuntimeError):
    """An environmental failure, never a wrong answer."""


def _docker(*args: str) -> str:
    try:
        result = subprocess.run(["docker", *args], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unavailable(f"docker {args[0]}: {type(exc).__name__}") from exc
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()
        raise Unavailable(f"docker {args[0]}: {message[:300]}")
    return result.stdout.decode().strip()


def payload(candidate: Candidate, cases) -> bytes:
    # Do not serialize full case objects. The expected results never leave the host.
    return json.dumps({
        "source": candidate.source,
        "inputs": inputs(cases),
    }, separators=(",", ":")).encode()


def _exchange(name: str, data: bytes) -> ExecutionResult:
    """Bound protocol stdout and candidate log stderr independently."""
    buffers = [bytearray(), bytearray()]
    proto_overflow = threading.Event()
    log_overflow = threading.Event()
    overflow = threading.Event()

    def read(pipe, buf, limit, flag):
        with pipe:
            while block := pipe.read1(8192):
                room = limit - len(buf)
                buf.extend(block[:room])
                if len(block) > room:
                    flag.set()
                    overflow.set()
                    break

    def send(pipe):
        try:
            with pipe:
                pipe.write(data)
        except OSError:
            pass  # Early exit is handled by the status and response checks below.

    with subprocess.Popen(["docker", "start", "-a", "-i", name],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as proc:
        jobs = [threading.Thread(target=read, args=(proc.stdout, buffers[0], PROTOCOL_BYTES, proto_overflow)),
                threading.Thread(target=read, args=(proc.stderr, buffers[1], OUTPUT_BYTES, log_overflow)),
                threading.Thread(target=send, args=(proc.stdin,))]
        for job in jobs:
            job.start()
        status = "ok"
        deadline = time.monotonic() + WALL_SECONDS
        try:
            while proc.poll() is None:
                if overflow.wait(0.02):
                    break
                if time.monotonic() >= deadline:
                    status = "timeout"
                    break
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for job in jobs:
                job.join()
    if log_overflow.is_set():
        status = "output_limit"
    elif proto_overflow.is_set():
        status = "protocol_error"
    return ExecutionResult(status=status, stdout=buffers[0].decode(errors="replace"),
                           stderr=buffers[1].decode(errors="replace"),
                           returncode=proc.returncode, container=name)


def _inspect_exit(name: str, result: ExecutionResult) -> ExecutionResult:
    raw = _docker("inspect", "--format", "{{json .State}}", name)
    try:
        state = json.loads(raw)
    except ValueError as exc:
        raise Unavailable(f"invalid inspect state: {exc}") from exc
    if not isinstance(state, dict):
        raise Unavailable("inspect state must be an object")
    c_status = state.get("Status")
    oom = state.get("OOMKilled")
    code = state.get("ExitCode")
    err = state.get("Error")
    if (c_status != "exited" or err or type(oom) is not bool
            or type(code) is not int or code == 0):
        detail = str(err or f"unexpected container state: {c_status} (exit={code})")
        raise Unavailable(detail[:240])
    note = result.stderr.strip()
    if oom:
        msg = f"container exceeded 512 MiB memory limit (exit {code})"
        stderr = f"{msg}\n{note}".strip() if note else msg
        return result.model_copy(update={"status": "memory_limit", "returncode": code, "stderr": stderr})
    msg = f"process exited with code {code}"
    stderr = f"{msg}: {note}" if note else msg
    return result.model_copy(update={"status": "runtime_error", "returncode": code, "stderr": stderr})


def _container(script: str, data: bytes) -> ExecutionResult:
    name = "evolab-d01-" + uuid.uuid4().hex
    created = False
    result: ExecutionResult | None = None
    failure: Exception | None = None
    cleanup_ok = False
    try:
        _docker("create", "-i", "--name", name, *OPTIONS, IMAGE,
                "python", "-I", "-S", "-B", "-c", script)
        created = True
        result = _exchange(name, data)
        if result.status == "ok" and result.returncode:
            result = _inspect_exit(name, result)
    except (Unavailable, OSError) as exc:
        failure = exc
    finally:
        # The attach process can time out before the workload exits.
        # Only remove the fresh, uniquely named container allocated above.
        try:
            present = created or bool(_docker("ps", "-aq", "--filter", f"name=^/{name}$",
                                              "--filter", "label=evolab.scope=d01"))
            if present:
                _docker("rm", "-f", name)
                if _docker("ps", "-aq", "--filter", f"name=^/{name}$"):
                    raise Unavailable(f"container still present: {name}")
            cleanup_ok = True
        except (Unavailable, OSError) as exc:
            failure = Unavailable(f"{failure}; cleanup: {exc}") if failure else exc
    if failure is not None or result is None or not cleanup_ok:
        msg = str(failure) if failure is not None else "container cleanup unverified"
        return ExecutionResult(
            status="runner_unavailable",
            stdout=result.stdout if result else "",
            stderr=msg,
            returncode=result.returncode if result else None,
            container=name,
            cleanup_verified=cleanup_ok,
        )
    return result.model_copy(update={"cleanup_verified": True})


def _verify_limits(observed):
    if not isinstance(observed, dict):
        raise Unavailable("invalid probe response")
    required = {"uid": 65534, "root_read_only": True, "interfaces": ["lo"],
                "memory_max": 512 * 1024**2, "pids_max": 32, "tmp_bytes": 16 * 1024**2,
                "caps": 0, "no_new_privileges": 1, "docker_socket": False,
                "python": "3.12.14"}
    mismatched = [key for key, val in required.items()
                  if type(observed.get(key)) is not type(val) or observed[key] != val]
    cpu = observed.get("cpu_max")
    if not isinstance(cpu, list) or len(cpu) != 2:
        raise Unavailable("missing CPU quota")
    quota, period = cpu
    if quota != period or not isinstance(quota, str) or not quota.isdecimal() or int(quota) <= 0:
        mismatched.append("cpu_max")
    if mismatched:
        raise Unavailable("unexpected isolation limits: " + ", ".join(mismatched))


def validate_probe(env):
    """Recheck the pinned profile without connecting to the engine."""
    validate_environment(env, dual=True)
    if (env["wall_seconds"], env["stream_bytes"], env["protocol_bytes"]) != (
            WALL_SECONDS, OUTPUT_BYTES, PROTOCOL_BYTES):
        raise ValueError("unexpected configured limits")
    if env["status"] != "ready":
        if not isinstance(env.get("error"), str) or not env["error"].strip():
            raise ValueError("missing environment failure")
        return
    if (env.get("probe_cleanup_verified") is not True or "error" in env
            or env.get("python") != "3.12.14" or env.get("image") != IMAGE
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", env.get("image_id", ""))
            or not re.fullmatch(r"linux \S+", env.get("server", ""))):
        raise ValueError("invalid successful probe")
    try:
        _verify_limits(env.get("limits"))
    except Unavailable as exc:
        raise ValueError(str(exc)) from exc


class DockerRunner:
    def __init__(self):
        self.ready = False

    def confirm_idle(self):
        endpoint = None if os.getenv("DOCKER_CONTEXT") else os.getenv("DOCKER_HOST")
        if not endpoint:
            endpoint = _docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
        if not endpoint.startswith(("unix://", "npipe://")):
            raise Unavailable("only local Docker endpoints supported")
        if _docker("ps", "-aq", "--filter", "label=evolab.scope=d01"):
            raise Unavailable("unresolved EvoLab containers, verify cleanup before resuming")

    def doctor(self) -> dict:
        self.ready = False
        info = {"python": platform.python_version(), "image": IMAGE,
                "wall_seconds": WALL_SECONDS, "stream_bytes": OUTPUT_BYTES,
                "protocol_bytes": PROTOCOL_BYTES}
        try:
            if info["python"] != "3.12.14":
                raise Unavailable("Python 3.12.14 required")
            if not re.fullmatch(r"python@sha256:[0-9a-f]{64}", IMAGE):
                raise Unavailable("missing pinned image digest")
            endpoint = None if os.getenv("DOCKER_CONTEXT") else os.getenv("DOCKER_HOST")
            if not endpoint:
                endpoint = _docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
            if not endpoint.startswith(("unix://", "npipe://")):
                raise Unavailable("only local Docker endpoints supported")
            info["server"] = _docker("version", "--format", "{{.Server.Os}} {{.Server.Version}}")
            if not info["server"].startswith("linux "):
                raise Unavailable("Linux containers required")
            info["image_id"] = _docker("image", "inspect", IMAGE, "--format", "{{.Id}}")
            probe = _container(PROBE, b"")
            info.update(probe_container=probe.container,
                        probe_cleanup_verified=probe.cleanup_verified)
            if probe.status != "ok":
                raise Unavailable(f"probe {probe.container} {probe.status}: {probe.stderr[:240]}")
            info["limits"] = json.loads(probe.stdout)
            _verify_limits(info["limits"])
        except (Unavailable, ValueError, OSError) as exc:
            return dict(info, status="runner_unavailable", error=str(exc))
        self.ready = True
        return dict(info, status="ready")

    def execute(self, candidate: Candidate, cases) -> ExecutionResult:
        if not self.ready:
            return ExecutionResult(status="runner_unavailable", stderr="doctor required")
        return self._run(worker_for(task_of(cases)), payload(candidate, cases))

    def execute_ranking(self, source: str, inputs) -> ExecutionResult:
        if not self.ready:
            return ExecutionResult(status="runner_unavailable", stderr="doctor required")
        rows = [{"orders": item.orders, "customers": item.customers} for item in inputs]
        data = json.dumps({"source": source, "inputs": rows}, separators=(",", ":")).encode()
        return self._run(RANKING_WORKER, data)

    def execute_events(self, source: str, inputs) -> ExecutionResult:
        if not self.ready:
            return ExecutionResult(status="runner_unavailable", stderr="doctor required")
        rows = [{"events": item.events} for item in inputs]
        data = json.dumps({"source": source, "inputs": rows}, separators=(",", ":")).encode()
        return self._run(COLLAPSE_WORKER, data)

    def execute_function(self, spec, source, inputs) -> ExecutionResult:
        """The script is fixed. Only typed input values travel alongside the candidate."""
        if not self.ready:
            return ExecutionResult(status="runner_unavailable", stderr="doctor required")
        from evolab.generation.function_spec import check_inputs
        if not 1 <= len(inputs) <= 128:
            raise ValueError("invalid batch size")
        for row in inputs:
            check_inputs(spec, row)
        payload = dict(entry=spec.entry, args=spec.args, source=source, inputs=inputs,
                       limits=spec.limits.model_dump())
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if len(data) > PROTOCOL_BYTES:
            raise ValueError("input exceeds protocol limit")
        return self._run(FUNCTION_WORKER, data)

    def _run(self, worker: str, data: bytes) -> ExecutionResult:
        try:
            result = _container(worker, data)
        except (Unavailable, OSError) as exc:
            self.ready = False
            return ExecutionResult(status="runner_unavailable", stderr=str(exc))
        if result.status == "runner_unavailable" or not result.cleanup_verified:
            self.ready = False
        return result

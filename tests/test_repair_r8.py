"""Independent stream and deadline permutations for the paired runner."""
import importlib
import io
import threading
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from evolab import benchmark as bench
from evolab.evaluator.timing import check_trial, retryable

stream = importlib.import_module("evolab.runner.session")


def controlled(log, frame=b""):
    client = object.__new__(stream.Session)
    client.name = "right"
    client.log_exceeded = threading.Event()
    client.proc = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(frame))
    client.log = Future()
    if log == "eof":
        client.log.set_result(None)
    elif log == "error":
        client.log.set_exception(OSError("reader ended"))
    return client


@pytest.mark.parametrize("log", ["open", "eof", "error"])
@pytest.mark.parametrize("stage", ["load", "measure"])
def test_unfinished_rpc_at_deadline(monkeypatch, log, stage):
    client = controlled(log)
    pending = Future()
    client.pool = SimpleNamespace(submit=lambda *_: pending)
    monkeypatch.setattr(stream, "WALL_SECONDS", 0)
    with pytest.raises(stream.Rejected, match="timeout"):
        client.request({"source": ""} if stage == "load" else {"inputs": []})
    assert not pending.done()


@pytest.mark.parametrize("log", ["open", "eof", "error"])
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("frame", [b"", b"?\n", b'{"status":"ready"}\n'])
def test_controller_resumes_after_deadline(monkeypatch, log, late, frame):
    # A delayed waiter must use the RPC's completion time, not its own wake-up.
    client = controlled(log, frame)
    clock = [0]
    monkeypatch.setattr(stream, "monotonic", lambda: clock[0])
    limit = stream.WALL_SECONDS
    task = Future()

    def submit(fn, msg):
        def finish():
            clock[0] = limit + (1 if late else -1)
            try:
                task.set_result(fn(msg))
            except Exception as exc:
                task.set_exception(exc)
            clock[0] = limit + 2
        task.finish = finish
        return task

    wait = stream.wait

    def resume(fs, **kw):
        task.finish()
        return wait(fs, **kw)

    monkeypatch.setattr(stream, "wait", resume)
    client.pool = SimpleNamespace(submit=submit)
    if late or frame == b"?\n":
        with pytest.raises(stream.Rejected) as error:
            client.request({"source": ""})
        assert error.value.code == ("timeout" if late else "protocol_error")
    elif not frame or log != "open":
        with pytest.raises(stream.Unavailable):
            client.request({"source": ""})
    else:
        assert client.request({"source": ""})[0] == {"status": "ready"}


@pytest.mark.parametrize("channel", ["stdin", "stdout", "stderr"])
def test_closed_io_is_a_local_transport_fault(channel):
    client = controlled("open")
    client.proc.stderr = io.BufferedReader(io.BytesIO())
    getattr(client.proc, channel).close()
    with pytest.raises(stream.Unavailable, match=channel):
        if channel == "stderr":
            client.read_log()
        else:
            client._rpc({})


def test_unrelated_value_error_is_not_a_disconnect():
    client = controlled("open")

    def fail(size):
        raise ValueError("unrelated error")

    client.proc.stderr = SimpleNamespace(read1=fail, closed=False)
    with pytest.raises(ValueError, match="unrelated error"):
        client.read_log()


def test_undecodable_nested_frame_is_protocol_rejection():
    client = controlled("open", b"[" * 3000 + b"]" * 3000 + b"\n")
    with pytest.raises(stream.Rejected, match="invalid protocol frame"):
        client._rpc({})


def test_rpc_requires_an_object_and_limits_depth_even_when_json_decodes():
    def reply(depth):
        return b'{"rows":' + b"[" * (depth - 1) + b"]" * (depth - 1) + b"}\n"

    value, _ = controlled("open", reply(stream.MAX_REPLY_DEPTH))._rpc({})
    assert "rows" in value
    for frame in (b"[]\n", reply(stream.MAX_REPLY_DEPTH + 1)):
        with pytest.raises(stream.Rejected, match="invalid protocol frame") as error:
            controlled("open", frame)._rpc({})
        assert error.value.code == "protocol_error"


@pytest.mark.parametrize("where", ["start", "exit"])
def test_process_and_removal_errors_both_survive(monkeypatch, where):
    class Proc:
        def __init__(self, *args, **kwargs):
            if where == "start":
                raise OSError("attach start failed")
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(b'{"status":"ready"}\n')
            self.stderr = self
            self.release = threading.Event()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            raise OSError("attach pipe close failed")

        def read1(self, size):
            assert self.release.wait(3)
            return b""

        def poll(self):
            return 0

        def wait(self):
            self.release.set()
            return 0

    def docker(*args):
        if args[0] == "rm":
            raise OSError("rm failed")
        return ""

    monkeypatch.setattr(stream, "_docker", docker)
    monkeypatch.setattr(stream, "subprocess", MagicMock(Popen=Proc))
    trial = dict(sessions=["left"], cleanup_verified=[True], samples=[], raw={}, warmups={}, binding="")
    with pytest.raises(stream.CleanupFailure):
        with bench._side(trial, "test", "counts"):
            exc = stream.Rejected("timeout")
            bench._failure(trial, exc, "base", "warmup")
            raise exc
    faults = [trial["failure"], *trial.get("secondary", [])]
    expected = [("test", "load", "transport_interrupted")] if where == "start" else [
        ("base", "warmup", "timeout"), ("test", "close", "transport_interrupted")]
    assert [(f["side"], f["stage"], f["code"]) for f in faults] == [
        *expected, ("test", "close", "cleanup_unverified")]
    assert trial["cleanup_verified"] == [True, False] and not retryable(trial)
    assert check_trial("counts", trial, dict.fromkeys(bench.LOADS, 30_000_000), set()) == 0


@pytest.mark.parametrize("side,stage,prefix", [
    ("base", "load", 0), ("test", "load", 0), ("base", "pilot", 0),
    ("base", "warmup", 1), ("test", "warmup", 2),
    ("base", "pair", 5), ("test", "pair", 6),
])
@pytest.mark.parametrize("cause", ["timeout", "disconnect"])
@pytest.mark.parametrize("reader", ["clean", "early_error", "late_closed"])
@pytest.mark.parametrize("rm_failed", [False, True])
def test_failure_matrix(monkeypatch, side, stage, prefix, cause, reader, rm_failed):
    """Exercise real recording, retry, ordered samples and replay validation together."""
    target = 0 if side == "base" else 1
    sessions = []
    calls = []
    removed = []

    class Process:
        def __init__(self, *args, **kwargs):
            self.stderr = io.BufferedReader(io.BytesIO())

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stderr.close()
            if not self.client.log.done():
                try:
                    self.client.read_log()
                except stream.Unavailable as error:
                    self.client.log.set_exception(error)
                else:
                    pytest.fail("read on a closed pipe was silently ignored")

        def poll(self):
            return 0

        def wait(self):
            return 0

    class Client(stream.Session):
        def __init__(self, proc, name, pool):
            self.proc, self.name = proc, name
            proc.client = self
            self.target = len(sessions) == target
            sessions.append(name)
            self.log = Future()
            if self.target and reader == "early_error":
                self.log.set_exception(OSError("reader ended"))
            elif not self.target or reader == "clean":
                self.log.set_result(None)

        def fail(self):
            if cause == "timeout":
                raise stream.Rejected("timeout")
            raise stream.Unavailable(f"lost response from {self.name}")

        def request(self, data):
            if self.target and stage == "load":
                self.fail()
            return {"status": "ready"}, 1

        def measure(self, cases):
            if self.target and len(calls) == prefix:
                self.fail()
            calls.append(self.name)
            return 30_000_000

        def finish(self):
            pass

    def docker(*args):
        if args[0] == "rm":
            removed.append(args[-1])
            if rm_failed and sessions.index(args[-1]) == target:
                raise OSError("rm failed")
        return ""

    monkeypatch.setattr(stream, "Session", Client)
    monkeypatch.setattr(stream, "subprocess", MagicMock(Popen=Process))
    monkeypatch.setattr(stream, "_docker", docker)
    monkeypatch.setattr(stream, "LOG_DRAIN_SECONDS", 0)
    entry = dict(name="identical", gate="eligible", attempts=[])
    pilots = {}
    bench._measure(entry, dict.fromkeys(bench.LOADS, []), pilots)
    attempts = entry["attempts"]
    first = attempts[0]
    assert len(first["samples"]) == prefix
    assert sorted(removed) == sorted(sessions)
    assert first["cleanup_verified"] == [not (rm_failed and i == target)
                                          for i in range(len(first["sessions"]))]
    primary = first["failure"]
    assert (primary["side"], primary["stage"]) == (side, stage)
    assert primary["code"] == ("timeout" if cause == "timeout" else "transport_interrupted")
    secondary = first.get("secondary", [])
    assert all((f["side"], f["stage"]) == (side, "close") for f in secondary)
    if rm_failed:
        assert secondary[-1]["kind"] == "cleanup"
        secondary = secondary[:-1]
    details = [f["detail"] for f in secondary]
    if reader == "late_closed":
        assert len(details) == 2 and details[0] == "TimeoutError"
        assert details[1].startswith("stderr pipe closed:")
    else:
        assert details == (["reader ended"] if reader == "early_error" else [])
    retry = cause == "disconnect" and not rm_failed
    assert retryable(first) == retry and len(attempts) == (2 if retry else 1)
    observed, seen = {}, set()
    for attempt in attempts:
        # run() binds an attempt after _measure returns. check_trial checks
        # its shape and sample plan, the batch replay verifies the digest.
        check_trial("identical", dict(attempt, binding=""), observed, seen)
    assert observed == pilots
    summary = bench.analyze(entry, observed)
    if retry:
        assert summary["decision"] == "keep_baseline"
    else:
        rejected = side == "test" and reader == "clean" and not rm_failed
        assert summary["decision"] == ("rejected" if rejected else "inconclusive")
        assert set(summary) == {"decision", "reason"}

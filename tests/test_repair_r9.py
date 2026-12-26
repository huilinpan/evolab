"""A completed RPC keeps its cause regardless of when the controller wakes."""
import importlib
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from evolab import benchmark as bench
from evolab.evaluator.timing import _check_diagnostic, check_trial, failure_record, retryable

stream = importlib.import_module("evolab.runner.session")


@pytest.mark.parametrize("side", ["base", "test"])
@pytest.mark.parametrize("delivery", ["before_resume", "shutdown"])
@pytest.mark.parametrize("reply,primary", [
    ("eof", "transport_interrupted"), ("broken", "transport_interrupted"),
    ("timeout", "timeout"), ("wrong", "wrong_answer"),
    ("bad", "protocol_error"), ("load", "load_failed"),
])
def test_completed_rpc_followed_by_overflow(monkeypatch, side, delivery, reply, primary):
    case = bench.load_cases()[1][0]
    pilots = dict.fromkeys(bench.LOADS, 30_000_000)
    groups = dict.fromkeys(bench.LOADS, [case])
    target = int(side == "test")
    processes = []
    ready = b'{"status":"ready"}\n'
    pending = threading.Event()
    wait = stream.wait

    def frame(value):
        row = dict(kind="list", value=value, mutated=False)
        rows = [row] * bench.repeats(30_000_000)
        return json.dumps(dict(status="ok", rows=rows)).encode() + b"\n"

    class Process:
        def __init__(self, *args, **kwargs):
            self.index = len(processes)
            processes.append(self)
            self.stdin = io.BytesIO()
            self.stdout = self.stderr = self
            self.release = threading.Event()
            self.code = None
            self.calls = -1

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def read1(self, size):
            assert self.release.wait(5)
            return b"x" * size if self.index == target else b""

        def readline(self, size):
            self.calls += 1
            if self.index != target or self.calls != (0 if reply == "load" else 3):
                return ready if not self.calls else frame(case.expected)
            pending.set()
            if reply == "broken":
                raise BrokenPipeError("disconnected")
            if reply == "timeout":
                raise TimeoutError()
            return {"eof": b"", "wrong": frame([-1]), "bad": b"?\n", "load": b"{}\n"}[reply]

        def poll(self):
            return self.code

        def kill(self):
            self.code = -1
            self.release.set()

        def wait(self):
            return self.code

    def synchronized(futures, **kwargs):
        done, rest = wait(futures, **kwargs)
        if pending.is_set() and delivery == "before_resume":
            log, rpc = futures
            assert rpc.done() and not log.done()
            processes[target].release.set()
            log.result(timeout=2)
            return wait(futures, timeout=0)
        return done, rest

    monkeypatch.setattr(stream, "wait", synchronized)
    monkeypatch.setattr(stream, "subprocess", MagicMock(Popen=Process))
    monkeypatch.setattr(stream, "_docker", lambda *args: "")
    entry = dict(name="counts", gate="eligible", attempts=[])
    bench._measure(entry, groups, pilots)
    trial, = entry["attempts"]
    assert len(trial["samples"]) == (0 if reply == "load" else 4 + target)
    assert trial["cleanup_verified"] == [True] * (1 + target if reply == "load" else 2)
    assert not retryable(trial)
    first = trial["failure"]
    second, = trial["secondary"]
    assert (first["side"], first["stage"], first["code"]) == (
        side, "load" if reply == "load" else "pair", primary)
    assert (second["side"], second["stage"], second["code"]) == (side, "close", "output_limit")
    check_trial("counts", dict(trial, binding=""), pilots, set())
    entry["summary"] = bench.analyze(entry, pilots)
    assert entry["summary"] == {"decision": "inconclusive", "reason": trial["error"]}
    assert bench._stop(entry)


@pytest.mark.parametrize("time_of_log,expected", [(9, "output_limit"), (11, "timeout")])
@pytest.mark.parametrize("io_error", [False, True])
def test_log_arrives_while_rpc_blocked(monkeypatch, time_of_log, expected, io_error):
    # Simulate an RPC unblocked by the overflow kill. Its EOF or write error
    # is a consequence of the kill. A deadline that passed first still wins.
    clock = [0]
    started, killed = threading.Event(), threading.Event()
    monkeypatch.setattr(stream, "monotonic", lambda: clock[0])

    def read(size):
        assert started.wait(2)
        clock[0] = time_of_log
        return b"x" * (stream.OUTPUT_BYTES + 1)

    def reply(size):
        started.set()
        assert killed.wait(2)
        if io_error:
            raise BrokenPipeError("closed after kill")
        return b""

    proc = SimpleNamespace(stdin=io.BytesIO(), stdout=SimpleNamespace(readline=reply),
                           stderr=SimpleNamespace(read1=read), poll=lambda: None, kill=killed.set)
    with ThreadPoolExecutor(2) as pool:
        client = stream.Session(proc, "target", pool)
        with pytest.raises(stream.Rejected) as exc:
            client.request({"inputs": []})
        assert exc.value.code == expected


@pytest.mark.parametrize("channel", ["stdin", "stdout", "stderr"])
@pytest.mark.parametrize("stage", ["load", "pilot", "warmup", "pair", "close"])
@pytest.mark.parametrize("code", ["transport_interrupted", "timeout"])
def test_channel_diagnostics_match_live_observation(channel, stage, code):
    record = failure_record("base", stage, code, f"{channel} pipe closed: stream closed")
    if code == "transport_interrupted" and (stage == "close") == (channel == "stderr"):
        _check_diagnostic(record["failure"], ["left"])
    else:
        with pytest.raises(ValueError, match="pipe failure"):
            _check_diagnostic(record["failure"], ["left"])


@pytest.mark.parametrize("detail", ["stdin pipe closed", "stdout pipe closed: ", "stdin pipe closed: reason"])
def test_pipe_evidence_requires_allocated_session_and_detail(detail):
    record = failure_record("test", "load", "transport_interrupted", detail)
    with pytest.raises(ValueError, match="pipe failure"):
        _check_diagnostic(record["failure"], ["left"])
    if not detail.endswith("reason"):
        with pytest.raises(ValueError, match="pipe failure"):
            _check_diagnostic(record["failure"], ["left", "right"])

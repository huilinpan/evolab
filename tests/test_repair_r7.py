"""Ordering of stream completion, final reader observations and replay."""
import importlib
import io
import json
import threading
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from evolab import benchmark as bench
from evolab.evaluator.timing import check_trial, failure_record, retryable

stream = importlib.import_module("evolab.runner.session")


@pytest.mark.parametrize("tail,cleanup", [
    ("at_limit", True), ("over", True), ("over", False), ("error", True),
])
def test_reader_finishes_after_drain_deadline(monkeypatch, tail, cleanup):
    # Release the final read only on Popen exit, between drain and pool join.
    release = threading.Event()

    class Process:
        code = None

        def __init__(self, *args, **kwargs):
            self.stderr = self
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(b'{"status":"ready"}\n')
            self.data = io.BytesIO(b"x" * stream.OUTPUT_BYTES)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            release.set()

        def read1(self, size):
            block = self.data.read(size)
            if block:
                return block
            assert release.wait(3)
            if tail == "error":
                raise OSError("late reader failure")
            return b"x" if tail == "over" else b""

        def poll(self):
            return self.code

        def kill(self):
            self.code = -1

        def wait(self):
            return self.code

    def docker(*args):
        if args[0] == "rm":
            assert client.log.done()
            if not cleanup:
                raise OSError("rm failed")
        return ""

    monkeypatch.setattr(stream, "_docker", docker)
    monkeypatch.setattr(stream, "subprocess", MagicMock(Popen=Process))
    monkeypatch.setattr(stream, "LOG_DRAIN_SECONDS", 0)
    trial = dict(sessions=["left"], cleanup_verified=[True])
    final = {"at_limit": TimeoutError, "over": stream.Rejected, "error": OSError}
    with pytest.raises(final[tail] if cleanup else stream.CleanupFailure):
        with bench._side(trial, "test", "counts") as client:
            exc = stream.Unavailable("lost response from left")
            bench._failure(trial, exc, "base", "pair")
            raise exc

    assert trial["cleanup_verified"] == [True, cleanup]
    assert trial["failure"]["side"] == "base"
    faults = trial["secondary"]
    assert all((f["side"], f["stage"]) == ("test", "close") for f in faults)
    assert faults[0]["detail"] == "TimeoutError"
    expected = ["transport_interrupted"]
    if tail == "over":
        expected.append("output_limit")
    if tail == "error":
        expected.append("transport_interrupted")
        assert faults[1]["detail"] == "late reader failure"
    if not cleanup:
        expected.append("cleanup_unverified")
    assert [f["code"] for f in faults] == expected
    assert retryable(trial) == (tail != "over" and cleanup)


def completed_client(frame, eof):
    def submit(fn, request):
        future = Future()
        try:
            future.set_result(fn(request))
        except Exception as exc:
            future.set_exception(exc)
        return future

    client = object.__new__(stream.Session)
    client.name = "right"
    client.proc = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(frame))
    client.pool = SimpleNamespace(submit=submit)
    client.log_exceeded = threading.Event()
    client.log = Future()
    if eof:
        client.log.set_result(None)
    return client


@pytest.mark.parametrize("eof", [False, True])
@pytest.mark.parametrize("reply", ["invalid", "wrong", "correct", "empty"])
def test_rpc_and_log_completion(monkeypatch, reply, eof):
    case = bench.load_cases()[1][0]
    row = dict(kind="list", mutated=False, value=[-1] if reply == "wrong" else case.expected)
    frame = json.dumps(dict(status="ok", rows=[row])).encode() + b"\n"
    frame = {"invalid": b"?\n", "empty": b""}.get(reply, frame)
    client = completed_client(frame, eof)
    monkeypatch.setattr(stream, "perf_counter_ns", iter([10, 29]).__next__)
    if reply in ("invalid", "wrong"):
        with pytest.raises(stream.Rejected) as error:
            client.measure([case])
        assert error.value.code == ("protocol_error" if reply == "invalid" else "wrong_answer")
    elif reply == "empty" or eof:
        with pytest.raises(stream.Unavailable, match="lost response from right"):
            client.measure([case])
    else:
        assert client.measure([case]) == 19


def test_ready_with_closed_log_is_not_a_live_session():
    client = completed_client(b'{"status":"ready"}\n', True)
    with pytest.raises(stream.Unavailable, match="lost response from right"):
        client.request({"source": ""})


@pytest.mark.parametrize("primary,closing,valid", [
    ("output_limit", ["base"], False),
    ("output_limit", ["test"], True),
    ("transport_interrupted", ["test", "base"], True),
    ("transport_interrupted", ["test", "test"], False),
    ("transport_interrupted", ["base", "base"], False),
])
def test_limit_unique_within_each_side(primary, closing, valid):
    trial = dict(samples=[], sessions=["left", "right"], cleanup_verified=[True, True],
                 raw={}, warmups={}, binding="", secondary=[],
                 **failure_record("base", "warmup", primary, primary))
    for side in closing:
        record = failure_record(side, "close", "output_limit", "output_limit")
        trial["secondary"].append(record["failure"])
        trial["error"] += " | " + record["error"]
    pilots = dict.fromkeys(bench.LOADS, 30_000_000)
    if valid:
        assert check_trial("counts", trial, pilots, set()) == 0
    else:
        with pytest.raises(ValueError, match="duplicate session output limit"):
            check_trial("counts", trial, pilots, set())

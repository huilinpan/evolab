"""A finished response does not imply that its stderr has drained."""
import importlib
import io
import threading
from unittest.mock import MagicMock

import pytest

from evolab import benchmark as bench, cli
from evolab.evaluator.timing import check_trial, collect, failure_record, retryable

stream = importlib.import_module("evolab.runner.session")


@pytest.mark.parametrize("size,drop,extra", [
    (65536, True, None), (65537, False, None), (65537, True, None),
    (65537, True, "reader"), (65537, True, "cleanup"), (65537, True, "both_sides"),
])
def test_overflow_is_observed_on_exceptional_exit(fake, monkeypatch, tmp_path, capsys,
                                                 size, drop, extra):
    _, clock = fake
    clients = []

    class Process:
        def __init__(self, *args, **kwargs):
            self.stdin = io.BytesIO()
            self.stderr = self
            self.code = None
            self.ready = threading.Event()
            self.data = io.BytesIO()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def read1(self, n):
            assert self.ready.wait(5)
            return self.data.read(n)

        def poll(self):
            return self.code

        def kill(self):
            self.code = -1
            self.ready.set()
            if extra == "reader" and self is clients[5].proc:
                raise OSError("reader failed after setting overflow")

        def wait(self, timeout=None):
            self.ready.set()
            if self.code is None:
                self.code = 0
            return self.code

    class Client(stream.Session):
        def __init__(self, *args):
            self.index = len(clients)
            self.calls = 0
            clients.append(self)
            super().__init__(*args)

        def request(self, data):
            return {"status": "ready"}, 1

        def measure(self, cases):
            self.calls += 1
            clock.append(self.index)
            if self.index == 4 and self.calls == 4:
                # The test side of pair 1 has returned. Release its reader
                # before reporting a lost response from the baseline.
                assert clients[5].calls == 4
                for client in ([clients[5], self] if extra == "both_sides" else [clients[5]]):
                    client.proc.data = io.BytesIO(b"x" * size)
                    client.proc.ready.set()
                    try:
                        client.log.result(timeout=2)
                    except OSError:
                        assert extra == "reader"
                    assert client.log_exceeded.is_set() == (size > 65536)
                if drop:
                    raise bench.Unavailable(f"lost response from {self.name}")
            if self.log_exceeded.is_set():
                raise bench.Rejected("output_limit")
            return 2_000_000

    def docker(*args):
        if extra == "cleanup" and args[0] == "rm" and len(clients) > 5 and args[-1] == clients[5].name:
            raise OSError("rm failed")
        return ""

    monkeypatch.setattr(bench, "session", stream.session)
    monkeypatch.setattr(stream, "Session", Client)
    monkeypatch.setattr(stream, "_docker", docker)
    monkeypatch.setattr(stream, "subprocess", MagicMock(Popen=Process))
    batch = bench.run()
    entry = batch["entries"][2]
    first = entry["attempts"][0]
    assert len(first["samples"]) == (7 if drop else 9)
    assert first["cleanup_verified"] == [True, extra != "cleanup"]
    causes = [first["failure"], *first.get("secondary", [])]
    limits = [f["side"] for f in causes if f["code"] == "output_limit"]
    if size == 65536:
        assert not limits and retryable(first) and len(entry["attempts"]) == 2
        assert bench.finished(batch)
    else:
        assert limits == (["test", "base"] if extra == "both_sides" else ["test"])
        assert not retryable(first) and len(entry["attempts"]) == 1
        if drop:
            assert len(batch["entries"]) == 3
            assert entry["summary"]["decision"] == "inconclusive"
            assert (causes[0]["side"], causes[0]["stage"]) == ("base", "pair")
            if extra == "reader":
                assert "reader failed" in first["error"]
            if extra == "cleanup":
                assert causes[-1]["kind"] == "cleanup"
        else:
            assert entry["summary"]["decision"] == "rejected" and len(causes) == 1
    folder = bench.save(batch, tmp_path)
    assert bench.replay(tmp_path, "latest") == batch
    rc = cli.main(["bench", "--replay", "latest", "--runs-dir", str(tmp_path)])
    out, err = capsys.readouterr()
    assert rc == (2 if drop and size > 65536 else 0)
    assert not err and out == (folder / "report.md").read_text("utf8")


def trial_data(prefix=None):
    pilots = dict.fromkeys(bench.LOADS, 30_000_000)
    samples = []

    def read(*step):
        samples.append(dict(step=list(step), ns=123))
        return 123

    raw, warm = collect("counts", pilots, read)
    trial = dict(samples=samples[:prefix], sessions=["left", "right"], cleanup_verified=[True, True],
                 raw=raw if prefix is None else {}, warmups=warm if prefix is None else {}, binding="")
    return trial, pilots


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("detail,valid", [
    ("attach exit 3: right", True), ("attach did not exit: right", True),
    ("attach exit 0: right", False), ("lost response from right", False),
    ("transport interrupted: right", False), ("attach exit 3: left", False),
])
def test_only_finish_can_report_attach_exit(version, detail, valid):
    trial, pilots = trial_data()
    trial.update(failure_record("test", "close", "transport_interrupted", detail))
    if version == 2:
        trial["failure"] = dict(side="test", stage="close", kind="transport")
        trial["error"] = "candidate close failed: " + detail
    if valid:
        assert check_trial("counts", trial, pilots, set(), version) > 0 and retryable(trial)
    else:
        with pytest.raises(ValueError):
            check_trial("counts", trial, pilots, set(), version)


@pytest.mark.parametrize("side,name", [("test", "right"), ("base", "left")])
@pytest.mark.parametrize("detail", ["reader failed", "attach exit 3: ", "attach did not exit: "])
def test_unwinding_cannot_reenter_finish(side, name, detail):
    trial, pilots = trial_data(5)
    trial.update(failure_record("test", "pair", "transport_interrupted", "lost response from right"))
    reader = detail == "reader failed"
    record = failure_record(side, "close", "transport_interrupted", detail if reader else detail + name)
    trial["secondary"] = [record["failure"]]
    trial["error"] += " | " + record["error"]
    if reader:
        assert check_trial("counts", trial, pilots, set()) > 0 and retryable(trial)
    else:
        with pytest.raises(ValueError):
            check_trial("counts", trial, pilots, set())

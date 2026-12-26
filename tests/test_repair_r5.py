"""Compound session failures must agree across scheduling, storage and CLI replay."""
import importlib
import json
from copy import deepcopy
from unittest.mock import MagicMock

import pytest

from evolab import benchmark as b, cli
from evolab.contracts import digest
from evolab.evaluator.timing import binding, retryable

stream = importlib.import_module("evolab.runner.session")


@pytest.fixture
def inject(fake, monkeypatch):
    """Use real session/attach contexts. Only the Docker boundary and time are fake."""
    _, clock = fake
    names = []

    def run(cause, *, log_failures=(), rm_failures=(), disconnects=()):
        def command(*args):
            if args[0] == "rm" and names.index(args[-1]) in rm_failures:
                raise b.Unavailable("simulated rm failure")
            return ""

        class Client:
            def __init__(self, proc, name, pool):
                self.name = name
                self.i = len(names)
                names.append(name)
                self.calls = 0
                self.log = self

            def request(self, data):
                if self.i == 5 and cause == "load_failed":
                    raise b.Rejected(cause)
                return {"status": "ready"}, 1

            def measure(self, cases):
                self.calls += 1
                clock.append(self.i)
                if self.calls == 3:
                    if self.i in disconnects:
                        raise b.Unavailable(f"lost response from {self.name}")
                    if self.i == 5 and cause in ("timeout", "wrong_answer"):
                        raise b.Rejected(cause)
                return 1_000_000 if self.i in (5, 7) else 2_000_000

            def finish(self):
                if self.i == 5 and cause == "output_limit":
                    raise b.Rejected(cause)

            def result(self, timeout):
                if self.i in log_failures:
                    raise OSError("stderr reader failed")

        monkeypatch.setattr(b, "session", stream.session)
        monkeypatch.setattr(stream, "Session", Client)
        monkeypatch.setattr(stream, "_docker", command)
        monkeypatch.setattr(stream, "subprocess", MagicMock())
        return b.run()

    return run


def round_trip(batch, root, expected, capsys):
    original = b.render(batch)
    folder = b.save(batch, root)
    assert b.replay(root, "latest") == batch
    assert cli.main(["bench", "--runs-dir", str(root), "--replay", "latest"]) == expected
    out, err = capsys.readouterr()
    assert not err and out == original == (folder / "report.md").read_text("utf8")


@pytest.mark.parametrize("cause,stage,size", [
    ("output_limit", "close", 136), ("wrong_answer", "pair", 5), ("timeout", "pair", 5),
    ("load_failed", "load", 0),
])
@pytest.mark.parametrize("logs", [(4,), (5,), (5, 4)])
def test_rejection_survives_unwinding(inject, tmp_path, capsys, cause, stage, size, logs):
    batch = inject(cause, log_failures=logs)
    assert len(batch["entries"]) == 3
    entry = batch["entries"][-1]
    trial, = entry["attempts"]
    assert entry["summary"]["decision"] == "inconclusive"
    assert not retryable(trial) and trial["cleanup_verified"] == [True, True]
    assert trial["failure"]["side"] == "test" and trial["failure"]["code"] == cause
    assert trial["failure"]["stage"] == stage and len(trial["samples"]) == size
    assert [(f["side"], f["stage"], f["code"]) for f in trial["secondary"]] == [
        ("test" if i == 5 else "base", "close", "transport_interrupted") for i in logs]
    round_trip(batch, tmp_path, 2, capsys)


@pytest.mark.parametrize("failed", [(4,), (5,), (4, 5)])
def test_cleanup_failure_vetoes_transport_retry(inject, tmp_path, capsys, failed):
    batch = inject(None, disconnects=(5,), log_failures=(5, 4), rm_failures=failed)
    assert len(batch["entries"]) == 3
    trial, = batch["entries"][-1]["attempts"]
    assert not retryable(trial)
    assert trial["cleanup_verified"] == [i not in failed for i in (4, 5)]
    assert sum(f["kind"] == "cleanup" for f in trial["secondary"]) == len(failed)
    round_trip(batch, tmp_path, 2, capsys)


@pytest.mark.parametrize("drops", [(5,), (5, 7)])
def test_confirmed_disconnect_retry_limit(inject, tmp_path, capsys, drops):
    batch = inject(None, disconnects=drops)
    entry = batch["entries"][2]
    first, second = entry["attempts"]
    assert retryable(first)
    assert second["state"] == ("complete" if len(drops) == 1 else "interrupted")
    assert b.finished(batch) == (len(drops) == 1)
    round_trip(batch, tmp_path, 0 if len(drops) == 1 else 2, capsys)


def test_rehash_does_not_authorize_contradictions(inject, tmp_path, capsys):
    batch = inject(None, disconnects=(5,))
    for i, template in enumerate((
        "lost response from {base}", "transport interrupted: {base}",
        "attach exit 3: {test}", "attach did not exit: {test}",
        "lost response from {test} | candidate pair failed: timeout",
        "lost response from {test} | candidate pair failed: wrong_answer",
        "lost response from {test} | candidate close failed: cleanup_unverified",
    )):
        bad = deepcopy(batch)
        trial = bad["entries"][2]["attempts"][0]
        base, test = trial["sessions"]
        text = template.format(base=base, test=test)
        trial["failure"]["detail"] = text
        trial["error"] = f"candidate pair failed: transport_interrupted ({text})"
        trial["binding"] = binding(bad, "counts", trial)
        root = tmp_path / str(i)
        folder = root / bad["id"]
        folder.mkdir(parents=True)
        (folder / "bench.json").write_text(json.dumps(bad), "utf8")
        (folder / "checksum.txt").write_text(digest(bad), "ascii")
        assert cli.main(["bench", "--runs-dir", str(root), "--replay", "latest"]) == 2
        out, err = capsys.readouterr()
        assert not out and "Traceback" not in err

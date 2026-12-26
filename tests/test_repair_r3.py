"""R3: replay damaged copies, fault injection and real isolated session checks."""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from evolab import benchmark as b, cli
from evolab.benchmarks.fixtures import COUNTS
from evolab.contracts import Candidate, ExecutionResult, digest
from evolab.evaluator.judge import judge
from evolab.evaluator.timing import binding
from evolab.runner.session import CleanupFailure, Rejected, Session, Unavailable, session
from evolab.verification import replay, save

docker = pytest.mark.skipif(os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="requires local Docker")


@pytest.mark.docker
@docker
@pytest.mark.parametrize("wrong", [False, True])
def test_snapshot_across_calls(wrong):
    runner = b.DockerRunner()
    assert runner.doctor()["status"] == "ready"
    source = COUNTS + """
original = rolling_unique
buf = []
def rolling_unique(events, window):
    buf[:] = original(events, window)
    return buf
"""
    if wrong:
        source = COUNTS + """
original = rolling_unique
previous = None
def rolling_unique(events, window):
    global previous
    if previous is not None:
        previous.pop()
        previous = None
    result = original(events, window)
    if len(events) in (0, 128):
        result.append(-1)
        previous = result
    return result
"""
    cases = b.load_cases()[1]
    group = dict(b.workloads())["sparse"]
    with session(source) as side:
        for sample in [cases[:1], cases, group[:1], group]:
            result = runner.execute(Candidate(id="buffer", source=source), sample)
            assert result.cleanup_verified
            verdict = judge(result, sample)
            if wrong:
                assert verdict.status == "wrong_answer"
                assert (verdict.case_id, verdict.index) == (sample[0].id, len(sample[0].events))
                with pytest.raises(Rejected, match="wrong_answer"):
                    side.measure(sample)
            else:
                assert verdict.status == "eligible"
                assert side.measure(sample) > 0


@pytest.mark.docker
@docker
@pytest.mark.parametrize("sizes", [(65536,), (65537,), (32768, 32768), (32768, 32769), (1000000,)])
def test_final_and_cumulative_logs(sizes):
    assert b.DockerRunner().doctor()["status"] == "ready"
    cases = b.load_cases()[1][:1]
    source = f"""sizes = iter({sizes})
def rolling_unique(events, window):
    print('x' * next(sizes), end='', flush=True)
    return []
"""
    error = pytest.raises(Rejected, match="output_limit") if sum(sizes) > 65536 else nullcontext()
    with error, session(source) as side:
        for _ in sizes:
            assert side.measure(cases) > 0


def test_delayed_log_after_reply():
    # The stderr reader cannot deliver the last byte until the client sends EOF.
    eof = threading.Event()
    blocks = iter([b"x" * 8192] * 8 + [b"x", b""])

    def read(size):
        assert eof.wait(2)
        return next(blocks)

    proc = SimpleNamespace(stdin=BytesIO(), stdout=BytesIO(b'{"status":"ready"}\n'),
                           stderr=SimpleNamespace(read1=read), poll=lambda: 0, wait=lambda timeout: 0)
    with ThreadPoolExecutor(2) as pool:
        client = Session(proc, "delayed", pool)
        assert client.request({})[0]["status"] == "ready"
        proc.stdin = SimpleNamespace(close=eof.set)
        with pytest.raises(Rejected, match="output_limit"):
            client.finish()


def test_overflow_wakes_blocked_rpc():
    blocked, release = threading.Event(), threading.Event()

    def read(size):
        assert blocked.wait(2)
        return b"x" * 65537

    def rpc(_):
        blocked.set()
        assert release.wait(2)
        return None

    proc = SimpleNamespace(stderr=SimpleNamespace(read1=read), poll=lambda: 0)
    with ThreadPoolExecutor(2) as pool:
        client = Session(proc, "blocked", pool)
        client._rpc = rpc
        try:
            with pytest.raises(Rejected, match="output_limit"):
                client.request({})
        finally:
            release.set()


def test_empty_replay_never_runs(tmp_path, monkeypatch, capsys):
    for key in ("exclusive", "run", "save", "session", "DockerRunner"):
        monkeypatch.setattr(b, key, Mock(side_effect=AssertionError(key)))
    assert cli.main(["bench", "--replay", "", "--runs-dir", str(tmp_path)]) == 2
    assert not capsys.readouterr().out and not list(tmp_path.iterdir())


def test_damaged_timings(fake, tmp_path, capsys):
    original = b.run()
    for tag in ("graft", "gate", "candidate", "response", "session", "pilot", "retry", "clock",
                "cpu", "null", "size", "probe", "cleanup", "input", "history"):
        batch = deepcopy(original)
        rows = batch["entries"]
        trial = rows[2]["attempts"][0]
        if tag == "graft":
            rows[-1] = dict(deepcopy(rows[2]), name="lossy_set")
        elif tag == "gate":
            rows[-1].update(gate=None, summary=dict(decision="rejected", reason=None))
        elif tag == "candidate":
            batch["gates"]["counts"]["candidate"] = batch["gates"]["extra_work"]["candidate"]
        elif tag == "response":
            batch["gates"]["counts"]["execution"]["stdout"] = "{}"
        elif tag == "input":
            batch["gates"]["counts"]["task_hash"] = "bad"
        elif tag == "session":
            trial["sessions"][0] = rows[0]["attempts"][0]["sessions"][0]
        elif tag == "pilot":
            batch["pilots"]["sparse"] = 1
        elif tag == "retry":
            rows[2]["attempts"].insert(0, {"state": "interrupted", "error": "cleanup unverified"})
        elif tag == "clock":
            batch["elapsed_ns"] = 1
        elif tag == "cpu":
            batch["environment"]["limits"]["cpu_max"][0] = "800000"
        elif tag == "null":
            rows[-1]["summary"]["reason"] = None
        elif tag == "size":
            trial["samples"][0]["step"][-1] += 1
        elif tag == "probe":
            del batch["environment"]["probe_container"]
        elif tag == "cleanup":
            trial["cleanup_verified"][0] = False
        elif tag == "history":
            trial["samples"].pop()
        trial["binding"] = binding(batch, "counts", trial)
        # Bypass rendering for damaged objects, as a user modifying a copy would.
        folder = tmp_path / tag / batch["id"]
        folder.mkdir(parents=True)
        (folder / "bench.json").write_text(json.dumps(batch), "utf8")
        (folder / "checksum.txt").write_text(digest(batch), "ascii")
        assert cli.main(["bench", "--replay", "latest", "--runs-dir", str(folder.parent)]) == 2, tag
        out, err = capsys.readouterr()
        assert not out and "Traceback" not in err, tag


@pytest.mark.parametrize("target", ["doctor", "baseline", "identical", "lossy_set"])
def test_gate_stops_and_saves(fake, monkeypatch, tmp_path, target):
    runner, calls = fake
    execute = runner.execute

    def injected(self, candidate, cases):
        if candidate.id != target:
            return execute(self, candidate, cases)
        if target == "lossy_set":
            return execute(self, b._candidate("counts"), cases).model_copy(update={"container": "negative"})
        return ExecutionResult(status="runner_unavailable", container="lost", stderr="rm failed")

    if target == "doctor":
        env = runner().doctor()
        monkeypatch.setattr(runner, "doctor", lambda self: dict(
            env, status="runner_unavailable", probe_cleanup_verified=False, error="rm failed"))
    monkeypatch.setattr(runner, "execute", injected)
    batch = b.run()
    assert not b.finished(batch)
    b.save(batch, tmp_path)
    assert b.replay(tmp_path, "latest") == batch
    if target == "lossy_set":
        assert batch["entries"][-1]["attempts"] == []
        assert batch["entries"][-1]["summary"]["decision"] == "inconclusive"
    else:
        assert not calls and "rm failed" in b.render(batch)


@pytest.mark.parametrize("stage", ["load", "measure", "close", "cleanup", "transport", "candidate"])
def test_failure_history(fake, monkeypatch, tmp_path, stage):
    original = b.session
    started = []

    @contextmanager
    def failing(source):
        with original(source) as side:
            started.append(side.name)
            i = len(started)
            if i == 1 and stage == "load":
                error = Rejected("timeout")
                error.container = side.name
                raise error
            if (i == 1 and stage == "measure") or (i == 2 and stage == "candidate"):
                side.measure = Mock(side_effect=Rejected("timeout"))
            if i == 2 and stage == "transport":
                side.measure = Mock(side_effect=Unavailable("disconnect"))
            yield side
            if i == 1 and stage == "close":
                raise Rejected("output_limit")
            if i == 2 and stage == "cleanup":
                raise CleanupFailure("cleanup unverified")

    monkeypatch.setattr(b, "session", failing)
    batch = b.run()
    b.save(batch, tmp_path)
    assert b.replay(tmp_path, "latest") == batch
    entry = batch["entries"][0]
    assert len(entry["attempts"]) == (2 if stage == "transport" else 1)
    if stage == "transport":
        assert b.finished(batch)
        first = entry["attempts"][0]
        first["cleanup_verified"][0] = False
        first["failure"].update(kind="cleanup", side="base", stage="close")
        first["error"] = "baseline close failed: cleanup unverified"
        first["binding"] = binding(batch, "identical", first)
        b.save(batch, tmp_path / "bad")
        with pytest.raises(ValueError):
            b.replay(tmp_path / "bad", "latest")
    else:
        assert not b.finished(batch)
        assert entry["summary"]["decision"] == ("rejected" if stage == "candidate" else "inconclusive")
        assert len(started) == (1 if stage == "load" else 2)


@pytest.mark.parametrize("damage", ["manifest", "probe"])
def test_fixed_suite_coverage(tmp_path, damage):
    from pathlib import Path
    from support import simulated_probe
    batch = replay(Path(__file__).resolve().parents[1] / "examples", "latest")
    batch.update(schema=3, environment=simulated_probe())
    if damage == "manifest":
        del batch["manifest"][1:]
        del batch["records"][1:]
    else:
        del batch["environment"]["probe_container"], batch["environment"]["probe_cleanup_verified"]
    save(batch, tmp_path)
    with pytest.raises(ValueError):
        replay(tmp_path, "latest")

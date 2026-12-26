"""Host-side tests use synthetic timing data and never run candidate code."""
import json
import os

import pytest

from evolab import benchmark as bench
from evolab.benchmarks.d01 import reference
from evolab.contracts import digest
from evolab.evaluator.paired import LOADS, PROTOCOL, decide, order, repeats, statistics, workloads
from evolab.runner.session import Rejected, Unavailable


def rows(phase, base=2000, test=1000):
    return [{"load": load, "order": order(i), "pair": i, "base_ns": base, "test_ns": test}
            for load in LOADS for i in range(PROTOCOL["pairs"][phase])]


def test_windows_and_batch_calibration():
    for _, cases in workloads():
        assert [len(c.events) for c in cases] == [128, 1024, 4096]
        for c in cases:
            assert reference(c.events[:350], c.window) == list(c.expected[:350])
            last = c.events[-1][0]
            assert len({user for t, user in c.events if t > last - c.window}) == c.expected[-1]
    assert repeats(1) == 8 and repeats(30_000_000) == 2 and repeats(100_000_000) == 1


def test_local_gain_and_same_source_guard():
    table = statistics(rows("retest"), "retest")
    assert table["G"] == 2 and table["interval"] == [2, 2]
    assert decide(table, "retest") == "qualified_local"
    assert decide(table, "retest", identical=True) == "keep_baseline"
    assert decide(statistics(rows("retest", 1000, 1200), "retest"), "retest") == "keep_baseline"
    assert decide(dict(table, interval=[0.99, 2]), "retest") == "keep_baseline"
    assert decide(dict(table, worst=0.94), "retest") == "keep_baseline"
    with pytest.raises(ValueError):
        decide(table, "screen")


def test_noise_gate():
    raw = rows("calibration", 1000)
    assert decide(statistics(raw, "calibration"), "calibration") == "keep_baseline"
    for r in raw[:4]:
        r["base_ns"] = 2000
    assert decide(statistics(raw, "calibration"), "calibration") == "inconclusive"


@pytest.mark.parametrize("change", ["missing", "duplicate", "order", "zero", "bool"])
def test_invalid_pairs(change):
    raw = rows("retest")
    if change == "missing":
        raw.pop()
    elif change == "duplicate":
        raw[2] = raw[0]
    elif change == "order":
        raw[0]["order"].reverse()
    else:
        raw[1]["test_ns"] = False if change == "bool" else 0
    with pytest.raises(ValueError):
        statistics(raw, "retest")


def test_replay_and_gating(fake, tmp_path):
    batch = bench.run()
    assert bench.finished(batch)
    assert [r["summary"]["decision"] for r in batch["entries"]] == [
        "keep_baseline", "keep_baseline", "keep_baseline", "rejected"]
    assert batch["entries"][-1]["attempts"] == []
    folder = bench.save(batch, tmp_path)
    assert bench.render(bench.replay(tmp_path, "latest")) == (folder / "report.md").read_text("utf8")
    batch["entries"][1]["summary"]["decision"] = "qualified_local"
    (folder / "bench.json").write_text(json.dumps(batch), "utf8")
    (folder / "checksum.txt").write_text(digest(batch), "ascii")
    with pytest.raises(ValueError, match="decision"):
        bench.replay(tmp_path, "latest")


def test_noisy_control_stops_before_candidates(fake, monkeypatch):
    cls, _ = fake
    monkeypatch.setattr(cls, "measure", lambda self, cases: 30_000_000 if self.name == "0" else 60_000_000)
    batch = bench.run()
    assert len(batch["entries"]) == 1 and not bench.finished(batch)


@pytest.mark.parametrize("exc,tries", [(Rejected("timeout"), 1), (Unavailable("transport"), 2)])
def test_bounded_retry(fake, monkeypatch, exc, tries):
    def fail(self, cases):
        if self.name == "1" or isinstance(exc, Unavailable):
            raise exc
        return 30_000_000
    monkeypatch.setattr(fake[0], "measure", fail)
    batch = bench.run()
    assert not bench.finished(batch)
    assert len(batch["entries"][0]["attempts"]) == tries


def test_bad_baseline_timing_stops_experiment(fake, monkeypatch):
    def fail(self, cases):
        raise Rejected("timeout")
    monkeypatch.setattr(fake[0], "measure", fail)
    result = bench.run()["entries"][0]["summary"]
    assert result["decision"] == "inconclusive"
    assert "baseline pilot" in result["reason"]


@pytest.mark.docker
@pytest.mark.skipif(os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="explicit Docker run required")
def test_real_persistent_session_validates_each_reply():
    assert bench.DockerRunner().doctor()["status"] == "ready"
    _, cases = bench.load_cases()
    with bench.session(bench.FIXTURES["counts"][0]) as side:
        assert side.measure(cases[:2]) > 0
        assert side.measure(cases[2:]) > 0
    with bench.session(bench.FIXTURES["lossy_set"][0]) as side:
        with pytest.raises(Rejected, match="wrong_answer at repeated_user"):
            side.measure(cases[:5])


def test_exclusive_run_lock(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with bench.exclusive(), pytest.raises(Unavailable):
        with bench.exclusive():
            pytest.fail()
    assert not (tmp_path / "runs" / ".timing-lock").exists()

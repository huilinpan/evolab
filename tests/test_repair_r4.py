"""D01 batch-local input ownership and v2/v3 failure replay."""
import json
import os
from copy import deepcopy

import pytest

from evolab import benchmark as b, cli
from evolab.benchmarks.fixtures import COUNTS
from evolab.contracts import Candidate, digest
from evolab.evaluator.judge import judge
from evolab.evaluator.timing import binding
from evolab.runner.session import Rejected

docker = pytest.mark.skipif(os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="requires local Docker")


@pytest.mark.docker
@docker
@pytest.mark.parametrize("mode", ["clear", "observe", "buffer", "restore"])
def test_delayed_input_ownership(mode, monkeypatch):
    runner = b.DockerRunner()
    assert runner.doctor()["status"] == "ready"
    source = COUNTS + f"""
solve = rolling_unique
mode = {mode!r}
prior = None
saved = []
buffer = []
def rolling_unique(events, window):
    global prior, saved
    if prior is not None:
        if mode == 'clear':
            prior.clear()
        if mode == 'observe':
            assert prior == saved
        if mode == 'restore':
            prior[:] = saved
    prior = events
    saved = events.copy()
    value = solve(events, window)
    if mode == 'restore':
        events.clear()
    if mode == 'buffer':
        buffer[:] = value
        return buffer
    return value
"""
    mutated = mode in ("clear", "restore")
    status = "input_mutated" if mutated else "eligible"
    cases = b.load_cases()[1]
    monkeypatch.setitem(b.FIXTURES, "probe", (source, "eligible"))
    assert b._gate(runner, "probe", cases) == status
    with b.session(source) as client:
        for batch in (cases[1:3], cases, dict(b.workloads())["sparse"]):
            result = runner.execute(Candidate(id="probe", source=source), batch)
            assert result.cleanup_verified
            verdict = judge(result, batch)
            assert verdict.status == status
            if mutated:
                first = next(c.id for c in batch if c.events)
                assert verdict.case_id == first
                with pytest.raises(Rejected, match=f"input_mutated at {first}"):
                    client.measure(batch)
            else:
                assert client.measure(batch) > 0


@pytest.mark.docker
@docker
@pytest.mark.parametrize("fixture,code", [("stalled", "timeout"), ("empty_list", "wrong_answer")])
def test_real_timing_rejection_has_no_retry(fixture, code):
    assert b.DockerRunner().doctor()["status"] == "ready"
    # Direct timing fault injection only. Do not change the fixed CLI gate.
    entry = dict(name=fixture, attempts=[])
    groups = dict.fromkeys(b.LOADS, b.load_cases()[1][1:3])
    b._measure(entry, groups, dict.fromkeys(b.LOADS, 55_000_000))
    trial, = entry["attempts"]
    assert trial["state"] == "rejected" and trial["cleanup_verified"] == [True, True]
    assert trial["failure"]["code"] == code and trial["failure"]["side"] == "test"


def write_copy(root, batch):
    for row in batch["entries"]:
        for trial in row["attempts"]:
            trial["binding"] = binding(batch, row["name"], trial)
    path = root / batch["id"]
    path.mkdir(parents=True)
    (path / "bench.json").write_text(json.dumps(batch), "utf8")
    (path / "checksum.txt").write_text(digest(batch), "ascii")


def assert_rejected(root, capsys):
    assert cli.main(["bench", "--replay", "latest", "--runs-dir", str(root)]) == 2
    out, err = capsys.readouterr()
    assert not out and "Traceback" not in err and "evolab:" in err


def test_interruption_evidence(fake, monkeypatch, tmp_path, capsys):
    runner, calls = fake
    measure = runner.measure
    failed = False

    def drop_first_response(self, cases):
        nonlocal failed
        if not failed and self.name == "1":
            failed = True
            raise b.Unavailable(f"lost response from {self.name}")
        return measure(self, cases)

    monkeypatch.setattr(runner, "measure", drop_first_response)
    batch = b.run()
    assert b.finished(batch) and calls
    first, second = batch["entries"][0]["attempts"]
    assert first["failure"]["code"] == "transport_interrupted" and second["state"] == "complete"
    for version in (2, 3):
        good = deepcopy(batch)
        trial = good["entries"][0]["attempts"][0]
        if version == 2:
            good["protocol"]["version"] = 2
            good["signature"]["worker"] = b.OLD_WORKERS[2]
            trial["failure"].pop("code")
            detail = trial["failure"].pop("detail")
            trial["error"] = f"candidate warmup failed: {detail}"
        root = tmp_path / str(version)
        write_copy(root / "valid", good)
        assert b.replay(root / "valid", "latest") == good
        for reason in ("timeout", "wrong_answer at sparse-128: ", "output_limit", "input_mutated"):
            bad = deepcopy(good)
            interrupted = bad["entries"][0]["attempts"][0]
            if version == 2:
                interrupted["error"] = f"candidate warmup failed: {reason}"
            else:
                interrupted["failure"]["detail"] = reason
                interrupted["error"] = f"candidate warmup failed: transport_interrupted ({reason})"
            folder = root / reason.split()[0]
            write_copy(folder, bad)
            assert_rejected(folder, capsys)

    for key in ("code", "kind", "error", "missing"):
        bad = deepcopy(batch)
        interrupted = bad["entries"][0]["attempts"][0]
        if key == "code":
            interrupted["failure"]["code"] = "timeout"
        elif key == "kind":
            interrupted["failure"]["kind"] = "rejection"
        elif key == "missing":
            interrupted["failure"].pop("code")
        else:
            interrupted["error"] = "candidate warmup failed: timeout"
        write_copy(tmp_path / key, bad)
        assert_rejected(tmp_path / key, capsys)


def test_unrenderable_duration(fake, tmp_path, capsys):
    batch = b.run()
    batch["elapsed_ns"] = 10**320
    write_copy(tmp_path, batch)
    assert_rejected(tmp_path, capsys)
    with pytest.raises(ValueError, match="elapsed time"):
        b.render(batch)

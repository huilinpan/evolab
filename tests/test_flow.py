import json

import pytest

from evolab import cli
from evolab.benchmarks.d01 import load_cases
from evolab.benchmarks.fixtures import candidates
from evolab.contracts import ExecutionResult
from evolab.runner import docker
from evolab.verification import render, replay, save, verify
from support import simulated_probe


class Simulated:
    """Fake controller responses test the gate only, never runtime isolation."""
    def __init__(self, first="ok"):
        self.first = first
        self.called = []

    def doctor(self):
        return simulated_probe()

    def execute(self, candidate, cases):
        self.called.append(candidate.id)
        data = {"status": "ok", "rows": [
            {"kind": "list", "value": c.expected, "mutated": False} for c in cases]}
        return ExecutionResult(status=self.first if len(self.called) == 1 else "ok",
                               cleanup_verified=True, stdout=json.dumps(data),
                               returncode=0 if self.first == "ok" else None,
                               container="simulated-" + candidate.id)


def test_no_reference_in_payload():
    cases = load_cases()[1]
    request = json.loads(docker.payload(next(candidates()), cases))
    assert set(request) == {"inputs", "source"}
    assert len(request["inputs"]) == 133
    assert all(set(c) == {"events", "window"} for c in request["inputs"])


def test_no_host_fallback(monkeypatch):
    def missing(*args):
        raise docker.Unavailable("daemon unavailable")
    monkeypatch.setattr(docker, "_docker", missing)
    monkeypatch.setattr(docker, "_container", lambda *_: pytest.fail("unexpected execution"))
    runner = docker.DockerRunner()
    assert runner.execute(next(candidates()), []).status == "runner_unavailable"
    batch = verify(runner)
    assert batch["records"] == [] and batch["status"] == "blocked"


def test_limits_are_mandatory():
    with pytest.raises(docker.Unavailable):
        docker._verify_limits({"cpu_max": ["max", "100000"]})


@pytest.mark.parametrize("failure,batch_state", [
    ("timeout", "baseline_failed"), ("runner_unavailable", "blocked")
])
def test_bad_baseline_stops_batch(failure, batch_state):
    runner = Simulated(failure)
    batch = verify(runner)
    assert batch["status"] == batch_state
    assert runner.called == ["baseline"]


def test_accidental_acceptance_fails_batch():
    batch = verify(Simulated())
    assert batch["status"] == "failed"
    assert not next(r["matched"] for r in batch["records"]
                    if r["candidate"]["id"] == "lossy_set")


def test_replay_is_read_only_and_detects_changes(tmp_path):
    batch = verify(Simulated("timeout"))
    folder = save(batch, tmp_path)
    assert replay(tmp_path, "latest") == batch
    assert render(replay(tmp_path, batch["run_id"])) == (folder / "report.md").read_text("utf-8")
    with pytest.raises(FileExistsError):
        save(batch, tmp_path)
    batch["status"] = "passed"
    (folder / "run.json").write_text(json.dumps(batch), "utf-8")
    with pytest.raises(ValueError, match="checksum"):
        replay(tmp_path, "latest")


def test_cli_exit_codes_and_offline_requirement(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "DockerRunner", lambda: Simulated("timeout"))
    argv = ["verify", "--task", "D01", "--candidates", "fixtures", "--runs-dir", str(tmp_path)]
    with pytest.raises(SystemExit):
        cli.main(argv)
    assert cli.main(argv + ["--offline"]) == 1
    assert cli.main(["report", "--runs-dir", str(tmp_path)]) == 1
    assert cli.main(["report", "--run", "../other", "--runs-dir", str(tmp_path)]) == 2


def test_unavailable_cli(monkeypatch, tmp_path):
    def missing(*args):
        raise docker.Unavailable("daemon unavailable")
    monkeypatch.setattr(docker, "_docker", missing)
    assert cli.main(["doctor"]) == 2
    assert cli.main(["verify", "--task", "D01", "--candidates", "fixtures",
                     "--offline", "--runs-dir", str(tmp_path)]) == 2
    assert replay(tmp_path, "latest")["status"] == "blocked"


@pytest.mark.parametrize("change", ["summary", "manifest", "partial", "source", "verdict"])
def test_replay_checks_internal_consistency_even_when_checksum_matches(tmp_path, change):
    batch = verify(Simulated())
    first = batch["records"][0]
    if change == "summary":
        batch["status"] = "passed"
    elif change == "manifest":
        batch["manifest"][0]["expected"] = "timeout"
    elif change == "partial":
        batch["records"].pop()
    elif change == "source":
        first["candidate"]["source"] += "# different"
    else:
        first["verdict"]["status"] = "timeout"
    save(batch, tmp_path)
    with pytest.raises(ValueError):
        replay(tmp_path, "latest")


@pytest.mark.parametrize("state,expected_status,expected_ready,cleaned", [
    ({"Status": "exited", "OOMKilled": True, "ExitCode": 137, "Error": ""}, "memory_limit", True, True),
    ({"Status": "exited", "OOMKilled": False, "ExitCode": 137, "Error": ""}, "runtime_error", True, True),
    ({"Status": "exited", "OOMKilled": False, "ExitCode": 3, "Error": ""}, "runtime_error", True, True),
    ({"Status": "created", "OOMKilled": False, "ExitCode": 0, "Error": "oci start error"}, "runner_unavailable", False, True),
    ({"Status": "running", "OOMKilled": False, "ExitCode": 0, "Error": ""}, "runner_unavailable", False, True),
    ("not-json", "runner_unavailable", False, True),
    ("inspect-error", "runner_unavailable", False, True),
    ("rm-error", "runner_unavailable", False, False),
])
def test_container_exit_inspection_and_cleanup(monkeypatch, state, expected_status, expected_ready, cleaned):
    cases = load_cases()[1][:2]
    good = json.dumps({"status": "ok", "rows": [
        {"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]})

    def fake_docker(*args):
        cmd = args[0]
        if cmd == "create":
            return "cid"
        if cmd == "inspect":
            if state == "inspect-error":
                raise docker.Unavailable("docker inspect: daemon lost")
            return state if isinstance(state, str) else json.dumps(state)
        if cmd == "rm":
            if state == "rm-error":
                raise docker.Unavailable("docker rm: TimeoutExpired")
            return ""
        if cmd == "ps":
            return ""
        raise AssertionError(args)

    calls = []

    def fake_exchange(name, _data):
        calls.append(name)
        if len(calls) == 1:
            code = state["ExitCode"] or 125 if isinstance(state, dict) else 137
            return ExecutionResult(status="ok", returncode=code, container=name)
        return ExecutionResult(status="ok", returncode=0, stdout=good, container=name)

    monkeypatch.setattr(docker, "_docker", fake_docker)
    monkeypatch.setattr(docker, "_exchange", fake_exchange)
    runner = docker.DockerRunner()
    runner.ready = True
    first = runner.execute(next(candidates()), cases)
    assert first.status == expected_status
    assert first.container.startswith("evolab-d01-")
    assert first.cleanup_verified is cleaned
    assert runner.ready is expected_ready
    if expected_ready:
        second = runner.execute(next(candidates()), cases)
        assert second.status == "ok" and second.cleanup_verified


@pytest.mark.parametrize("damage", [
    "as_list_raw", "as_list_rehashed", "missing_cases", "missing_task_hash",
    "missing_environment", "records_dict", "bad_row",
])
def test_corrupted_records_return_exit_code_2_without_traceback(tmp_path, damage):
    from evolab.contracts import digest
    batch = verify(Simulated("timeout"))
    folder = save(batch, tmp_path)
    payload_obj: object = json.loads((folder / "run.json").read_text("utf-8"))
    rehash = True
    if damage == "as_list_raw":
        payload_obj, rehash = [payload_obj], False
    elif damage == "as_list_rehashed":
        payload_obj = [payload_obj]
    elif damage == "missing_cases":
        payload_obj.pop("cases")
    elif damage == "missing_task_hash":
        payload_obj.pop("task_hash")
    elif damage == "missing_environment":
        payload_obj.pop("environment")
    elif damage == "records_dict":
        payload_obj["records"] = {}
    elif damage == "bad_row":
        payload_obj["records"] = ["not-a-dict"]
    (folder / "run.json").write_text(json.dumps(payload_obj), "utf-8")
    if rehash:
        (folder / "checksum.txt").write_text(digest(payload_obj) + "\n", "ascii")
    assert cli.main(["report", "--runs-dir", str(tmp_path)]) == 2


def test_latest_filters_illegal_dirs_and_never_hides_damaged_newest_run(tmp_path, capsys):
    from evolab.contracts import digest
    old_batch = dict(verify(Simulated("timeout")), run_id="20261218T140000000000Z-aaaaaaaa")
    save(old_batch, tmp_path)
    stray = tmp_path / "zz-not-a-run"
    stray.mkdir()
    (stray / "checksum.txt").write_text("ignored\n", "ascii")
    assert replay(tmp_path, "latest")["run_id"] == old_batch["run_id"]

    new_batch = dict(verify(Simulated("timeout")), run_id="20261218T150000000000Z-bbbbbbbb")
    newest = save(new_batch, tmp_path)
    broken = json.loads((newest / "run.json").read_text("utf-8"))
    broken.pop("cases")
    (newest / "run.json").write_text(json.dumps(broken), "utf-8")
    (newest / "checksum.txt").write_text(digest(broken) + "\n", "ascii")
    capsys.readouterr()
    assert cli.main(["report", "--run", "latest", "--runs-dir", str(tmp_path)]) == 2
    out, err = capsys.readouterr()
    assert out == "" and "aaaaaaaa" not in out and "evolab:" in err

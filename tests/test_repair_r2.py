"""R2 regressions. All damaged evidence is confined to pytest's temporary directory."""
import json
from pathlib import Path

import pytest

from evolab import cli
from evolab.contracts import ExecutionResult, digest
from evolab.runner import docker
from evolab.verification import replay, render

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def archive(tmp_path, change):
    b = replay(EXAMPLES, "latest")
    b["schema"] = 3
    b["environment"]["protocol_bytes"] = docker.PROTOCOL_BYTES
    b["environment"].update(probe_container="test-probe", probe_cleanup_verified=True)
    change(b)
    folder = tmp_path / b["run_id"]
    folder.mkdir()
    (folder / "run.json").write_text(json.dumps(b), "utf8")
    (folder / "checksum.txt").write_text(digest(b), "ascii")


def rejects(tmp_path, capsys):
    assert cli.main(["report", "--runs-dir", str(tmp_path)]) == 2
    out, err = capsys.readouterr()
    assert not out and "evolab:" in err and "Traceback" not in err


@pytest.mark.parametrize("key,value", [
    *(("cleanup_verified", v) for v in ["false", "true", 0, 1, None]),
    *(("returncode", v) for v in ["0", False, 0.0, 3, None]),
    ("container", ""), ("container", "   "),
])
def test_strict_result(tmp_path, capsys, key, value):
    archive(tmp_path, lambda b: b["records"][0]["execution"].update({key: value}))
    rejects(tmp_path, capsys)


@pytest.mark.parametrize("key", list(ExecutionResult.model_fields))
def test_no_execution_defaults_in_replay(tmp_path, capsys, key):
    archive(tmp_path, lambda b: b["records"][0]["execution"].pop(key))
    rejects(tmp_path, capsys)


@pytest.mark.parametrize("key", ["wall_seconds", "stream_bytes", "protocol_bytes"])
@pytest.mark.parametrize("value", [None, False, "1", 0, -1, 1.0])
def test_invalid_limits(tmp_path, capsys, key, value):
    archive(tmp_path, lambda b: b["environment"].update({key: value}))
    rejects(tmp_path, capsys)


@pytest.mark.parametrize("field", ["stream_bytes", "wall_seconds", "status", "protocol_bytes"])
def test_missing_environment(tmp_path, capsys, field):
    archive(tmp_path, lambda b: b["environment"].pop(field))
    rejects(tmp_path, capsys)


def test_false_cleanup_blocks_without_losing_evidence(tmp_path):
    def change(b):
        b["records"] = b["records"][:1]
        b["records"][0]["execution"]["cleanup_verified"] = False
        b["status"] = "blocked"
    archive(tmp_path, change)
    data = replay(tmp_path, "latest")
    assert data["status"] == "blocked" and "未确认" in render(data)


@pytest.mark.parametrize("stage", ["version", "create", "start", "inspect", "rm", "ps", "ready"])
def test_probe_diagnostics(monkeypatch, stage):
    captured = []
    # Isolate the mocked engine probe from the host's Python patch version.
    monkeypatch.setattr(docker.platform, "python_version", lambda: "3.12.14")
    monkeypatch.delenv("DOCKER_HOST", raising=False)

    def control(*args):
        cmd = args[0]
        if cmd == "create":
            captured.append(args[args.index("--name") + 1])
        if cmd == stage:
            raise docker.Unavailable(f"{cmd} failed")
        return {"context": "npipe://local", "version": "linux test", "image": "image"}.get(cmd, "")

    def exchange(name, _data):
        if stage == "start":
            raise OSError("start failed")
        return ExecutionResult(status="ok", returncode=1 if stage == "inspect" else 0,
                               container=name, stdout="{}")

    monkeypatch.setattr(docker, "_docker", control)
    monkeypatch.setattr(docker, "_exchange", exchange)
    monkeypatch.setattr(docker, "_verify_limits", lambda _: None)
    runner = docker.DockerRunner()
    result = runner.doctor()
    assert runner.ready is (stage == "ready")
    if stage == "version":
        assert "probe_container" not in result and not captured
    else:
        assert result["probe_container"] == captured[0]
        assert result["probe_cleanup_verified"] is (stage not in ("rm", "ps"))
    if stage != "ready":
        assert result["status"] == "runner_unavailable" and stage in result["error"]

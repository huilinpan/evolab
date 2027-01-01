"""EV-P34: simulate only the wire, never import a submitted function."""
from hashlib import sha256
import json
import os

import pytest

from evolab.evidence import read_json
from evolab.interview import manifest, replay
from evolab.runner import docker
from test_external_case_manifest import sealed
from test_generation import ready, transport

GOOD = ["107565","106242","106844","95065"]
BAD = ["106242","106844","107565","95065"]
EXTRA = GOOD[:3]+["107565","95065"]


@pytest.fixture
def wire(monkeypatch):
    seen = []
    monkeypatch.setattr(docker.DockerRunner, "doctor", ready)
    monkeypatch.setattr(docker.DockerRunner, "confirm_idle", lambda self: None)

    def exchange(script, packet):
        data = json.loads(packet)
        seen.append(data)
        assert script == docker.FUNCTION_WORKER
        assert set(data) == {"entry","args","inputs","limits","source"}
        assert len(data["inputs"]) == 1 and set(data["inputs"][0]) == {"words"}
        source = data["source"]
        actual = BAD if "sorted" in source else GOOD if "seen" in source else EXTRA
        if data["inputs"][0]["words"][0] == "109991":
            actual = ["109991"]
        row = dict(status="ok", mutated=False, value=actual)
        return transport(stdout=json.dumps(dict(status="ok", rows=[row])), stderr="",
                         container=f"evolab-d01-{len(seen):032x}")
    monkeypatch.setattr(docker, "_container", exchange)
    return seen


def start(tmp_path):
    src, out = tmp_path / "frozen", tmp_path / "run"
    pin = manifest.save(src, sealed())
    return out, replay.run(src, pin, out)


def test_six_cells_independent_offline_replay(tmp_path, wire, monkeypatch):
    out, pin = start(tmp_path)
    assert len(wire) == 6
    monkeypatch.setattr(docker, "DockerRunner", lambda: pytest.fail("offline means offline"))
    report = replay.verify(out, pin)
    assert report["decision"] == "controls_passed"
    cells = {(r["candidate"],r["window"]):r for r in report["rows"]}
    assert cells["n0","W1"]["first_difference"] == 1
    assert cells["adjacent","W1"]["first_difference"] == 4
    assert cells["n1","W1"]["actual"] == GOOD
    assert sum(r["status"] == "passed" for r in cells.values()) == 4
    with pytest.raises(ValueError):
        replay.verify(out, "0"*64)


@pytest.mark.parametrize("fault", ["timeout","cleanup","protocol","probe","reuse"])
def test_environment_failure_has_no_success_index(fault, tmp_path, wire, monkeypatch):
    result = transport(status="timeout", returncode=1)
    if fault == "cleanup":
        result = transport(cleanup_verified=False)
    elif fault == "protocol":
        result = transport(stdout='{"status":"ok","rows":[]}')
    elif fault == "probe":
        monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: {"status":"runner_unavailable"})
    elif fault == "reuse":
        row = dict(status="ok", mutated=False, value=GOOD)
        result = transport(stdout=json.dumps(dict(status="ok", rows=[row])), stderr="")
    monkeypatch.setattr(docker, "_container", lambda *_: result)
    with pytest.raises((ValueError,docker.Unavailable)):
        start(tmp_path)
    assert (tmp_path/"run"/"failure.json").is_file()
    assert not (tmp_path/"run"/"index.json").exists()


@pytest.mark.parametrize("row,status", [
    (dict(status="ok", value=GOOD, mutated=True),"input_mutated"),
    (dict(status="ok", value=[1], mutated=False),"invalid_type"),
    (dict(status="runtime_error", mutated=False),"runtime_error"),
    (dict(status="ok", value=GOOD, mutated=False),"passed"),
])
def test_ineffective_control_does_not_qualify(row, status, tmp_path, wire, monkeypatch):
    original = docker._container
    def substitute(script, data):
        r = original(script, data)
        if len(wire) == 1:
            return r.model_copy(update={"stdout":json.dumps(dict(status="ok",rows=[row]))})
        return r
    monkeypatch.setattr(docker, "_container", substitute)
    out, pin = start(tmp_path)
    report = replay.verify(out,pin)
    assert report["rows"][0]["status"] == status
    assert report["decision"] == "invalid_controls"


def test_static_gate_before_probe(tmp_path,monkeypatch):
    monkeypatch.setattr(docker, "DockerRunner", lambda: pytest.fail("no runner"))
    monkeypatch.setattr(manifest, "ADJACENT", "def unique_strings(words): return open(words)")
    with pytest.raises(ValueError):
        start(tmp_path)


@pytest.mark.parametrize("file", ["summary.json","report.md","receipts.json","manifest.json"])
def test_even_reindexed_changes_are_reconstructed(file,tmp_path,wire):
    out, pin = start(tmp_path)
    path = out/file
    if file == "report.md":
        path.write_bytes(b"everything passed")
    else:
        data = read_json(path)
        if file == "summary.json":
            data["rows"][0]["actual"] = GOOD
        elif file == "receipts.json":
            data.pop()
        else:
            data["cases"][0]["expected"] = BAD
        path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        replay.verify(out,pin)
    idx = out/"index.json"
    index = read_json(idx)
    index[file] = sha256(path.read_bytes()).hexdigest()
    idx.write_text(json.dumps(index))
    with pytest.raises(ValueError):
        replay.verify(out, sha256(idx.read_bytes()).hexdigest())


@pytest.mark.docker
@pytest.mark.skipif(os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="needs local Docker")
def test_real_isolation_and_recheck(tmp_path):
    out, pin = start(tmp_path)
    assert replay.verify(out,pin)["decision"] == "controls_passed"


def test_manual_example_is_never_counted_as_transfer(tmp_path, wire):
    from evolab.interview.__main__ import main
    src = tmp_path/"fixed"
    pin = manifest.save(src, sealed({"words":GOOD, "expected":GOOD}))
    args = ["run", str(src), "--out", str(tmp_path/"a"), "--expect"]
    assert main(args+["0"*64]) == 2 and wire == []
    assert main(args+[pin]) == 0
    assert main(args+[pin]) == 2 and len(wire) == 1
    report = read_json(tmp_path/"a"/"summary.json")
    assert report["decision"] == "sample_passed" and len(report["rows"]) == 1
    assert report["rows"][0]["candidate"] == "n1"


def test_rejudge_distinguishes_bad_candidate_from_bad_controls(tmp_path,wire):
    out, _ = start(tmp_path)
    receipts = read_json(out/"receipts.json")
    receipts[2]["execution"]["stdout"] = receipts[0]["execution"]["stdout"]
    result = replay.evaluate(sealed(),read_json(out/"probe.json"),receipts)
    assert result["decision"] == "candidate_rejected"


def test_independent_acceptance_rejects_same_run_twice(tmp_path):
    import subprocess
    import sys
    from test_external_case_manifest import DATA
    out, pin = tmp_path, "a"*64
    runner = DATA.parent/"accept_external_cases.py"
    assert runner.is_file()
    result = subprocess.run([sys.executable, "-I", "-B", str(runner),
                             "--live", str(out), "--live-expect", pin,
                             "--installed", str(out), "--installed-expect", pin],
                            capture_output=True, text=True)
    assert result.returncode != 0 and "independent" in result.stderr

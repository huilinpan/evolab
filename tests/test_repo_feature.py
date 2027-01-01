"""EV-G07: Add a testable pure feature to the pinned orders repository copy.

Verifies: real orders fields inspected (no fabricated refund/status fields),
baseline passes legacy tests and fails new feature check (red -> green),
legacy behavior preserved, out-of-scope edits rejected, minimal diff & replay command
exported, source snapshot untouched, and zero host execution of snapshot/candidate code.
"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from evolab import cli, repo_isolation, repository
from evolab.contracts import ExecutionResult, digest

REPO_ROOT = Path(__file__).resolve().parents[1]
ORDERS_SAMPLE = REPO_ROOT / "plans" / "repo-sample"

BAD_TIE_FEATURE = (
    "def top_ordered_items(items: list[int], k: int) -> list[int]:\n"
    "    if k <= 0 or not items:\n"
    "        return []\n"
    "    counts = {}\n"
    "    for item in items:\n"
    "        counts[item] = counts.get(item, 0) + 1\n"
    "    ranked = sorted(counts, key=lambda item: (-counts[item], -item))\n"
    "    return ranked[:k]\n"
)


def _patch_feature_docker(monkeypatch, *, mode: str = "pass", doctor_ready: bool = True):
    from evolab import repo_feature
    from evolab.runner import docker

    oracle_legacy = repo_isolation._oracle(repo_isolation.cases())
    feat_cases = repo_feature.feature_cases()
    test_ids = [
        "test_counts.Counts.test_empty",
        "test_counts.Counts.test_missing_repeated_and_unchanged",
        "test_counts.Counts.test_pipeline",
    ]
    calls = {"n": 0}

    def fake_doctor(self):
        if not doctor_ready:
            return {"status": "runner_unavailable", "error": "docker blocked"}
        return {
            "status": "ready", "python": "3.12.14", "server": "linux 29.10.2",
            "image": docker.IMAGE, "image_id": "sha256:" + "a" * 64,
            "wall_seconds": docker.WALL_SECONDS, "stream_bytes": docker.OUTPUT_BYTES,
            "protocol_bytes": docker.PROTOCOL_BYTES,
            "probe_container": "feat-probe-0", "probe_cleanup_verified": True,
            "limits": {
                "uid": 65534, "root_read_only": True, "interfaces": ["lo"],
                "memory_max": 512 * 1024**2, "pids_max": 32, "tmp_bytes": 16 * 1024**2,
                "caps": 0, "no_new_privileges": 1, "docker_socket": False,
                "python": "3.12.14", "cpu_max": ["100000", "100000"],
            },
        }

    def fake_container(script: str, data: bytes) -> ExecutionResult:
        calls["n"] += 1
        job = json.loads(data.decode("utf-8"))
        side = job["side"]
        action = job["action"]
        cname = f"evolab-feat-{calls['n']}"
        if action == "legacy_tests":
            passed = not (side == "trial" and mode == "legacy_regression")
            val = [{"module": "test_counts", "tests": 3, "passed": passed, "succeeded": test_ids if passed else []}]
            reply = {"status": "ok", "value": val}
        elif action == "legacy_behavior":
            reply = {
                "status": "ok",
                "value": {
                    "contract": oracle_legacy["outputs"],
                    "workload": oracle_legacy["workload"] if mode != "legacy_regression" else 0,
                },
            }
        elif action == "new_feature":
            if side == "baseline":
                reply = {"status": "missing_feature", "detail": "AttributeError: top_ordered_items"}
            elif mode == "pass":
                all_cases = feat_cases["public"] + feat_cases["properties"] + feat_cases["holdout"]
                reply = {"status": "ok", "value": [list(c["expected"]) for c in all_cases]}
            elif mode == "bad_feature":
                all_cases = feat_cases["public"] + feat_cases["properties"] + feat_cases["holdout"]
                vals = [list(c["expected"]) for c in all_cases]
                vals[1] = list(reversed(vals[1]))
                reply = {"status": "ok", "value": vals}
            elif mode == "mutate_input":
                reply = {"status": "input_mutated", "case_index": 0, "detail": "items mutated"}
            else:
                reply = {"status": "error", "error": "RuntimeError"}
        else:
            raise AssertionError(f"unexpected action {action}")
        return ExecutionResult(
            status="ok", stdout=json.dumps(reply), returncode=0, container=cname, cleanup_verified=True,
        )

    monkeypatch.setattr(docker.DockerRunner, "doctor", fake_doctor)
    monkeypatch.setattr(docker, "_container", fake_container)
    return calls


def test_ev_g07_feature_red_to_green_legacy_preserved_and_scope_enforced(tmp_path, monkeypatch):
    from evolab import repo_feature

    before_snap = repository.inspect(ORDERS_SAMPLE)

    # 1. Inspect orders feature contract: no refund/status fields, uses item order counts only
    spec = repo_feature.feature_contract(ORDERS_SAMPLE)
    assert spec["feature_id"] == "orders_top_items_v1"
    assert spec["uses_refund_or_status"] is False
    assert spec["target_file"] == "inventory_counts.py"
    assert spec["function"] == "top_ordered_items"
    assert "test_counts.py" in spec["protected_files"]

    # 2. Full red -> green lifecycle with mocked Docker isolation
    _patch_feature_docker(monkeypatch, mode="pass")
    out_ok = tmp_path / "feat-ok"
    assert cli.main(["repo", "feature", str(ORDERS_SAMPLE), "--rule", "--out", str(out_ok)]) == 0
    assert {p.name for p in out_ok.iterdir()} == {"feature.json", "patch.diff", "addition.txt", "checksum.txt", "report.md"}
    rec = json.loads((out_ok / "feature.json").read_text(encoding="utf-8"))
    assert rec["status"] == "verified"
    assert rec["baseline_failed_new_feature"] is True
    assert rec["baseline_passed_legacy_tests"] is True
    assert rec["trial_passed_legacy"] is True
    assert rec["trial_passed_new_feature"] is True
    assert rec["applied_to_source"] is False
    assert rec["snapshot_unchanged"] is True
    assert rec["rollback"]["reversible"] is True
    assert "def top_ordered_items" in (out_ok / "patch.diff").read_text(encoding="utf-8")
    assert repository.inspect(ORDERS_SAMPLE) == before_snap

    # Offline --verify passes on untampered feature dir and rejects tampering
    assert cli.main(["repo", "feature", str(ORDERS_SAMPLE), "--verify", str(out_ok)]) == 0
    tamp = deepcopy(rec)
    tamp["baseline_failed_new_feature"] = False
    (out_ok / "feature.json").write_text(json.dumps(tamp), encoding="utf-8")
    (out_ok / "checksum.txt").write_text(digest(tamp) + "\n", encoding="ascii")
    assert cli.main(["repo", "feature", str(ORDERS_SAMPLE), "--verify", str(out_ok)]) == 2

    # 3. Wrong new-feature behavior (bad tie-break) -> rejected with public counterexample
    bad_file = tmp_path / "bad_tie.py"
    bad_file.write_text(BAD_TIE_FEATURE, encoding="utf-8", newline="\n")
    _patch_feature_docker(monkeypatch, mode="bad_feature")
    out_bad = tmp_path / "feat-bad"
    assert cli.main([
        "repo", "feature", str(ORDERS_SAMPLE), "--candidate", str(bad_file),
        "--reason", "wrong tie order negative control", "--out", str(out_bad),
    ]) == 1
    rec_bad = json.loads((out_bad / "feature.json").read_text(encoding="utf-8"))
    assert rec_bad["status"] == "rejected"
    assert rec_bad["reason"] == "new_feature_failed"
    assert rec_bad["counterexample"] is not None

    # 4. Out-of-scope edit attempt (protected test_counts.py or touching existing count_orders) -> rejected before Docker
    calls_oob = _patch_feature_docker(monkeypatch, doctor_ready=False)
    assert cli.main([
        "repo", "feature", str(ORDERS_SAMPLE), "--rule",
        "--target-file", "test_counts.py", "--out", str(tmp_path / "feat-oob-test"),
    ]) == 2
    assert calls_oob["n"] == 0

    # Candidate trying to sneak a second function (overwrite count_orders) -> rejected
    sneak_file = tmp_path / "sneak.py"
    sneak_file.write_text(
        repo_feature.rule_feature_source() + "\ndef count_orders(items, queries):\n    return []\n",
        encoding="utf-8",
    )
    assert cli.main([
        "repo", "feature", str(ORDERS_SAMPLE), "--candidate", str(sneak_file),
        "--reason", "sneak modify existing function", "--out", str(tmp_path / "feat-sneak"),
    ]) == 2

    # 5. Docker unavailable -> stops cleanly with inconclusive / runner_unavailable, zero host exec
    out_un = tmp_path / "feat-unavail"
    assert cli.main(["repo", "feature", str(ORDERS_SAMPLE), "--rule", "--out", str(out_un)]) == 2
    rec_un = json.loads((out_un / "feature.json").read_text(encoding="utf-8"))
    assert rec_un["status"] == "inconclusive"
    assert rec_un["reason"] == "runner_unavailable"
    assert rec_un["host_fallback_executed"] is False
    assert (out_un / "patch.diff").is_file()


def test_ev_g07_legacy_regression_mutation_and_replay_origin(tmp_path, monkeypatch):
    from evolab import repo_feature

    # 1. Legacy test regression -> rejected with exit code 1
    _patch_feature_docker(monkeypatch, mode="legacy_regression")
    out_reg = tmp_path / "feat-legacy-reg"
    assert cli.main(["repo", "feature", str(ORDERS_SAMPLE), "--rule", "--out", str(out_reg)]) == 1
    rec_reg = json.loads((out_reg / "feature.json").read_text(encoding="utf-8"))
    assert rec_reg["status"] == "rejected" and rec_reg["reason"] == "legacy_tests_failed"

    # 2. Runtime input mutation -> rejected with reason="input_mutated"
    _patch_feature_docker(monkeypatch, mode="mutate_input")
    out_mut = tmp_path / "feat-mut"
    assert cli.main(["repo", "feature", str(ORDERS_SAMPLE), "--rule", "--out", str(out_mut)]) == 1
    assert json.loads((out_mut / "feature.json").read_text(encoding="utf-8"))["reason"] == "input_mutated"

    # 3. Static input mutation (`items.sort()`) rejected before Docker
    bad_mut = tmp_path / "mut_static.py"
    bad_mut.write_text(
        "def top_ordered_items(items: list[int], k: int) -> list[int]:\n"
        "    items.sort()\n"
        "    return items[:k]\n",
        encoding="utf-8",
    )
    calls = _patch_feature_docker(monkeypatch, doctor_ready=False)
    assert cli.main([
        "repo", "feature", str(ORDERS_SAMPLE), "--candidate", str(bad_mut),
        "--reason", "mutates items", "--out", str(tmp_path / "feat-mut-static"),
    ]) == 2
    assert calls["n"] == 0

    # 4. Offline --replay records honest origin="replay" & passes when Docker ready
    rep_file = tmp_path / "feat_replay.json"
    rep_file.write_text(json.dumps({
        "version": 1,
        "task": "inventory_counts.py:top_ordered_items",
        "responses": [{"source": repo_feature.rule_feature_source()}],
    }), encoding="utf-8")
    _patch_feature_docker(monkeypatch, mode="pass")
    out_rep = tmp_path / "feat-replay"
    assert cli.main([
        "repo", "feature", str(ORDERS_SAMPLE), "--replay", str(rep_file),
        "--reason", "离线回放新增计数排行函数", "--out", str(out_rep),
    ]) == 0
    rec_rep = json.loads((out_rep / "feature.json").read_text(encoding="utf-8"))
    assert rec_rep["origin"] == "replay" and rec_rep["recording_sha256"] and rec_rep["status"] == "verified"



def test_empty_legacy_suite_cannot_pass(monkeypatch):
    from evolab import repo_feature
    from evolab.runner import docker
    _patch_feature_docker(monkeypatch)
    original = docker._container

    def empty(script, data):
        result = original(script, data)
        if json.loads(data)["action"] == "legacy_tests":
            return result.model_copy(update={"stdout": '{"status":"ok","value":[]}'})
        return result

    monkeypatch.setattr(docker, "_container", empty)
    record, _, _ = repo_feature.run_feature(ORDERS_SAMPLE, origin="rule")
    assert record["status"] != "verified" and len(record["phases"]) == 1



def test_manual_feature_cannot_claim_rule_origin(monkeypatch):
    from evolab import repo_feature
    _patch_feature_docker(monkeypatch)
    with pytest.raises(ValueError):
        repo_feature.run_feature(ORDERS_SAMPLE, origin="rule", addition_bytes=BAD_TIE_FEATURE.encode())


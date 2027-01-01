"""EV-08, EV-09, EV-10: constrained repo patch, isolated verification, and entry-level review report.

All repository execution tests mock isolated Docker execution; snapshot and candidate
code are never imported or executed on the host.
"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from evolab import cli, repo_isolation, repo_optimization, repo_profile, repository
from evolab.contracts import ExecutionResult, digest

REPO_ROOT = Path(__file__).resolve().parents[1]
ORDERS_SAMPLE = REPO_ROOT / "plans" / "repo-sample"

FAST_COUNT_ORDERS = (
    "def count_orders(items: list[int], queries: list[int]) -> list[int]:\n"
    "    frequencies = {}\n"
    "    for key in items:\n"
    "        frequencies[key] = frequencies[key] + 1 if key in frequencies else 1\n"
    "    return [frequencies[q] if q in frequencies else 0 for q in queries]\n"
)

ALL_ZERO_COUNT_ORDERS = (
    "def count_orders(items: list[int], queries: list[int]) -> list[int]:\n"
    "    return [0 for _ in queries]\n"
)

DROP_DUPLICATES_COUNT_ORDERS = (
    "def count_orders(items: list[int], queries: list[int]) -> list[int]:\n"
    "    seen = set(items)\n"
    "    return [1 if q in seen else 0 for q in queries]\n"
)

MUTATE_INPUT_COUNT_ORDERS = (
    "def count_orders(items: list[int], queries: list[int]) -> list[int]:\n"
    "    items.sort()\n"
    "    return [sum(item == target for item in items) for target in queries]\n"
)


def _make_ev07_plan(tmp_path: Path) -> Path:
    scope = repository.analyze_scope(ORDERS_SAMPLE)
    profile = {
        "schema": "repo-diagnostic-profile-v1",
        "snapshot_sha256": scope["manifest_sha256"],
        "entry": "report_workload.py:render_report",
        "timing_phase": "diagnostic_only",
        "total_entry_ns": 145_000_000,
        "peak_memory_bytes": 1_048_576,
        "rows": [
            {
                "target": "inventory_counts.py:count_orders",
                "calls": 1,
                "cumulative_ns": 138_713_502,
                "own_ns": 138_200_000,
                "peak_memory_bytes": 524_288,
            },
            {
                "target": "inventory_counts.py:append_log",
                "calls": 0,
                "cumulative_ns": 0,
                "own_ns": 0,
                "peak_memory_bytes": 0,
            },
        ],
    }
    plan = repo_profile.build_plan(ORDERS_SAMPLE, profile)
    out = tmp_path / "ev07-plan"
    repo_profile.save_plan(scope, plan, out, ORDERS_SAMPLE)
    return out


# ---------- EV-08: Constrained Patch Bundle ----------

def test_ev08_constrained_patch_rule_replay_and_rejections(tmp_path):
    from evolab import repo_patch

    plan_dir = _make_ev07_plan(tmp_path)
    before_inv = repository.inspect(ORDERS_SAMPLE)

    # 1. Rule patch produces minimal reversible diff, leaves snapshot untouched, verifies cleanly
    out_rule = tmp_path / "patch-rule"
    assert cli.main(["repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir), "--rule", "--out", str(out_rule)]) == 0
    assert {p.name for p in out_rule.iterdir()} == {
        "patch_bundle.json", "patch.diff", "replacement.txt", "checksum.txt", "report.md"
    }
    bundle = json.loads((out_rule / "patch_bundle.json").read_text(encoding="utf-8"))
    assert bundle["schema"] == "repo-patch-bundle-v1"
    assert bundle["origin"] == "rule"
    assert bundle["target"] == "inventory_counts.py:count_orders"
    assert bundle["snapshot_unchanged"] is True
    assert bundle["applied_to_source"] is False
    assert bundle["rollback"]["reversible"] is True
    assert bundle["change_stats"]["changed_files"] == 1
    assert bundle["change_stats"]["changed_functions"] == 1
    assert bundle["change_stats"]["added_lines"] > 0
    assert repository.inspect(ORDERS_SAMPLE) == before_inv

    # Verify CLI passes on untampered bundle, fails if diff or origin is forged
    assert cli.main(["repo", "patch", str(ORDERS_SAMPLE), "--verify", str(out_rule)]) == 0

    forged = deepcopy(bundle)
    forged["origin"] = "historical_model"
    t_dir = tmp_path / "patch-forged-origin"
    t_dir.mkdir()
    for name in ("patch.diff", "replacement.txt", "report.md"):
        (t_dir / name).write_bytes((out_rule / name).read_bytes())
    (t_dir / "patch_bundle.json").write_text(json.dumps(forged), encoding="utf-8")
    (t_dir / "checksum.txt").write_text(digest(forged) + "\n", encoding="ascii")
    assert cli.main(["repo", "patch", str(ORDERS_SAMPLE), "--verify", str(t_dir)]) == 2

    # 2. Offline replay JSON records honest origin="replay" and recording_sha256
    rep_json = tmp_path / "cand_replay.json"
    rep_json.write_text(json.dumps({
        "version": 1,
        "task": "inventory_counts.py:count_orders",
        "responses": [{"source": FAST_COUNT_ORDERS}],
    }), encoding="utf-8")
    out_rep = tmp_path / "patch-replay"
    assert cli.main([
        "repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir),
        "--replay", str(rep_json), "--reason", "离线回放频次表重写", "--out", str(out_rep),
    ]) == 0
    rep_bundle = json.loads((out_rep / "patch_bundle.json").read_text(encoding="utf-8"))
    assert rep_bundle["origin"] == "replay"
    assert rep_bundle["recording_sha256"]

    # 3. Forbid modifying protected files (test_counts.py, report_workload.py) or unadmitted target (append_log)
    for bad_target in (
        "test_counts.py:test_pipeline",
        "report_workload.py:render_report",
        "inventory_counts.py:append_log",
        "evolab-repo.json:manifest",
    ):
        with pytest.raises(ValueError):
            repo_patch.build_constrained_patch(
                ORDERS_SAMPLE, plan_dir,
                origin="manual",
                replacement=FAST_COUNT_ORDERS.encode("utf-8"),
                reason="attempt out-of-scope edit",
                target_override=bad_target,
            )

    # 4. Forbid forged/unapproved origins directly at API level
    for forged_origin in ("historical_model", "synthetic", "local_model", "auto"):
        with pytest.raises(ValueError):
            repo_patch.build_constrained_patch(
                ORDERS_SAMPLE, plan_dir,
                origin=forged_origin,
                replacement=FAST_COUNT_ORDERS.encode("utf-8"),
                reason="forged provenance",
            )


# ---------- EV-09: Isolated Repository Verification ----------

def _patch_repo_verify_docker(monkeypatch, *, mode: str = "pass", doctor_ready: bool = True):
    from evolab.runner import docker

    oracle = repo_isolation._oracle(repo_isolation.cases())
    test_ids = [
        "test_counts.Counts.test_empty",
        "test_counts.Counts.test_missing_repeated_and_unchanged",
        "test_counts.Counts.test_pipeline",
    ]
    calls = {"n": 0}

    def fake_doctor(self):
        if not doctor_ready:
            return {"status": "runner_unavailable", "error": "docker pipe blocked"}
        return {
            "status": "ready", "python": "3.12.14", "server": "linux 29.10.2",
            "image": docker.IMAGE, "image_id": "sha256:" + "a" * 64,
            "wall_seconds": docker.WALL_SECONDS, "stream_bytes": docker.OUTPUT_BYTES,
            "protocol_bytes": docker.PROTOCOL_BYTES,
            "probe_container": "rv-probe-0", "probe_cleanup_verified": True,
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
        action = job["action"]
        side = job["side"]
        cname = f"evolab-rv-{calls['n']}"
        if action == "tests":
            passed = True
            succeeded = list(test_ids)
            if side == "trial" and mode in ("all_zero", "drop_duplicates"):
                passed = False
                succeeded = ["test_counts.Counts.test_empty"]
            val = [{"module": "test_counts", "tests": 3, "passed": passed, "succeeded": succeeded}]
            payload = {"status": "ok", "value": val}
        elif action == "contract":
            if side == "baseline" or mode == "pass":
                payload = {"status": "ok", "value": oracle["outputs"]}
            elif mode == "all_zero":
                payload = {"status": "ok", "value": [[0 for _ in q] for _, q in repo_isolation.cases()]}
            elif mode == "drop_duplicates":
                payload = {
                    "status": "ok",
                    "value": [[1 if q in set(items) else 0 for q in qs] for items, qs in repo_isolation.cases()],
                }
            elif mode == "mutate_input":
                payload = {"status": "input_mutated", "case_index": 2, "detail": "input list modified in place"}
            else:
                payload = {"status": "error", "error": "RuntimeError"}
        elif action == "workload":
            val = oracle["workload"] if (side == "baseline" or mode == "pass") else 0
            payload = {"status": "ok", "value": val}
        else:
            raise AssertionError(f"unexpected action {action}")
        return ExecutionResult(
            status="ok",
            stdout=json.dumps(payload),
            returncode=0,
            container=cname,
            cleanup_verified=(mode != "cleanup_failed" or calls["n"] != 2),
        )

    monkeypatch.setattr(docker.DockerRunner, "doctor", fake_doctor)
    monkeypatch.setattr(docker, "_container", fake_container)
    return calls


def test_ev09_accepts_valid_and_rejects_zero_dup_mutate_out_of_scope_and_unavailable(tmp_path, monkeypatch):
    from evolab import repo_verify

    plan_dir = _make_ev07_plan(tmp_path)
    p_valid = tmp_path / "p-valid"
    assert cli.main(["repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir), "--rule", "--out", str(p_valid)]) == 0

    # 1. Valid candidate passes all isolated phases and verifies cleanly
    _patch_repo_verify_docker(monkeypatch, mode="pass")
    v_ok = tmp_path / "v-ok"
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--patch", str(p_valid), "--out", str(v_ok)]) == 0
    rec_ok = json.loads((v_ok / "verify.json").read_text(encoding="utf-8"))
    assert rec_ok["status"] == "verified"
    assert rec_ok["cleanup_verified"] is True
    assert rec_ok["snapshot_unchanged"] is True
    assert len(rec_ok["phases"]) == 5
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--verify", str(v_ok)]) == 0

    # 2. All-zero candidate -> rejected with explicit counterexample & failure_kind
    zero_file = tmp_path / "zero.py"
    zero_file.write_text(ALL_ZERO_COUNT_ORDERS, encoding="utf-8", newline="\n")
    p_zero = tmp_path / "p-zero"
    assert cli.main([
        "repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir),
        "--candidate", str(zero_file), "--reason", "all zero negative control", "--out", str(p_zero),
    ]) == 0
    _patch_repo_verify_docker(monkeypatch, mode="all_zero")
    v_zero = tmp_path / "v-zero"
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--patch", str(p_zero), "--out", str(v_zero)]) == 1
    rec_zero = json.loads((v_zero / "verify.json").read_text(encoding="utf-8"))
    assert rec_zero["status"] == "rejected"
    assert rec_zero["reason"] in ("oracle_mismatch", "tests_failed")
    assert rec_zero["counterexample"] is not None

    # 3. Drop-duplicates candidate -> rejected with explicit duplicate mismatch
    dup_file = tmp_path / "dup.py"
    dup_file.write_text(DROP_DUPLICATES_COUNT_ORDERS, encoding="utf-8", newline="\n")
    p_dup = tmp_path / "p-dup"
    assert cli.main([
        "repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir),
        "--candidate", str(dup_file), "--reason", "drop duplicates negative control", "--out", str(p_dup),
    ]) == 0
    _patch_repo_verify_docker(monkeypatch, mode="drop_duplicates")
    v_dup = tmp_path / "v-dup"
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--patch", str(p_dup), "--out", str(v_dup)]) == 1
    rec_dup = json.loads((v_dup / "verify.json").read_text(encoding="utf-8"))
    assert rec_dup["status"] == "rejected"
    assert rec_dup["counterexample"] is not None

    # 4. In-place input mutation (both runtime isolated detection and static rejection)
    _patch_repo_verify_docker(monkeypatch, mode="mutate_input")
    v_mut = tmp_path / "v-mut"
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--patch", str(p_valid), "--out", str(v_mut)]) == 1
    rec_mut = json.loads((v_mut / "verify.json").read_text(encoding="utf-8"))
    assert rec_mut["status"] == "rejected"
    assert rec_mut["reason"] == "input_mutated"

    # Static check directly rejects `items.sort()` candidate before container
    res_static_mut = repo_verify.verify_candidate_change(
        ORDERS_SAMPLE, plan_dir, "inventory_counts.py:count_orders", MUTATE_INPUT_COUNT_ORDERS.encode("utf-8"),
    )
    assert res_static_mut["status"] == "rejected"
    assert res_static_mut["reason"] == "input_mutated"
    assert res_static_mut["executed"] is False

    # 5. Out-of-scope / protected file change -> rejected before Docker
    res_oob = repo_verify.verify_candidate_change(
        ORDERS_SAMPLE, plan_dir, "test_counts.py:test_pipeline", FAST_COUNT_ORDERS.encode("utf-8"),
    )
    assert res_oob["status"] == "rejected"
    assert res_oob["reason"] == "out_of_scope_change"
    assert res_oob["executed"] is False

    # 6. Docker unavailable -> stops cleanly with inconclusive / runner_unavailable, zero host exec
    calls_unavail = _patch_repo_verify_docker(monkeypatch, doctor_ready=False)
    v_unavail = tmp_path / "v-unavail"
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--patch", str(p_valid), "--out", str(v_unavail)]) == 2
    rec_un = json.loads((v_unavail / "verify.json").read_text(encoding="utf-8"))
    assert rec_un["status"] == "inconclusive"
    assert rec_un["reason"] == "runner_unavailable"
    assert rec_un["executed"] is False
    assert calls_unavail["n"] == 0


# ---------- EV-10: Entry-Level Performance Review Report ----------

def _make_timing_evidence(
    snapshot_sha256: str,
    patch_sha256: str,
    *,
    mode: str,
) -> dict:
    from evolab.evaluator.paired import HEAD_TO_HEAD_PROTOCOL, head_to_head_order

    loads = list(repo_optimization.LOADS)  # ["function", "report", "sparse_queries", "repeated_queries"]
    cal_raw = []
    ret_raw = []
    for load in loads:
        for p in range(HEAD_TO_HEAD_PROTOCOL["pairs"]["calibration"]):
            if mode == "noisy":
                inc_ns = 80_000_000 if p % 2 == 0 else 25_000_000
                chl_ns = 40_000_000
            else:
                inc_ns = 40_000_000
                chl_ns = 40_000_000
            cal_raw.append({
                "load": load, "pair": p, "order": head_to_head_order(p),
                "incumbent_ns": inc_ns, "challenger_ns": chl_ns,
            })
    if mode != "noisy":
        for load in loads:
            for p in range(HEAD_TO_HEAD_PROTOCOL["pairs"]["retest"]):
                inc_ns = 60_000_000
                if mode == "recommend":
                    chl_ns = 20_000_000 if load in ("function", "report") else 35_000_000
                elif mode == "fast_fn_slow_entry":
                    chl_ns = 20_000_000 if load == "function" else (59_000_000 if load == "report" else 35_000_000)
                elif mode == "guard_regression":
                    chl_ns = 20_000_000 if load in ("function", "report") else (80_000_000 if load == "sparse_queries" else 35_000_000)
                else:
                    raise ValueError(mode)
                ret_raw.append({
                    "load": load, "pair": p, "order": head_to_head_order(p),
                    "incumbent_ns": inc_ns, "challenger_ns": chl_ns,
                })
    return {
        "schema": "repo-entry-timing-v1",
        "snapshot_sha256": snapshot_sha256,
        "patch_sha256": patch_sha256,
        "loads": loads,
        "memory": {
            "baseline_peak_bytes": 1_048_576,
            "trial_peak_bytes": 1_120_000,
        },
        "calibration_raw": cal_raw,
        "retest_raw": ret_raw if mode != "noisy" else None,
    }


def test_ev10_entry_review_decisions_xss_safe_html_and_tamper_replay(tmp_path, monkeypatch):
    plan_dir = _make_ev07_plan(tmp_path)
    p_valid = tmp_path / "p-valid"
    # Inject HTML chars in reason to test XSS escaping in report.html
    cand_file = tmp_path / "fast.py"
    cand_file.write_text(FAST_COUNT_ORDERS, encoding="utf-8", newline="\n")
    assert cli.main([
        "repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir),
        "--candidate", str(cand_file), "--reason", "频次表优化 <script>alert(1)</script>", "--out", str(p_valid),
    ]) == 0
    p_bundle = json.loads((p_valid / "patch_bundle.json").read_text(encoding="utf-8"))

    _patch_repo_verify_docker(monkeypatch, mode="pass")
    v_ok = tmp_path / "v-ok"
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--patch", str(p_valid), "--out", str(v_ok)]) == 0

    # 1. Reliable entry & guard speedup -> recommend_review, exports review.json/checksum.txt/patch.diff/report.md/report.html
    t_rec = tmp_path / "timing-rec.json"
    t_rec.write_text(json.dumps(_make_timing_evidence(
        p_bundle["snapshot_sha256"], digest(p_bundle), mode="recommend",
    )), encoding="utf-8")
    r_win = tmp_path / "review-win"
    assert cli.main([
        "repo", "entry-review", str(ORDERS_SAMPLE),
        "--patch", str(p_valid), "--verify-dir", str(v_ok),
        "--timing-evidence", str(t_rec), "--out", str(r_win),
    ]) == 0
    assert {p.name for p in r_win.iterdir()} == {"review.json", "checksum.txt", "patch.diff", "report.md", "report.html"}
    rev = json.loads((r_win / "review.json").read_text(encoding="utf-8"))
    assert rev["decision"] == "recommend_review"
    assert rev["reason"] == "reliable_entry_speedup"
    assert rev["auto_apply"] is False
    assert rev["order_audit"]["verified"] is True
    assert rev["memory"]["trial_peak_bytes"] == 1_120_000
    assert "evolab repo entry-review" in rev["replay_command"]

    md = (r_win / "report.md").read_text(encoding="utf-8")
    html = (r_win / "report.html").read_text(encoding="utf-8")
    assert "入口" in md and "保护负载" in md and "复查命令" in md
    assert "default-src 'none'" in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html

    # Offline --replay passes on untampered dir and rejects tampering
    r_replay = tmp_path / "review-win-replay"
    assert cli.main(["repo", "entry-review", str(ORDERS_SAMPLE), "--replay", str(r_win), "--out", str(r_replay)]) == 0

    tampered = deepcopy(rev)
    tampered["retest"]["raw"][0]["order"] = ["challenger", "incumbent"]
    t_dir = tmp_path / "review-tampered"
    t_dir.mkdir()
    for name in ("patch.diff", "report.md", "report.html"):
        (t_dir / name).write_bytes((r_win / name).read_bytes())
    (t_dir / "review.json").write_text(json.dumps(tampered), encoding="utf-8")
    (t_dir / "checksum.txt").write_text(digest(tampered) + "\n", encoding="ascii")
    assert cli.main(["repo", "entry-review", str(ORDERS_SAMPLE), "--replay", str(t_dir)]) == 2

    # 2. Fast function (3x) but NO entry speedup (report ~1.017x) -> keep_original / entry_speedup_insufficient
    t_entry = tmp_path / "timing-entry.json"
    t_entry.write_text(json.dumps(_make_timing_evidence(
        p_bundle["snapshot_sha256"], digest(p_bundle), mode="fast_fn_slow_entry",
    )), encoding="utf-8")
    r_entry = tmp_path / "review-slow-entry"
    assert cli.main([
        "repo", "entry-review", str(ORDERS_SAMPLE),
        "--patch", str(p_valid), "--verify-dir", str(v_ok),
        "--timing-evidence", str(t_entry), "--out", str(r_entry),
    ]) == 0
    rev_entry = json.loads((r_entry / "review.json").read_text(encoding="utf-8"))
    assert rev_entry["decision"] == "keep_original"
    assert rev_entry["reason"] == "entry_speedup_insufficient"

    # 3. Guard load regression (sparse_queries < 0.95x) -> keep_original / guard_regression
    t_guard = tmp_path / "timing-guard.json"
    t_guard.write_text(json.dumps(_make_timing_evidence(
        p_bundle["snapshot_sha256"], digest(p_bundle), mode="guard_regression",
    )), encoding="utf-8")
    r_guard = tmp_path / "review-guard"
    assert cli.main([
        "repo", "entry-review", str(ORDERS_SAMPLE),
        "--patch", str(p_valid), "--verify-dir", str(v_ok),
        "--timing-evidence", str(t_guard), "--out", str(r_guard),
    ]) == 0
    rev_guard = json.loads((r_guard / "review.json").read_text(encoding="utf-8"))
    assert rev_guard["decision"] == "keep_original"
    assert rev_guard["reason"] == "guard_regression"
    assert "sparse_queries" in rev_guard["failed_loads"]

    # 4. Noisy calibration -> inconclusive / calibration_noise_exceeded
    t_noise = tmp_path / "timing-noise.json"
    t_noise.write_text(json.dumps(_make_timing_evidence(
        p_bundle["snapshot_sha256"], digest(p_bundle), mode="noisy",
    )), encoding="utf-8")
    r_noise = tmp_path / "review-noise"
    assert cli.main([
        "repo", "entry-review", str(ORDERS_SAMPLE),
        "--patch", str(p_valid), "--verify-dir", str(v_ok),
        "--timing-evidence", str(t_noise), "--out", str(r_noise),
    ]) == 2
    rev_noise = json.loads((r_noise / "review.json").read_text(encoding="utf-8"))
    assert rev_noise["decision"] == "inconclusive"
    assert rev_noise["reason"] == "calibration_noise_exceeded"

    # 5. Rejected EV-09 candidate -> rejected immediately even if timing evidence is not supplied
    _patch_repo_verify_docker(monkeypatch, mode="all_zero")
    v_rej = tmp_path / "v-rej"
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--patch", str(p_valid), "--out", str(v_rej)]) == 1
    r_rej = tmp_path / "review-rej"
    assert cli.main([
        "repo", "entry-review", str(ORDERS_SAMPLE),
        "--patch", str(p_valid), "--verify-dir", str(v_rej), "--out", str(r_rej),
    ]) == 1
    rev_rej = json.loads((r_rej / "review.json").read_text(encoding="utf-8"))
    assert rev_rej["decision"] == "rejected"
    assert rev_rej["retest"] is None


def test_ev08_ev09_ev10_security_and_edge_cases(tmp_path, monkeypatch):
    from evolab import repo_verify
    from evolab.runner import docker

    plan_dir = _make_ev07_plan(tmp_path)

    # EV-08: reject unchanged body, multi-function sneak-in, missing reason, and tampered patch.diff
    unchanged = tmp_path / "same.py"
    unchanged.write_text(
        "def count_orders(items: list[int], queries: list[int]) -> list[int]:\n"
        "    return [sum(item == target for item in items) for target in queries]\n",
        encoding="utf-8",
    )
    assert cli.main([
        "repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir),
        "--candidate", str(unchanged), "--reason", "noop", "--out", str(tmp_path / "p-noop"),
    ]) == 2

    sneak = tmp_path / "sneak.py"
    sneak.write_text(FAST_COUNT_ORDERS + "\ndef extra():\n    return 1\n", encoding="utf-8")
    assert cli.main([
        "repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir),
        "--candidate", str(sneak), "--reason", "extra fn", "--out", str(tmp_path / "p-sneak"),
    ]) == 2

    cand = tmp_path / "fast.py"
    cand.write_text(FAST_COUNT_ORDERS, encoding="utf-8")
    assert cli.main([
        "repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir),
        "--candidate", str(cand), "--reason", "   ", "--out", str(tmp_path / "p-noreason"),
    ]) == 2

    p_ok = tmp_path / "p-ok"
    assert cli.main(["repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir), "--rule", "--out", str(p_ok)]) == 0
    (p_ok / "patch.diff").write_text("--- tampered\n", encoding="utf-8")
    assert cli.main(["repo", "patch", str(ORDERS_SAMPLE), "--verify", str(p_ok)]) == 2

    # EV-09: static subscript write mutation & cleanup failure & tampered verify.json
    sub_mut = (
        "def count_orders(items: list[int], queries: list[int]) -> list[int]:\n"
        "    items[0] = 0\n"
        "    return [0 for _ in queries]\n"
    )
    r_sub = repo_verify.verify_candidate_change(
        ORDERS_SAMPLE, plan_dir, "inventory_counts.py:count_orders", sub_mut.encode("utf-8"),
    )
    assert r_sub["status"] == "rejected" and r_sub["reason"] == "input_mutated"

    p_ok2 = tmp_path / "p-ok2"
    assert cli.main(["repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir), "--rule", "--out", str(p_ok2)]) == 0
    _patch_repo_verify_docker(monkeypatch, mode="cleanup_failed")
    v_clean = tmp_path / "v-clean"
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--patch", str(p_ok2), "--out", str(v_clean)]) == 2
    rec_c = json.loads((v_clean / "verify.json").read_text(encoding="utf-8"))
    assert rec_c["status"] == "inconclusive" and rec_c["reason"] == "cleanup_unverified"
    assert rec_c["cleanup_verified"] is False

    # Forge verify.json status from inconclusive -> verified with matching checksum -> caught by --verify
    forged_v = deepcopy(rec_c)
    forged_v["status"] = "verified"
    (v_clean / "verify.json").write_text(json.dumps(forged_v), encoding="utf-8")
    (v_clean / "checksum.txt").write_text(digest(forged_v) + "\n", encoding="ascii")
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--verify", str(v_clean)]) == 2

    # EV-10: report.html tampering rejected by --replay; --live returns runner_unavailable cleanly
    _patch_repo_verify_docker(monkeypatch, mode="pass")
    v_good = tmp_path / "v-good"
    assert cli.main(["repo", "verify", str(ORDERS_SAMPLE), "--patch", str(p_ok2), "--out", str(v_good)]) == 0
    pb = json.loads((p_ok2 / "patch_bundle.json").read_text(encoding="utf-8"))
    tf = tmp_path / "t-good.json"
    tf.write_text(json.dumps(_make_timing_evidence(pb["snapshot_sha256"], digest(pb), mode="recommend")), encoding="utf-8")
    r_good = tmp_path / "r-good"
    assert cli.main([
        "repo", "entry-review", str(ORDERS_SAMPLE),
        "--patch", str(p_ok2), "--verify-dir", str(v_good), "--timing-evidence", str(tf), "--out", str(r_good),
    ]) == 0
    html_text = (r_good / "report.html").read_text(encoding="utf-8")
    assert "http://" not in html_text and "https://" not in html_text and "<script" not in html_text
    (r_good / "report.html").write_text(html_text + "<!-- tampered -->", encoding="utf-8")
    assert cli.main(["repo", "entry-review", str(ORDERS_SAMPLE), "--replay", str(r_good)]) == 2

    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda self: {"status": "runner_unavailable", "error": "down"})
    r_live_unavail = tmp_path / "r-live-unavail"
    assert cli.main([
        "repo", "entry-review", str(ORDERS_SAMPLE),
        "--patch", str(p_ok2), "--verify-dir", str(v_good), "--live", "--out", str(r_live_unavail),
    ]) == 2
    assert json.loads((r_live_unavail / "review.json").read_text(encoding="utf-8"))["reason"] == "runner_unavailable"



@pytest.mark.parametrize("defect", ["unbound", "phase", "cleanup", "missing_receipt"])
def test_verified_requires_bound_ordered_clean_receipts(tmp_path, monkeypatch, defect):
    from evolab import repo_verify
    _patch_repo_verify_docker(monkeypatch)
    patch = tmp_path / "patch"
    assert cli.main(["repo", "patch", str(ORDERS_SAMPLE), "--plan", str(_make_ev07_plan(tmp_path)),
                     "--rule", "--out", str(patch)]) == 0
    rec = repo_verify.run_verification(ORDERS_SAMPLE, patch)
    if defect == "unbound":
        del rec["patch_sha256"]
    elif defect == "phase":
        rec["phases"].reverse()
    elif defect == "cleanup":
        rec["container_receipts"][0]["cleanup_verified"] = False
    else:
        rec["container_receipts"] = []
    repo_verify.save_verification(rec, tmp_path / "verify", ORDERS_SAMPLE)
    with pytest.raises(ValueError):
        repo_verify.verify_verification_bundle(tmp_path / "verify", ORDERS_SAMPLE)


def test_live_review_collects_and_replays_verified_sessions(tmp_path, monkeypatch):
    from evolab import repo_review, repo_verify
    _patch_repo_verify_docker(monkeypatch)
    patch = tmp_path / "patch"
    assert cli.main(["repo", "patch", str(ORDERS_SAMPLE), "--plan", str(_make_ev07_plan(tmp_path)),
                     "--rule", "--out", str(patch)]) == 0
    ver = repo_verify.run_verification(ORDERS_SAMPLE, patch)
    repo_verify.save_verification(ver, tmp_path / "verify", ORDERS_SAMPLE)
    from contextlib import contextmanager
    sessions = []

    @contextmanager
    def attached(job, name, *args, repository_receipt):
        sessions.append(job)
        repository_receipt.update(instance=f"{len(sessions):064x}", clean_exit=True, removed=True)
        ns = 30_000_000 if len(sessions) == 4 else 60_000_000

        class Client:
            def request(self, message):
                return [repo_optimization._oracle(message["load"])] * message["repeats"], ns
        yield Client()

    monkeypatch.setattr(repo_optimization.session, "_attached", attached)
    rec, diff = repo_review.build_entry_review(ORDERS_SAMPLE, patch, tmp_path / "verify", live=True)
    assert rec["decision"] == "recommend_review" and rec["timing_origin"] == "live_docker"
    assert len(sessions) == 4 and sessions[0] == sessions[1] == sessions[2] != sessions[3]
    repo_review.save_review(rec, diff, tmp_path / "review", ORDERS_SAMPLE)
    repo_review.replay_review(tmp_path / "review", ORDERS_SAMPLE)
    rec["sessions"][0]["sides"]["test"]["removed"] = False
    repo_review.save_review(rec, diff, tmp_path / "tampered", ORDERS_SAMPLE)
    with pytest.raises(ValueError):
        repo_review.replay_review(tmp_path / "tampered", ORDERS_SAMPLE)



def test_manual_replacement_cannot_claim_rule_origin(tmp_path):
    from evolab import repo_patch
    plan = _make_ev07_plan(tmp_path)
    with pytest.raises(ValueError):
        repo_patch.build_constrained_patch(ORDERS_SAMPLE, plan, origin="rule",
                                           replacement=ALL_ZERO_COUNT_ORDERS.encode())


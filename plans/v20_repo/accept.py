"""Independent black-box CLI acceptance harness for V2.0 (EV-08, EV-09, EV-10).

Executes real `python -m evolab repo ...` subprocesses over plans/repo-sample
without touching the source snapshot, and writes all artifacts into runs/ev08-10/acceptance.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
ORDERS_SAMPLE = REPO_ROOT / "plans" / "repo-sample"
PYTHON = sys.executable


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PYTHON, "-m", "evolab", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _timing_payload(snapshot_sha256: str, patch_sha256: str, *, mode: str) -> dict:
    from evolab import repo_optimization
    from evolab.evaluator.paired import HEAD_TO_HEAD_PROTOCOL, head_to_head_order

    loads = list(repo_optimization.LOADS)
    cal_raw = []
    ret_raw = []
    for load in loads:
        for p in range(HEAD_TO_HEAD_PROTOCOL["pairs"]["calibration"]):
            inc_ns = (80_000_000 if p % 2 == 0 else 25_000_000) if mode == "noisy" else 40_000_000
            cal_raw.append({
                "load": load, "pair": p, "order": head_to_head_order(p),
                "incumbent_ns": inc_ns, "challenger_ns": 40_000_000,
            })
    if mode != "noisy":
        for load in loads:
            for p in range(HEAD_TO_HEAD_PROTOCOL["pairs"]["retest"]):
                inc_ns = 60_000_000
                if mode == "recommend":
                    chl_ns = 20_000_000 if load in ("function", "report") else 36_000_000
                elif mode == "fast_fn_slow_entry":
                    chl_ns = 20_000_000 if load == "function" else (59_000_000 if load == "report" else 36_000_000)
                elif mode == "guard_regression":
                    chl_ns = 20_000_000 if load in ("function", "report") else (80_000_000 if load == "sparse_queries" else 36_000_000)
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
        "memory": {"baseline_peak_bytes": 1_048_576, "trial_peak_bytes": 1_120_000},
        "calibration_raw": cal_raw,
        "retest_raw": ret_raw if mode != "noisy" else None,
    }


def _seed_verify_bundle(out_dir: Path, snapshot_sha: str, patch_sha: str, *, status: str, reason: str | None = None, counterexample: dict | None = None):
    from evolab import repo_verify

    phases = [
        {"side": "baseline", "action": "tests", "passed": True, "reason": None},
        {"side": "baseline", "action": "contract", "passed": True, "reason": None},
        {"side": "trial", "action": "contract", "passed": status == "verified", "reason": None if status == "verified" else reason},
    ]
    if status == "verified":
        phases.extend([
            {"side": "trial", "action": "tests", "passed": True, "reason": None},
            {"side": "trial", "action": "workload", "passed": True, "reason": None},
        ])
    rec = {
        "schema": repo_verify.VERIFY_SCHEMA,
        "snapshot_sha256": snapshot_sha,
        "patch_sha256": patch_sha,
        "target": "inventory_counts.py:count_orders",
        "status": status,
        "reason": reason,
        "executed": True,
        "host_fallback_executed": False,
        "cleanup_verified": True,
        "snapshot_unchanged": True,
        "phases": phases,
        "counterexample": counterexample,
        "origin": "synthetic_fixture",
        "container_receipts": [
            dict(side=p["side"], action=p["action"], container=f"fixture-{i}",
                 transport="ok", returncode=0, cleanup_verified=True)
            for i, p in enumerate(phases)
        ],
        "verify_command": "python -m evolab repo verify <snapshot> --verify <verify_dir>",
    }
    repo_verify.save_verification(rec, out_dir, ORDERS_SAMPLE)


def run_acceptance(out_root: Path) -> dict:
    if out_root.exists():
        raise ValueError(f"acceptance directory already exists: {out_root}")
    out_root.mkdir(parents=True, exist_ok=False)

    from evolab import repo_verify, repository
    from evolab.contracts import digest

    before_snap = repository.inspect(ORDERS_SAMPLE)
    checks = []

    def check(name: str, ok: bool, detail: str):
        checks.append({"name": name, "passed": bool(ok), "detail": detail})
        if not ok:
            raise AssertionError(f"Acceptance check failed [{name}]: {detail}")

    # Prerequisite EV-06 scope & EV-07 plan via CLI
    scope_dir = out_root / "01-ev06-scope"
    p_sc = _run_cli(["repo", "scope", str(ORDERS_SAMPLE), "--out", str(scope_dir)])
    scope = json.loads((scope_dir / "scope.json").read_text(encoding="utf-8"))
    check("prereq_ev06_scope", p_sc.returncode == 0, f"rc={p_sc.returncode}")

    prof_path = out_root / "orders-profile.json"
    prof_path.write_text(json.dumps({
        "schema": "repo-diagnostic-profile-v1",
        "snapshot_sha256": scope["manifest_sha256"],
        "entry": "report_workload.py:render_report",
        "timing_phase": "diagnostic_only",
        "total_entry_ns": 145_000_000,
        "peak_memory_bytes": 1_048_576,
        "rows": [
            {"target": "inventory_counts.py:count_orders", "calls": 1, "cumulative_ns": 138_713_502, "own_ns": 138_200_000, "peak_memory_bytes": 524_288},
            {"target": "inventory_counts.py:append_log", "calls": 0, "cumulative_ns": 0, "own_ns": 0, "peak_memory_bytes": 0},
        ],
    }, indent=2) + "\n", encoding="utf-8")
    plan_dir = out_root / "02-ev07-plan"
    p_pl = _run_cli(["repo", "plan", str(ORDERS_SAMPLE), "--profile-evidence", str(prof_path), "--out", str(plan_dir)])
    check("prereq_ev07_plan", p_pl.returncode == 0, f"rc={p_pl.returncode}")

    # ---------- EV-08 Black-Box CLI Checks ----------
    patch_rule = out_root / "03-ev08-patch-rule"
    p_pr = _run_cli(["repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir), "--rule", "--out", str(patch_rule)])
    bundle = json.loads((patch_rule / "patch_bundle.json").read_text(encoding="utf-8"))
    check(
        "ev08_rule_patch_cli",
        p_pr.returncode == 0 and bundle["origin"] == "rule" and bundle["rollback"]["reversible"] and bundle["snapshot_unchanged"],
        f"rc={p_pr.returncode}, target={bundle['target']}",
    )

    p_pv = _run_cli(["repo", "patch", str(ORDERS_SAMPLE), "--verify", str(patch_rule)])
    check("ev08_patch_verify_cli", p_pv.returncode == 0, f"rc={p_pv.returncode}")

    # Out-of-scope protected test edit rejected via CLI
    p_oob = _run_cli([
        "repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir),
        "--rule", "--target", "test_counts.py:test_pipeline", "--out", str(out_root / "03-ev08-oob"),
    ])
    check("ev08_protected_test_rejected", p_oob.returncode == 2, f"rc={p_oob.returncode}, stderr={p_oob.stderr.strip()}")

    # Replay origin honesty
    rep_file = out_root / "orders.replay.json"
    rep_file.write_text(json.dumps({
        "version": 1, "task": "inventory_counts.py:count_orders",
        "responses": [{"source": (patch_rule / "replacement.txt").read_text(encoding="utf-8")}],
    }), encoding="utf-8")
    patch_rep = out_root / "03-ev08-patch-replay"
    p_rep = _run_cli([
        "repo", "patch", str(ORDERS_SAMPLE), "--plan", str(plan_dir),
        "--replay", str(rep_file), "--reason", "离线回放频次表优化", "--out", str(patch_rep),
    ])
    rep_b = json.loads((patch_rep / "patch_bundle.json").read_text(encoding="utf-8"))
    check("ev08_replay_origin_honest", p_rep.returncode == 0 and rep_b["origin"] == "replay", f"rc={p_rep.returncode}")

    # ---------- EV-09 Black-Box CLI & Boundary Checks ----------
    # Live CLI isolation guard (stops cleanly on runner_unavailable in sandbox OR runs in real Docker)
    v_live = out_root / "04-ev09-verify-live"
    p_vl = _run_cli(["repo", "verify", str(ORDERS_SAMPLE), "--patch", str(patch_rule), "--out", str(v_live)])
    v_live_rec = json.loads((v_live / "verify.json").read_text(encoding="utf-8"))
    check(
        "ev09_live_isolation_guard",
        p_vl.returncode in (0, 2) and v_live_rec["host_fallback_executed"] is False and v_live_rec["snapshot_unchanged"] is True,
        f"rc={p_vl.returncode}, status={v_live_rec['status']}, reason={v_live_rec['reason']}",
    )

    # Static pre-flight boundary checks for input mutation & out-of-scope edits
    mut_res = repo_verify.verify_candidate_change(
        ORDERS_SAMPLE, plan_dir, "inventory_counts.py:count_orders",
        b"def count_orders(items: list[int], queries: list[int]) -> list[int]:\n    items.sort()\n    return [0 for _ in queries]\n",
    )
    oob_res = repo_verify.verify_candidate_change(
        ORDERS_SAMPLE, plan_dir, "inventory_counts.py:append_log",
        (patch_rule / "replacement.txt").read_bytes(),
    )
    check(
        "ev09_static_mutation_and_oob_rejected",
        mut_res["reason"] == "input_mutated" and oob_res["reason"] == "out_of_scope_change" and not mut_res["executed"],
        f"mut={mut_res['reason']}, oob={oob_res['reason']}",
    )

    # ---------- EV-10 Black-Box Entry Review CLI Checks ----------
    patch_sha = digest(bundle)
    v_verified = out_root / "04-ev09-seed-verified"
    _seed_verify_bundle(v_verified, bundle["snapshot_sha256"], patch_sha, status="verified")
    p_vv = _run_cli(["repo", "verify", str(ORDERS_SAMPLE), "--verify", str(v_verified)])
    check("ev09_verify_bundle_cli", p_vv.returncode == 0, f"rc={p_vv.returncode}")

    # 1-4. Entry review cases: recommend_review, entry_speedup_insufficient, guard_regression, noisy calibration
    for mode, exp_dec, exp_reason, exp_rc in (
        ("recommend", "recommend_review", "reliable_entry_speedup", 0),
        ("fast_fn_slow_entry", "keep_original", "entry_speedup_insufficient", 0),
        ("guard_regression", "keep_original", "guard_regression", 0),
        ("noisy", "inconclusive", "calibration_noise_exceeded", 2),
    ):
        tf = out_root / f"timing-{mode}.json"
        tf.write_text(json.dumps(_timing_payload(bundle["snapshot_sha256"], patch_sha, mode=mode)), encoding="utf-8")
        r_dir = out_root / f"05-ev10-review-{mode}"
        proc = _run_cli([
            "repo", "entry-review", str(ORDERS_SAMPLE),
            "--patch", str(patch_rule), "--verify-dir", str(v_verified),
            "--timing-evidence", str(tf), "--out", str(r_dir),
        ])
        rev = json.loads((r_dir / "review.json").read_text(encoding="utf-8"))
        html = (r_dir / "report.html").read_text(encoding="utf-8")
        ok = (
            proc.returncode == exp_rc
            and rev["decision"] == exp_dec
            and rev["reason"] == exp_reason
            and "default-src 'none'" in html
            and "http://" not in html and "https://" not in html
        )
        check(f"ev10_review_{mode}", ok, f"rc={proc.returncode}, decision={rev['decision']}, reason={rev['reason']}")

    # 5. Rejected all-zero candidate -> rejected immediately without timing
    v_rej = out_root / "04-ev09-seed-allzero"
    _seed_verify_bundle(
        v_rej, bundle["snapshot_sha256"], patch_sha, status="rejected", reason="oracle_mismatch",
        counterexample={"case_index": 2, "failure_kind": "all_zero", "expected": [1, 0, 2, 2], "actual": [0, 0, 0, 0]},
    )
    r_rej = out_root / "05-ev10-review-rejected"
    p_rj = _run_cli([
        "repo", "entry-review", str(ORDERS_SAMPLE),
        "--patch", str(patch_rule), "--verify-dir", str(v_rej), "--out", str(r_rej),
    ])
    rev_rj = json.loads((r_rej / "review.json").read_text(encoding="utf-8"))
    check("ev10_review_rejected_fast_wrong", p_rj.returncode == 1 and rev_rj["decision"] == "rejected" and rev_rj["retest"] is None, f"rc={p_rj.returncode}")

    # 6. Offline replay & tamper rejection on recommend_review bundle
    win_dir = out_root / "05-ev10-review-recommend"
    rep_out = out_root / "05-ev10-replay-recommend"
    p_rp = _run_cli(["repo", "entry-review", str(ORDERS_SAMPLE), "--replay", str(win_dir), "--out", str(rep_out)])
    check("ev10_replay_verified", p_rp.returncode == 0, f"rc={p_rp.returncode}")

    tamp_dir = out_root / "05-ev10-tampered"
    tamp_dir.mkdir()
    for name in ("patch.diff", "report.md", "report.html"):
        (tamp_dir / name).write_bytes((win_dir / name).read_bytes())
    raw_rev = json.loads((win_dir / "review.json").read_text(encoding="utf-8"))
    raw_rev["retest"]["raw"][0]["order"] = ["challenger", "incumbent"]
    (tamp_dir / "review.json").write_text(json.dumps(raw_rev), encoding="utf-8")
    (tamp_dir / "checksum.txt").write_text(digest(raw_rev) + "\n", encoding="ascii")
    p_tp = _run_cli(["repo", "entry-review", str(ORDERS_SAMPLE), "--replay", str(tamp_dir)])
    check("ev10_tamper_rejected", p_tp.returncode == 2, f"rc={p_tp.returncode}, stderr={p_tp.stderr.strip()}")

    # Source snapshot 100% untouched
    after_snap = repository.inspect(ORDERS_SAMPLE)
    check("source_snapshot_untouched", before_snap == after_snap, "orders manifest digest unchanged")

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_checks": len(checks),
        "passed_checks": sum(1 for c in checks if c["passed"]),
        "live_verify_status": v_live_rec["status"],
        "live_verify_reason": v_live_rec["reason"],
        "checks": checks,
    }
    (out_root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO_ROOT / "runs" / "ev08-10" / "acceptance"
    res = run_acceptance(dest)
    print(json.dumps({"passed": res["passed_checks"], "total": res["total_checks"],
                      "live_verify_status": res["live_verify_status"],
                      "live_verify_reason": res["live_verify_reason"]}, ensure_ascii=False))

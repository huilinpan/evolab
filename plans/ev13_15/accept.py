"""Independent black-box CLI acceptance harness for EV-13, EV-14, and EV-15."""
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


def _perf_evidence(project: str, *, mode: str) -> dict:
    from evolab.evaluator.paired import HEAD_TO_HEAD_PROTOCOL, head_to_head_order

    loads = ["function", "report", "sparse_queries", "repeated_queries"]
    cal_raw, ret_raw = [], []
    for load in loads:
        for p in range(HEAD_TO_HEAD_PROTOCOL["pairs"]["calibration"]):
            inc_ns = (80_000_000 if p % 2 == 0 else 25_000_000) if mode == "cal_noise" else 40_000_000
            cal_raw.append({"load": load, "pair": p, "order": head_to_head_order(p), "incumbent_ns": inc_ns, "challenger_ns": 40_000_000})
    if mode != "cal_noise":
        for load in loads:
            for p in range(HEAD_TO_HEAD_PROTOCOL["pairs"]["retest"]):
                inc_ns = 50_000_000
                if mode == "pass":
                    chl_ns = 49_000_000
                elif mode == "retest_noise":
                    chl_ns = 25_000_000 if p % 2 == 0 else 95_000_000
                elif mode == "regression":
                    chl_ns = 75_000_000 if load in ("report", "function") else 50_000_000
                else:
                    raise ValueError(mode)
                ret_raw.append({"load": load, "pair": p, "order": head_to_head_order(p), "incumbent_ns": inc_ns, "challenger_ns": chl_ns})
    return {
        "schema": "evolab-ci-perf-evidence-v1",
        "project": project,
        "baseline_ref": "6596427",
        "suspect_change": "cand-ev15",
        "exclusive_host": True,
        "loads": loads,
        "calibration_raw": cal_raw,
        "retest_raw": ret_raw if mode != "cal_noise" else None,
    }


def run_acceptance(out_root: Path) -> dict:
    if out_root.exists():
        raise ValueError(f"acceptance directory already exists: {out_root}")
    out_root.mkdir(parents=True, exist_ok=False)

    from evolab.contracts import digest

    checks = []

    def check(name: str, ok: bool, detail: str):
        checks.append({"name": name, "passed": bool(ok), "detail": detail})
        if not ok:
            raise AssertionError(f"Acceptance check failed [{name}]: {detail}")

    # ---------- EV-13 ----------
    ev13_dir = out_root / "ev13-memory"
    p13 = _run_cli(["memory-exp", "--out", str(ev13_dir)])
    r13 = json.loads((ev13_dir / "experiment.json").read_text(encoding="utf-8"))
    check(
        "ev13_ablation_and_anti_leakage",
        p13.returncode == 0
        and r13["leakage_audit"]["leakage_verified"] is True
        and r13["leakage_audit"]["max_memory_bytes_observed"] <= 2048
        and len(r13["misleading_card_regressions"]) >= 1,
        f"rc={p13.returncode}, bytes={r13['leakage_audit']['max_memory_bytes_observed']}, regs={len(r13['misleading_card_regressions'])}",
    )
    p13_rep = _run_cli(["memory-exp", "--replay", str(ev13_dir), "--out", str(out_root / "ev13-replay")])
    check("ev13_replay_verified", p13_rep.returncode == 0, f"rc={p13_rep.returncode}")

    # ---------- EV-14 ----------
    ev14_dir = out_root / "ev14-multiagent"
    p14 = _run_cli(["multiagent", "--out", str(ev14_dir)])
    r14 = json.loads((ev14_dir / "study.json").read_text(encoding="utf-8"))
    check(
        "ev14_multiagent_invariants",
        p14.returncode == 0
        and r14["invariants"]["budget_overspend_count"] == 0
        and r14["invariants"]["order_permutation_invariant"] is True
        and r14["invariants"]["retest_exclusive_verified"] is True
        and r14["invariants"]["late_reply_nodes_created"] == 0
        and all(a["requests_used"] <= 6 for a in r14["arms"].values()),
        f"rc={p14.returncode}, invariants={r14['invariants']}",
    )
    p14_rep = _run_cli(["multiagent", "--replay", str(ev14_dir), "--out", str(out_root / "ev14-replay")])
    check("ev14_replay_verified", p14_rep.returncode == 0, f"rc={p14_rep.returncode}")

    # ---------- EV-15 ----------
    ev15_chk = out_root / "ev15-ordinary-ci"
    p15c = _run_cli([
        "ci-gate", "check", "--orders", str(ORDERS_SAMPLE),
        "--check-report", str(ev13_dir), "--check-report", str(ev14_dir),
        "--out", str(ev15_chk),
    ])
    r15c = json.loads((ev15_chk / "ci_check.json").read_text(encoding="utf-8"))
    check(
        "ev15_ordinary_ci_orders_and_roman",
        p15c.returncode == 0
        and r15c["formal_timing_executed"] is False
        and r15c["projects"]["orders"]["verified"] is True
        and r15c["projects"]["roman-5.1"]["oracle_verified"] is True
        and r15c["projects"]["roman-5.1"]["rule_patch_verified"] is True,
        f"rc={p15c.returncode}, status={r15c['status']}",
    )

    for mode, exp_rc, exp_status, exp_reg in (
        ("cal_noise", 2, "inconclusive_noise", False),
        ("retest_noise", 2, "inconclusive_noise", False),
        ("regression", 1, "regression_confirmed", True),
        ("pass", 0, "pass", False),
    ):
        ef = out_root / f"ev15-evidence-{mode}.json"
        ef.write_text(json.dumps(_perf_evidence("roman-5.1", mode=mode)), encoding="utf-8")
        od = out_root / f"ev15-perf-{mode}"
        pr = _run_cli(["ci-gate", "perf-check", "--evidence", str(ef), "--out", str(od)])
        rec = json.loads((od / "perf_gate.json").read_text(encoding="utf-8"))
        check(
            f"ev15_perf_{mode}",
            pr.returncode == exp_rc and rec["status"] == exp_status and rec["regression_detected"] is exp_reg,
            f"rc={pr.returncode}, status={rec['status']}, reg={rec['regression_detected']}",
        )

    p15_rep = _run_cli(["ci-gate", "perf-check", "--replay", str(out_root / "ev15-perf-pass"), "--out", str(out_root / "ev15-perf-replay")])
    check("ev15_perf_replay_verified", p15_rep.returncode == 0, f"rc={p15_rep.returncode}")

    # Tampered perf gate rejected
    tamp_dir = out_root / "ev15-tampered"
    tamp_dir.mkdir()
    raw_p = json.loads((out_root / "ev15-perf-regression" / "perf_gate.json").read_text(encoding="utf-8"))
    raw_p["status"] = "pass"
    raw_p["regression_detected"] = False
    (tamp_dir / "perf_gate.json").write_text(json.dumps(raw_p), encoding="utf-8")
    (tamp_dir / "checksum.txt").write_text(digest(raw_p) + "\n", encoding="ascii")
    p15_tp = _run_cli(["ci-gate", "perf-check", "--replay", str(tamp_dir), "--out", str(out_root / "ev15-tamp-out")])
    check("ev15_perf_tamper_rejected", p15_tp.returncode == 2, f"rc={p15_tp.returncode}")

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_checks": len(checks),
        "passed_checks": sum(1 for c in checks if c["passed"]),
        "checks": checks,
    }
    (out_root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO_ROOT / "runs" / "ev13-15" / "acceptance"
    res = run_acceptance(dest)
    print(json.dumps({"passed": res["passed_checks"], "total": res["total_checks"]}, ensure_ascii=False))

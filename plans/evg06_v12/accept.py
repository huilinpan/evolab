"""Independent black-box CLI acceptance harness for EV-G06, EV-06, and EV-07.

Runs real `python -m evolab` subprocesses and writes all evidence into an
explicit output directory (default: runs/evg06-ev07/acceptance).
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


def _synth_opt_archive(folder: Path, spec, inc_src: str, chl_src: str, *, mode: str):
    """Build a canonical EV-G06 archive with verifiable raw pairs for black-box replay checks."""
    from evolab.contracts import digest
    from evolab.evaluator.paired import decide_head_to_head, head_to_head_order, head_to_head_statistics
    from evolab.generation import acceptance, optimize
    from evolab.runner.docker import COLLAPSE_WORKER, IMAGE, OPTIONS, RANKING_WORKER
    from evolab.generation.spec import RankingSpec

    plan = acceptance.make_plan(spec)
    loads_map, profiles = optimize.build_workloads(spec)
    load_names = list(loads_map)
    proto = dict(optimize.GEN_OPT_PROTOCOL)
    worker = RANKING_WORKER if isinstance(spec, RankingSpec) else COLLAPSE_WORKER

    def make_raw(phase: str, fn):
        rows = []
        for load in load_names:
            for p in range(proto["pairs"][phase]):
                inc_ns, chl_ns = fn(load, p)
                rows.append({
                    "load": load, "pair": p, "order": head_to_head_order(p),
                    "incumbent_ns": inc_ns, "challenger_ns": chl_ns,
                })
        return rows

    record = {
        "schema": optimize.SCHEMA_VERSION,
        "id": f"accept-{mode}",
        "task": spec.entry,
        "spec": spec.model_dump(mode="json"),
        "spec_sha256": plan.spec_sha256,
        "oracle_version": plan.oracle_version,
        "holdout_version": plan.holdout_version,
        "protocol": proto,
        "load_names": load_names,
        "workload_profiles": profiles,
        "inputs": {k: digest([c.model_dump(mode="json") for c in v]) for k, v in loads_map.items()},
        "worker": digest(worker),
        "image": IMAGE,
        "options": OPTIONS,
        "generation_cost": {
            "source_command": "repair",
            "origin": "rule_codegen",
            "model_requests": 0,
            "replays": 0,
            "repair_rounds": 1,
            "generation_elapsed_ms": 380,
            "spec_sha256": plan.spec_sha256,
            "oracle_version": plan.oracle_version,
            "holdout_version": plan.holdout_version,
        },
        "incumbent": {"id": "incumbent", "sha256": digest(inc_src)},
        "challenger": {"id": "rule-opt", "sha256": digest(chl_src), "origin": "rule_optimize"},
        "identical_source": inc_src == chl_src,
        "correctness": {
            "incumbent": {"status": "verified", "deliverable": True},
            "challenger": {"status": "wrong_answer" if mode == "rejected" else "verified", "deliverable": mode != "rejected"},
        },
        "challenger_counterexample": (
            {"id": "A", "status": "wrong_answer", "first_difference": 0} if mode == "rejected" else None
        ),
        "pilots": {k: 20_000_000 for k in load_names},
        "calibration": None,
        "retest": None,
        "order_audit": None,
        "summary": None,
    }

    if mode == "rejected":
        record["summary"] = {
            "decision": "challenger_rejected", "winner": "incumbent",
            "reason": "challenger_gate_rejected", "failed_loads": [], "gate_status": "wrong_answer",
        }
    else:
        if mode == "noisy":
            cal_raw = make_raw("calibration", lambda l, p: (80_000_000 if p % 2 == 0 else 25_000_000, 40_000_000))
        else:
            cal_raw = make_raw("calibration", lambda l, p: (40_000_000, 40_000_000))
        cal_stats = head_to_head_statistics(cal_raw, "calibration", loads=load_names, protocol=proto)
        record["calibration"] = {"state": "complete", "sessions": ["s1", "s2"], "cleanup_verified": [True, True],
                                 "samples": [], "raw": cal_raw, "warmups": {}, "stats": cal_stats}
        if mode == "noisy":
            record["order_audit"] = cal_stats["order_audit"]
            record["summary"] = decide_head_to_head(cal_stats, None, identical=False, protocol=proto)
        else:
            if mode == "wins":
                ret_raw = make_raw("retest", lambda l, p: (40_000_000, 36_000_000 if l == "small_guard" else 24_000_000))
            elif mode == "small_reg":
                ret_raw = make_raw("retest", lambda l, p: (40_000_000, 52_000_000 if l == "small_guard" else 20_000_000))
            else:
                raise ValueError(mode)
            ret_stats = head_to_head_statistics(ret_raw, "retest", loads=load_names, protocol=proto)
            record["retest"] = {"state": "complete", "sessions": ["s3", "s4"], "cleanup_verified": [True, True],
                                "samples": [], "raw": ret_raw, "warmups": {}, "stats": ret_stats}
            record["order_audit"] = ret_stats["order_audit"]
            dec = optimize._refine_decision(decide_head_to_head(cal_stats, ret_stats, identical=False, protocol=proto), proto)
            dec.update(G=ret_stats["G"], worst=ret_stats["worst"], interval=ret_stats["interval"])
            record["summary"] = dec

    from evolab.evaluator.paired import head_to_head_order, paired_trace
    record["origin"] = "synthetic_fixture"
    for phase in ("calibration", "retest"):
        series = record[phase]
        if series:
            series["warmups"] = {
                name: [dict(order=head_to_head_order(i), incumbent_ns=20_000_000, challenger_ns=20_000_000)
                       for i in range(record["protocol"]["warmups"])] for name in record["pilots"]
            }
            series["samples"] = paired_trace(phase, list(record["pilots"]), record["protocol"],
                                             record["pilots"], series["warmups"], series["raw"])
    for side, gate in record["correctness"].items():
        if gate["deliverable"]:
            gate["executions"] = [dict(phase=phase, cleanup_verified=True, returncode=0, transport="ok",
                                      container=f"fixture-{side}-{phase}") for phase in ("development", "holdout")]
            for key, cases in (("public_summary", plan.public), ("properties", plan.properties), ("holdout", plan.holdout)):
                gate[key] = dict(status="passed", passed=len(cases), total=len(cases))
    optimize.save(record, inc_src, chl_src, folder)
    return record


def run_acceptance(out_root: Path) -> dict:
    if out_root.exists():
        raise ValueError(f"acceptance directory already exists: {out_root}")
    out_root.mkdir(parents=True, exist_ok=False)

    from evolab import repository
    from evolab.contracts import digest
    from evolab.generation import acceptance, codegen, optimize, report as gen_report
    from evolab.generation.imports import exported_spec
    from evolab.generation.spec import CollapseSpec, RankingSpec

    checks = []

    def check(name: str, ok: bool, detail: str):
        checks.append({"name": name, "passed": bool(ok), "detail": detail})
        if not ok:
            raise AssertionError(f"Acceptance check failed [{name}]: {detail}")

    # ---------- EV-G06 Black-Box CLI Checks ----------
    spec = RankingSpec(metric="net", k=2)
    inc_src = codegen.generate(spec)
    chl_src = optimize.rule_optimize(spec)

    # 1-4. Replay archives: wins, small_input_regression, noisy, rejected
    for mode, expected_decision, expected_reason in (
        ("wins", "challenger_wins", "reliable_speedup"),
        ("small_reg", "keep_incumbent", "small_input_regression"),
        ("noisy", "inconclusive", "calibration_noise_exceeded"),
        ("rejected", "challenger_rejected", "challenger_gate_rejected"),
    ):
        src_dir = out_root / f"evg06-seed-{mode}"
        _synth_opt_archive(src_dir, spec, inc_src, chl_src, mode=mode)
        rep_dir = out_root / f"evg06-replay-{mode}"
        proc = _run_cli(["optimize", "--replay-archive", str(src_dir), "--out", str(rep_dir)])
        rec = json.loads((rep_dir / "optimize.json").read_text(encoding="utf-8")) if proc.returncode == 0 else {}
        sel = (rep_dir / "selected.py").read_text(encoding="utf-8") if (rep_dir / "selected.py").is_file() else ""
        expected_sel = chl_src if mode == "wins" else inc_src
        ok = (
            proc.returncode == 0
            and rec.get("summary", {}).get("decision") == expected_decision
            and rec.get("summary", {}).get("reason") == expected_reason
            and sel == expected_sel
        )
        check(f"evg06_replay_{mode}", ok, f"rc={proc.returncode}, summary={rec.get('summary')}")

    # 5. Tamper rejection (broken alternating order with forged checksum)
    tampered_dir = out_root / "evg06-tampered"
    tampered_dir.mkdir()
    win_dir = out_root / "evg06-seed-wins"
    raw_win = json.loads((win_dir / "optimize.json").read_text(encoding="utf-8"))
    raw_win["retest"]["raw"][0]["order"] = ["challenger", "incumbent"]
    for fn in ("incumbent.py", "challenger.py", "selected.py"):
        (tampered_dir / fn).write_bytes((win_dir / fn).read_bytes())
    (tampered_dir / "optimize.json").write_text(json.dumps(raw_win), encoding="utf-8")
    (tampered_dir / "checksum.txt").write_text(digest(raw_win) + "\n", encoding="ascii")
    proc_tamp = _run_cli(["optimize", "--replay-archive", str(tampered_dir), "--out", str(out_root / "evg06-tamp-out")])
    check("evg06_tamper_rejected", proc_tamp.returncode == 2, f"rc={proc_tamp.returncode}, stderr={proc_tamp.stderr.strip()}")

    # 6. CollapseSpec replay check
    c_spec = CollapseSpec()
    c_seed = out_root / "evg06-seed-collapse"
    _synth_opt_archive(c_seed, c_spec, codegen.generate(c_spec), optimize.rule_optimize(c_spec), mode="wins")
    c_rep = out_root / "evg06-replay-collapse"
    proc_col = _run_cli(["optimize", "--replay-archive", str(c_seed), "--out", str(c_rep)])
    check("evg06_collapse_family", proc_col.returncode == 0, f"rc={proc_col.returncode}")

    # 7. Live CLI check on real generated export (expects runner_unavailable in sandbox OR verified if Docker open)
    gen_dir = out_root / "evg06-verified-export"
    gen_dir.mkdir()
    plan = acceptance.make_plan(spec)
    (gen_dir / "solution.py").write_text(inc_src, encoding="utf-8", newline="\n")
    gen_report.write_json(gen_dir / "spec.json", exported_spec(plan, "rule_codegen"))
    gen_report.write_json(gen_dir / "tests.json", gen_report.public_tests(plan))
    gen_report.write_json(gen_dir / "report.json", {"command": "generate", "status": "verified", "repair_rounds": 0, "elapsed_ms": 210, "provider": {"origin": "rule_codegen", "requests": 0, "replays": 0}})
    live_opt = out_root / "evg06-live-probe"
    proc_live_opt = _run_cli(["optimize", "--from", str(gen_dir), "--rule-optimize", "--out", str(live_opt)])
    live_opt_rec = json.loads((live_opt / "optimize.json").read_text(encoding="utf-8"))
    check(
        "evg06_live_isolation_guard",
        proc_live_opt.returncode in (0, 2) and live_opt_rec["summary"]["decision"] in ("challenger_wins", "keep_incumbent", "inconclusive"),
        f"rc={proc_live_opt.returncode}, summary={live_opt_rec['summary']}",
    )

    # ---------- EV-06 Black-Box CLI Checks ----------
    scope_out = out_root / "ev06-orders-scope"
    proc_scope = _run_cli(["repo", "scope", str(ORDERS_SAMPLE), "--out", str(scope_out)])
    scope_data = json.loads((scope_out / "scope.json").read_text(encoding="utf-8"))
    by_t = {t["target"]: t for t in scope_data["targets"]}
    ok_scope = (
        proc_scope.returncode == 0
        and scope_data["executed"] is False
        and scope_data["admissible_targets"] == ["inventory_counts.py:count_orders"]
        and ["report_workload.py:render_report", "inventory_counts.py:count_orders"] in by_t["inventory_counts.py:count_orders"]["call_chains"]
        and "file_io_or_context_manager" in by_t["inventory_counts.py:append_log"]["reasons"]
        and "unreachable_from_entry" in by_t["inventory_counts.py:append_log"]["reasons"]
    )
    check("ev06_orders_scope_cli", ok_scope, f"rc={proc_scope.returncode}, admissible={scope_data['admissible_targets']}")

    # Refuse overwrite
    proc_scope_dup = _run_cli(["repo", "scope", str(ORDERS_SAMPLE), "--out", str(scope_out)])
    check("ev06_scope_refuses_overwrite", proc_scope_dup.returncode == 2, f"rc={proc_scope_dup.returncode}")

    # ---------- EV-07 Black-Box CLI Checks ----------
    profile_evidence = {
        "schema": "repo-diagnostic-profile-v1",
        "snapshot_sha256": scope_data["manifest_sha256"],
        "entry": "report_workload.py:render_report",
        "timing_phase": "diagnostic_only",
        "total_entry_ns": 145_000_000,
        "peak_memory_bytes": 1_048_576,
        "rows": [
            {"target": "inventory_counts.py:count_orders", "calls": 1, "cumulative_ns": 138_713_502, "own_ns": 138_200_000, "peak_memory_bytes": 524_288},
            {"target": "inventory_counts.py:append_log", "calls": 0, "cumulative_ns": 0, "own_ns": 0, "peak_memory_bytes": 0},
        ],
    }
    prof_path = out_root / "orders-diagnostic-profile.json"
    prof_path.write_text(json.dumps(profile_evidence, indent=2) + "\n", encoding="utf-8")

    plan_out = out_root / "ev07-orders-plan"
    proc_plan = _run_cli(["repo", "plan", str(ORDERS_SAMPLE), "--profile-evidence", str(prof_path), "--out", str(plan_out)])
    plan_data = json.loads((plan_out / "plan.json").read_text(encoding="utf-8"))
    md_text = (plan_out / "report.md").read_text(encoding="utf-8")
    ok_plan = (
        proc_plan.returncode == 0
        and plan_data["timing_phase"] == "diagnostic_only"
        and plan_data["formal_timing_executed"] is False
        and plan_data["auto_apply"] is False
        and plan_data["recommended_target"] == "inventory_counts.py:count_orders"
        and len(plan_data["workloads"]) == 4
        and "诊断采样与正式计时严格分离" in md_text
    )
    check("ev07_orders_plan_cli", ok_plan, f"rc={proc_plan.returncode}, target={plan_data['recommended_target']}")

    proc_verify = _run_cli(["repo", "plan", str(ORDERS_SAMPLE), "--verify", str(plan_out)])
    check("ev07_plan_verify_cli", proc_verify.returncode == 0, f"rc={proc_verify.returncode}")

    # Tamper plan and verify CLI rejects it
    tamp_plan_dir = out_root / "ev07-tampered-plan"
    tamp_plan_dir.mkdir()
    (tamp_plan_dir / "scope.json").write_bytes((plan_out / "scope.json").read_bytes())
    bad_plan = deepcopy(plan_data)
    bad_plan["recommended_target"] = "inventory_counts.py:append_log"
    (tamp_plan_dir / "plan.json").write_text(json.dumps(bad_plan), encoding="utf-8")
    (tamp_plan_dir / "checksum.txt").write_text(digest(bad_plan) + "\n", encoding="ascii")
    proc_tamp_plan = _run_cli(["repo", "plan", str(ORDERS_SAMPLE), "--verify", str(tamp_plan_dir)])
    check("ev07_plan_tamper_rejected", proc_tamp_plan.returncode == 2, f"rc={proc_tamp_plan.returncode}")

    # Live --live check (safe runner_unavailable in sandbox or ready if Docker open)
    live_plan_out = out_root / "ev07-live-plan"
    proc_live_plan = _run_cli(["repo", "plan", str(ORDERS_SAMPLE), "--live", "--out", str(live_plan_out)])
    live_plan_data = json.loads((live_plan_out / "plan.json").read_text(encoding="utf-8"))
    check(
        "ev07_live_isolation_guard",
        proc_live_plan.returncode in (0, 2) and live_plan_data["formal_timing_executed"] is False,
        f"rc={proc_live_plan.returncode}, status={live_plan_data['status']}",
    )

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_checks": len(checks),
        "passed_checks": sum(1 for c in checks if c["passed"]),
        "live_docker_status": live_opt_rec["summary"]["reason"],
        "live_plan_status": live_plan_data["status"],
        "checks": checks,
    }
    (out_root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO_ROOT / "runs" / "evg06-ev07" / "acceptance"
    result = run_acceptance(dest)
    print(json.dumps({"passed": result["passed_checks"], "total": result["total_checks"],
                      "live_docker_status": result["live_docker_status"],
                      "live_plan_status": result["live_plan_status"]}, ensure_ascii=False))

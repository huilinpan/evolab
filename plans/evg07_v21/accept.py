"""Independent black-box CLI acceptance harness for EV-G07, EV-11, and EV-12."""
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


def run_acceptance(out_root: Path) -> dict:
    if out_root.exists():
        raise ValueError(f"acceptance directory already exists: {out_root}")
    out_root.mkdir(parents=True, exist_ok=False)

    from evolab import repo_feature, repository
    from evolab.agent import critic_study
    from evolab.benchmarks import buggy_set
    from evolab.contracts import digest

    before_snap = repository.inspect(ORDERS_SAMPLE)
    checks = []

    def check(name: str, ok: bool, detail: str):
        checks.append({"name": name, "passed": bool(ok), "detail": detail})
        if not ok:
            raise AssertionError(f"Acceptance check failed [{name}]: {detail}")

    # ---------- EV-G07 Black-Box CLI Checks ----------
    # 1. Live CLI isolation guard + diff generation (untouched snapshot)
    feat_live = out_root / "evg07-live-probe"
    p_fl = _run_cli(["repo", "feature", str(ORDERS_SAMPLE), "--rule", "--out", str(feat_live)])
    fl_rec = json.loads((feat_live / "feature.json").read_text(encoding="utf-8"))
    check(
        "evg07_live_isolation_and_diff",
        p_fl.returncode in (0, 2)
        and fl_rec["contract"]["uses_refund_or_status"] is False
        and fl_rec["rollback"]["reversible"] is True
        and fl_rec["host_fallback_executed"] is False
        and "def top_ordered_items" in (feat_live / "patch.diff").read_text(encoding="utf-8"),
        f"rc={p_fl.returncode}, status={fl_rec['status']}, reason={fl_rec.get('reason')}",
    )

    # 2. Out-of-scope target file (test_counts.py) rejected
    p_oob = _run_cli([
        "repo", "feature", str(ORDERS_SAMPLE), "--rule",
        "--target-file", "test_counts.py", "--out", str(out_root / "evg07-oob"),
    ])
    check("evg07_oob_target_rejected", p_oob.returncode == 2, f"rc={p_oob.returncode}")

    # 3. Sneaking modification to existing count_orders rejected
    sneak = out_root / "sneak_feat.py"
    sneak.write_text(
        repo_feature.rule_feature_source() + "\ndef count_orders(items, queries):\n    return []\n",
        encoding="utf-8",
    )
    p_sn = _run_cli([
        "repo", "feature", str(ORDERS_SAMPLE), "--candidate", str(sneak),
        "--reason", "sneak overwrite", "--out", str(out_root / "evg07-sneak"),
    ])
    check("evg07_sneak_existing_fn_rejected", p_sn.returncode == 2, f"rc={p_sn.returncode}")

    # 4. Verify red -> green signed feature bundle + tamper rejection
    seed_feat = out_root / "evg07-seed-verified"
    seed_rec = deepcopy(fl_rec)
    seed_rec.update(
        status="verified", reason=None, reason_code=None, executed=True, cleanup_verified=True,
        baseline_passed_legacy_tests=True, baseline_failed_new_feature=True,
        trial_passed_legacy=True, trial_passed_new_feature=True,
        phases=[
            {"side": "baseline", "action": "legacy_tests", "passed": True, "detail": "ok"},
            {"side": "baseline", "action": "new_feature", "passed": True, "detail": "AttributeError: top_ordered_items"},
            {"side": "trial", "action": "legacy_tests", "passed": True, "detail": "ok"},
            {"side": "trial", "action": "legacy_behavior", "passed": True, "detail": "ok"},
            {"side": "trial", "action": "new_feature", "passed": True, "detail": "passed 52 cases"},
        ],
    )
    repo_feature.save_feature(
        seed_rec, (feat_live / "patch.diff").read_text(encoding="utf-8"),
        (feat_live / "addition.txt").read_bytes(), seed_feat, ORDERS_SAMPLE,
    )
    p_fv = _run_cli(["repo", "feature", str(ORDERS_SAMPLE), "--verify", str(seed_feat)])
    check("evg07_verify_red_to_green_bundle", p_fv.returncode == 0, f"rc={p_fv.returncode}")

    tamp_feat = out_root / "evg07-tampered"
    tamp_feat.mkdir()
    for name in ("patch.diff", "addition.txt", "report.md"):
        (tamp_feat / name).write_bytes((seed_feat / name).read_bytes())
    bad_f = deepcopy(seed_rec)
    bad_f["baseline_failed_new_feature"] = False
    (tamp_feat / "feature.json").write_text(json.dumps(bad_f), encoding="utf-8")
    (tamp_feat / "checksum.txt").write_text(digest(bad_f) + "\n", encoding="ascii")
    p_ft = _run_cli(["repo", "feature", str(ORDERS_SAMPLE), "--verify", str(tamp_feat)])
    check("evg07_tamper_rejected", p_ft.returncode == 2, f"rc={p_ft.returncode}")

    # ---------- EV-11 Black-Box CLI Checks ----------
    cat_path = out_root / "ev11-catalog.json"
    p_cat = _run_cli(["critic", "catalog", "--out", str(cat_path)])
    cat = json.loads(cat_path.read_text(encoding="utf-8"))
    check(
        "ev11_catalog_cli",
        p_cat.returncode == 0
        and cat["counts"] == {"total": 18, "buggy": 12, "correct_controls": 6, "basic_covered": 6, "basic_uncovered": 6},
        f"rc={p_cat.returncode}, counts={cat['counts']}",
    )

    # ---------- EV-12 Black-Box CLI Checks ----------
    suites = critic_study.build_suites()
    s_sha = critic_study.suites_sha256(suites)
    c_sha = buggy_set.catalog_sha256()

    pos_obs = []
    neg_obs = []
    for item in cat["candidates"]:
        st = item["expected_first_failure_stage"]
        pos_obs.append({
            "id": item["id"],
            "basic_caught": st == "basic", "basic_reproduced": st == "basic",
            "property_caught": st in ("basic", "property"), "property_reproduced": st in ("basic", "property"),
            "critic_caught": item["is_buggy"], "critic_reproduced": item["is_buggy"],
        })
        neg_obs.append({
            "id": item["id"],
            "basic_caught": st == "basic", "basic_reproduced": st == "basic",
            "property_caught": st in ("basic", "property"), "property_reproduced": st in ("basic", "property"),
            "critic_caught": st in ("basic", "property"), "critic_reproduced": st in ("basic", "property"),
        })

    pos_file = out_root / "ev12-obs-positive.json"
    pos_file.write_text(json.dumps({
        "schema": "evolab-critic-observations-v1", "catalog_sha256": c_sha, "suite_sha256": s_sha,
        "origin": "offline_observation", "observations": pos_obs,
    }), encoding="utf-8")
    pos_dir = out_root / "ev12-study-positive"
    p_pos = _run_cli(["critic", "experiment", "--observations", str(pos_file), "--out", str(pos_dir)])
    pos_s = json.loads((pos_dir / "study.json").read_text(encoding="utf-8"))
    check(
        "ev12_positive_incremental_study",
        p_pos.returncode == 0
        and pos_s["summary"]["basic_caught"] == 6
        and pos_s["summary"]["property_incremental"] == 3
        and pos_s["summary"]["critic_incremental_over_property"] == 3
        and pos_s["summary"]["false_positives"] == {"basic": 0, "property": 0, "critic": 0}
        and pos_s["summary"]["incremental_conclusion"] == "positive_incremental_gain",
        f"rc={p_pos.returncode}, summary={pos_s['summary']}",
    )

    neg_file = out_root / "ev12-obs-negative.json"
    neg_file.write_text(json.dumps({
        "schema": "evolab-critic-observations-v1", "catalog_sha256": c_sha, "suite_sha256": s_sha,
        "origin": "offline_observation", "observations": neg_obs,
    }), encoding="utf-8")
    neg_dir = out_root / "ev12-study-negative"
    p_neg = _run_cli(["critic", "experiment", "--observations", str(neg_file), "--out", str(neg_dir)])
    neg_s = json.loads((neg_dir / "study.json").read_text(encoding="utf-8"))
    check(
        "ev12_negative_conclusion_study",
        p_neg.returncode == 0
        and neg_s["summary"]["critic_incremental_over_property"] == 0
        and neg_s["summary"]["incremental_conclusion"] == "no_incremental_gain"
        and "负结论" in (neg_dir / "report.md").read_text(encoding="utf-8"),
        f"rc={p_neg.returncode}, conclusion={neg_s['summary']['incremental_conclusion']}",
    )

    rep_dir = out_root / "ev12-study-replay"
    p_rp = _run_cli(["critic", "experiment", "--replay", str(pos_dir), "--out", str(rep_dir)])
    check("ev12_replay_verified", p_rp.returncode == 0, f"rc={p_rp.returncode}")

    tamp_dir = out_root / "ev12-study-tampered"
    tamp_dir.mkdir()
    bad_s = deepcopy(pos_s)
    bad_s["summary"]["critic_incremental_over_property"] = 99
    (tamp_dir / "study.json").write_text(json.dumps(bad_s), encoding="utf-8")
    (tamp_dir / "checksum.txt").write_text(digest(bad_s) + "\n", encoding="ascii")
    p_tp = _run_cli(["critic", "experiment", "--replay", str(tamp_dir), "--out", str(out_root / "ev12-tamp-out")])
    check("ev12_tamper_rejected", p_tp.returncode == 2, f"rc={p_tp.returncode}")

    live_dir = out_root / "ev12-live-probe"
    p_lv = _run_cli(["critic", "experiment", "--live", "--out", str(live_dir)])
    lv_s = json.loads((live_dir / "study.json").read_text(encoding="utf-8"))
    check(
        "ev12_live_isolation_guard",
        p_lv.returncode in (0, 2) and lv_s["host_fallback_executed"] is False,
        f"rc={p_lv.returncode}, status={lv_s['status']}",
    )

    check("source_snapshot_untouched", before_snap == repository.inspect(ORDERS_SAMPLE), "orders snapshot unchanged")

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_checks": len(checks),
        "passed_checks": sum(1 for c in checks if c["passed"]),
        "evg07_live_status": fl_rec["status"],
        "ev12_live_status": lv_s["status"],
        "checks": checks,
    }
    (out_root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO_ROOT / "runs" / "evg07-ev12" / "acceptance"
    res = run_acceptance(dest)
    print(json.dumps({"passed": res["passed_checks"], "total": res["total_checks"],
                      "evg07_live_status": res["evg07_live_status"],
                      "ev12_live_status": res["ev12_live_status"]}, ensure_ascii=False))

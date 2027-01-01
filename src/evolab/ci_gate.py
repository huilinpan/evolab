"""EV-15: Two-stage CI regression gate and second pinned project (roman-5.1) verification.

Separates ordinary CI correctness & report-structure checks (`formal_timing_executed=False`)
from exclusive-host performance regression confirmation, and guarantees that noisy
calibration or noisy retest measurements NEVER trigger a false performance regression verdict.
"""
from __future__ import annotations

import json
from pathlib import Path
import random
from statistics import median, quantiles

from evolab import repo_adapters, repo_isolation, repo_optimization, repo_patch, repository
from evolab.contracts import digest
from evolab.evaluator.paired import HEAD_TO_HEAD_PROTOCOL, head_to_head_statistics
from evolab.evidence import read_json, write_once

CI_CHECK_SCHEMA = "evolab-ci-check-v1"
PERF_EVIDENCE_SCHEMA = "evolab-ci-perf-evidence-v1"
PERF_GATE_SCHEMA = "evolab-ci-perf-gate-v1"

CI_PERF_PROTOCOL = {
    **HEAD_TO_HEAD_PROTOCOL,
    "regression_geomean_max": 0.95,
    "regression_per_load_max": 0.90,
}

_ROMAN_REF_SNIPPET = (
    "def fromRoman(s: str, special_case: bool = True):\n"
    "    if not s:\n"
    "        raise InvalidRomanNumeralError('Input can not be blank')\n"
    "    if not romanNumeralPattern.search(s):\n"
    "        raise InvalidRomanNumeralError('Invalid Roman numeral: %s' % s)\n"
    "    result = 0\n"
    "    index = 0\n"
    "    for numeral, integer in romanNumeralMap:\n"
    "        while s[index:index + len(numeral)] == numeral:\n"
    "            result += integer\n"
    "            index += len(numeral)\n"
    "    return result\n"
)


def _verify_roman_contract(roman_archive: Path | None = None) -> dict:
    """Independently verify roman-5.1 numeral oracle, rule patch AST, and optional release archive."""
    sample_checks = {
        0: "N", 4: "IV", 9: "IX", 42: "XLII", 444: "CDXLIV", 1994: "MCMXCIV", 3999: "MMMCMXCIX",
    }
    oracle_ok = all(repo_adapters.numeral(k) == v for k, v in sample_checks.items())
    all_5000 = [repo_adapters.numeral(n) for n in range(5000)]
    oracle_ok = oracle_ok and len(set(all_5000)) == 5000 and all(isinstance(x, str) and x for x in all_5000)

    files = repo_adapters.release(roman_archive) if roman_archive is not None else None
    source = files["src/roman.py"] if files else _ROMAN_REF_SNIPPET.encode("utf8")
    proposal = repo_adapters.roman_rule(source.decode("utf8"))
    proposal.validate()
    _, diff, patch_text = repo_patch._replace(
        source,
        "src/roman.py",
        "fromRoman",
        proposal.replacement,
        check_function=repo_adapters.check_parser,
    )
    rule_ok = (diff["before"] == diff["restored"] and "+    if type(s) is str:" in patch_text)

    archive_verified = None
    if roman_archive is not None:
        archive_verified = (set(files) == {"src/roman.py", "src/tests.py", "COPYRIGHT.txt", "LICENSE.txt"})

    return {
        "pinned_release_sha256": repo_adapters.ROMAN_SHA,
        "oracle_verified": oracle_ok,
        "oracle_range": "0..4999",
        "rule_patch_verified": rule_ok,
        "rollback_reversible": diff["before"] == diff["restored"],
        "archive_verified": archive_verified,
        "scope": "pinned_archive" if archive_verified else "contract_fixture_only",
    }


def run_ordinary_ci_check(
    orders_root: Path,
    *,
    roman_archive: Path | None = None,
    check_reports: list[Path] | None = None,
) -> dict:
    """Stage 1 ordinary CI check: correctness contracts & report structure only (zero perf claims)."""
    scope = repository.analyze_scope(orders_root)
    orders_ok = (
        scope["manifest_sha256"] == repo_isolation.MANIFEST_SHA256
        and scope["admissible_targets"] == ["inventory_counts.py:count_orders"]
        and "inventory_counts.py:append_log" in scope["unsuitable_targets"]
    )
    roman_info = _verify_roman_contract(roman_archive)

    report_checks = []
    for rep_dir in check_reports or []:
        from evolab.agent import experience, multiagent, critic_study
        from evolab import repo_review
        ok = False
        detail = "unknown or invalid report"
        try:
            if (rep_dir / "experiment.json").is_file():
                rec = experience.replay_experiment(rep_dir)
                md = experience.render_experiment_md(rec)
            elif (rep_dir / "study.json").is_file():
                if (rep_dir / "comparison.csv").is_file():
                    rec = multiagent.replay_study(rep_dir)
                    md = multiagent.render_md(rec)
                    if (rep_dir / "comparison.csv").read_text("utf8") != multiagent.render_csv(rec):
                        raise ValueError("comparison table mismatch")
                else:
                    rec = critic_study.replay_study(rep_dir)
                    md = critic_study.render_study_md(rec)
                    if (rep_dir / "matrix.csv").read_text("utf8") != critic_study.render_matrix_csv(rec):
                        raise ValueError("critic matrix mismatch")
            else:
                rec, diff = repo_review.replay_review(rep_dir, orders_root)
                md = repo_review.render_review_md(rec, diff)
            ok = (rep_dir / "report.md").read_text("utf8") == md
            if ok:
                detail = f"verified {rec['schema']}"
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            pass
        report_checks.append({"path": rep_dir.name, "verified": ok, "detail": detail})

    all_ok = (
        orders_ok
        and roman_info["oracle_verified"]
        and roman_info["rule_patch_verified"]
        and (roman_info["archive_verified"] is not False)
        and all(r["verified"] for r in report_checks)
    )
    return {
        "schema": CI_CHECK_SCHEMA,
        "stage": "ordinary_ci",
        "formal_timing_executed": False,
        "status": "passed" if all_ok else "failed",
        "projects": {
            "orders": {
                "manifest_sha256": scope["manifest_sha256"],
                "admissible_targets": scope["admissible_targets"],
                "verified": orders_ok,
            },
            "roman-5.1": roman_info,
        },
        "report_checks": report_checks,
    }


def _per_load_intervals(ret_stats: dict, protocol: dict) -> dict[str, list[float]]:
    rng = random.Random(protocol["seed"] + 7)
    out = {}
    for load, st in ret_stats["loads"].items():
        ratios = st["ratios"]
        samples = [median(rng.choices(ratios, k=len(ratios))) for _ in range(protocol["resamples"])]
        cuts = quantiles(samples, n=1000, method="inclusive")
        out[load] = [cuts[24], cuts[974]]
    return out


def evaluate_perf_gate(evidence: dict, *, protocol: dict = CI_PERF_PROTOCOL) -> dict:
    """Stage 2 exclusive-host regression gate. Noise NEVER triggers false regression."""
    if not isinstance(evidence, dict) or evidence.get("schema") != PERF_EVIDENCE_SCHEMA:
        raise ValueError("invalid CI performance evidence schema")
    project = evidence.get("project")
    if project not in ("orders", "roman-5.1"):
        raise ValueError(f"unsupported pinned project: {project!r}")
    if evidence.get("exclusive_host") is not True:
        raise ValueError("exclusive_host=True required; shared CI runners cannot judge performance")

    for field in ("baseline_ref", "suspect_change"):
        ref = evidence.get(field)
        if not isinstance(ref, str) or not ref.strip() or len(ref) > 256 or not ref.isprintable():
            raise ValueError("missing or invalid performance reference")
    loads = evidence.get("loads")
    if loads != list(repo_optimization.LOADS):
        raise ValueError("CI performance evidence loads mismatch")

    cal_raw = evidence.get("calibration_raw")
    cal_stats = head_to_head_statistics(cal_raw, "calibration", loads=loads, protocol=protocol)
    lo, hi = protocol["noise_range"]
    noisy_cal = [
        ld for ld, st in cal_stats["loads"].items()
        if not (lo <= st["median"] <= hi and st["relative_iqr"] <= protocol["max_calibration_relative_iqr"])
    ]
    base_rec = {
        "schema": PERF_GATE_SCHEMA,
        "stage": "exclusive_perf_gate",
        "project": project,
        "protocol": dict(protocol),
        "baseline_ref": str(evidence.get("baseline_ref", "")),
        "suspect_change": str(evidence.get("suspect_change", "")),
        "exclusive_host": True,
        "calibration": {"raw": cal_raw, "stats": cal_stats},
        "retest": None,
        "order_audit": cal_stats["order_audit"],
        "first_suspect_change": None,
        "regressed_loads": [],
        "noisy_loads": [],
    }
    if noisy_cal:
        return {
            **base_rec,
            "status": "inconclusive_noise",
            "regression_detected": False,
            "reason": "calibration_noise_exceeded",
            "noisy_loads": noisy_cal,
        }

    ret_raw = evidence.get("retest_raw")
    if ret_raw is None:
        return {
            **base_rec,
            "status": "inconclusive_noise",
            "regression_detected": False,
            "reason": "missing_retest",
        }

    ret_stats = head_to_head_statistics(ret_raw, "retest", loads=loads, protocol=protocol)
    load_intervals = _per_load_intervals(ret_stats, protocol)
    noisy_ret = [
        ld for ld, st in ret_stats["loads"].items()
        if st["relative_iqr"] > protocol["max_retest_relative_iqr"]
    ]
    rec = {
        **base_rec,
        "retest": {"raw": ret_raw, "stats": ret_stats, "load_intervals": load_intervals},
        "order_audit": ret_stats["order_audit"],
    }
    if noisy_ret:
        return {
            **rec,
            "status": "inconclusive_noise",
            "regression_detected": False,
            "reason": "retest_noise_exceeded",
            "noisy_loads": noisy_ret,
        }

    regressed_loads = [
        ld for ld, st in ret_stats["loads"].items()
        if st["median"] < protocol["regression_per_load_max"] and load_intervals[ld][1] < 1.0
    ]
    overall_regressed = (
        ret_stats["G"] < protocol["regression_geomean_max"] and ret_stats["interval"][1] < 1.0
    )
    if regressed_loads or overall_regressed:
        return {
            **rec,
            "status": "regression_confirmed",
            "regression_detected": True,
            "reason": "confirmed_performance_regression",
            "regressed_loads": regressed_loads,
            "first_suspect_change": {
                "project": project,
                "baseline_ref": rec["baseline_ref"],
                "suspect_change": rec["suspect_change"],
                "G": ret_stats["G"],
                "interval": ret_stats["interval"],
                "regressed_loads": regressed_loads,
            },
        }
    return {
        **rec,
        "status": "pass",
        "regression_detected": False,
        "reason": "no_regression",
    }


def replay_perf_gate(folder: Path) -> dict:
    p_file = folder / "perf_gate.json" if folder.is_dir() else folder
    c_file = p_file.parent / "checksum.txt"
    if not (p_file.is_file() and c_file.is_file()):
        raise ValueError("missing CI perf gate record or checksum")
    raw = read_json(p_file)
    if digest(raw) != c_file.read_text(encoding="ascii").strip():
        raise ValueError("CI perf gate checksum mismatch")
    evidence = {
        "schema": PERF_EVIDENCE_SCHEMA,
        "project": raw["project"],
        "baseline_ref": raw["baseline_ref"],
        "suspect_change": raw["suspect_change"],
        "exclusive_host": raw["exclusive_host"],
        "loads": list(repo_optimization.LOADS),
        "calibration_raw": raw["calibration"]["raw"],
        "retest_raw": raw["retest"]["raw"] if raw.get("retest") else None,
    }
    rebuilt = evaluate_perf_gate(evidence)
    if digest(rebuilt) != digest(raw):
        raise ValueError("CI perf gate differs from recomputed paired evidence")
    if (p_file.parent / "report.md").read_text("utf8") != render_perf_md(raw):
        raise ValueError("CI perf report differs from paired evidence")
    return raw


def render_perf_md(record: dict) -> str:
    lines = [
        f"# EvoLab · 独占环境性能回归门禁报告 · {record['project']}（EV-15）",
        "",
        f"**结论：`{record['status']}` · 确认退化：`{record['regression_detected']}` · 原因：`{record['reason']}`**",
        "",
        f"- 对照基线：`{record['baseline_ref']}` → 待查变更：`{record['suspect_change']}`（`exclusive_host={record['exclusive_host']}`）",
    ]
    if record.get("noisy_loads"):
        lines.append(f"- 噪声超限负载：`{', '.join(record['noisy_loads'])}`（按规则记为 `inconclusive_noise`，不触发错误退化报警）")
    if record.get("retest"):
        rs = record["retest"]["stats"]
        lo, hi = rs["interval"]
        lines.extend([
            "",
            f"- 几何平均比值：**G = {rs['G']:.3f}×**（95% 区间 `[{lo:.3f}, {hi:.3f}]`）",
            "",
            "| 负载 | 中位比值 | 95% 区间 | 相对 IQR |",
            "| --- | ---: | ---: | ---: |",
        ])
        for ld, ls in rs["loads"].items():
            llo, lhi = record["retest"]["load_intervals"][ld]
            lines.append(f"| `{ld}` | {ls['median']:.3f}× | `[{llo:.3f}, {lhi:.3f}]` | {ls['relative_iqr']:.2%} |")
    if record.get("first_suspect_change"):
        fsc = record["first_suspect_change"]
        lines.extend(["", "## 保留的首次可疑变更", "", f"- `{fsc}`"])
    return "\n".join(lines) + "\n"


def save_perf_gate(record: dict, out_dir: Path) -> Path:
    if out_dir.exists():
        raise ValueError("output directory already exists")
    out_dir.mkdir(parents=True, exist_ok=False)
    write_once(out_dir / "perf_gate.json", record)
    (out_dir / "checksum.txt").write_text(digest(record) + "\n", encoding="ascii", newline="\n")
    (out_dir / "report.md").write_text(render_perf_md(record), encoding="utf-8", newline="\n")
    return out_dir


def configure(commands):
    p = commands.add_parser("ci-gate", help="EV-15 ordinary CI checks and noise-safe exclusive perf regression gate")
    sub = p.add_subparsers(dest="ci_op", required=True)

    chk = sub.add_parser("check", help="ordinary CI correctness and report-structure check (zero perf claims)")
    chk.add_argument("--orders", type=Path, default=Path("plans/repo-sample"))
    chk.add_argument("--roman-archive", type=Path, help="optional pinned roman-5.1.tar.gz archive")
    chk.add_argument("--check-report", type=Path, action="append", default=[])
    chk.add_argument("--out", type=Path, required=True)

    perf = sub.add_parser("perf-check", help="exclusive-host noise-safe performance regression check")
    mode = perf.add_mutually_exclusive_group(required=True)
    mode.add_argument("--evidence", type=Path, help="evolab-ci-perf-evidence-v1 JSON")
    mode.add_argument("--replay", type=Path, help="verify an exported perf-check directory")
    perf.add_argument("--out", type=Path, required=True)


def execute(args):
    if args.ci_op == "check":
        rec = run_ordinary_ci_check(
            args.orders, roman_archive=args.roman_archive, check_reports=args.check_report,
        )
        if args.out.exists():
            raise ValueError("output directory already exists")
        args.out.mkdir(parents=True, exist_ok=False)
        write_once(args.out / "ci_check.json", rec)
        (args.out / "checksum.txt").write_text(digest(rec) + "\n", encoding="ascii", newline="\n")
        print(f"ci_check={rec['status']} | {args.out / 'ci_check.json'}")
        return 0 if rec["status"] == "passed" else 1

    rec = replay_perf_gate(args.replay) if args.replay is not None else evaluate_perf_gate(read_json(args.evidence))
    save_perf_gate(rec, args.out)
    print(f"perf_gate={rec['status']} regression={rec['regression_detected']} | {args.out / 'report.md'}")
    if rec["status"] == "pass":
        return 0
    if rec["status"] == "regression_confirmed":
        return 1
    return 2

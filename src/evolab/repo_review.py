"""EV-10: Entry-level repository performance review report and tamper-evident replay.

Combines an EV-08 constrained patch bundle, an EV-09 isolated verification bundle,
and alternating paired timing evidence across primary (function + entry report) and
guard workloads. Enforces entry-level gating (function speedup alone never substitutes
for entry speedup) and renders self-contained Markdown and XSS-safe offline HTML reports.
"""
from __future__ import annotations

from html import escape
import json
from pathlib import Path
import random
from statistics import median, quantiles

from evolab import benchmark, repo_optimization, repo_patch, repo_verify, repository
from evolab.contracts import digest
from evolab.evaluator.paired import HEAD_TO_HEAD_PROTOCOL, head_to_head_statistics, head_to_head_order
from evolab.evidence import read_json, write_once
from evolab.runner import docker

REVIEW_SCHEMA = "repo-entry-review-v1"
TIMING_SCHEMA = "repo-entry-timing-v1"

ENTRY_REVIEW_PROTOCOL = {
    **HEAD_TO_HEAD_PROTOCOL,
    "min_geomean": 1.10,
    "min_primary": 1.10,
    "min_per_load": 0.95,
    "primary_loads": ["function", "report"],
    "guard_loads": ["sparse_queries", "repeated_queries"],
}

VERDICT_LABELS = {
    "recommend_review": "建议人工评审合入",
    "keep_original": "保留原版（未达入口或保护门槛）",
    "rejected": "拒绝候选（正确性或边界未通过）",
    "inconclusive": "证据不足 / 无法判定（保留原版）",
}

REASON_LABELS = {
    "reliable_entry_speedup": "隔离正确性、同版校准、入口主路径、函数直测、综合几何均值与全部保护负载均达标，且改动严格限定在单函数最小差异内，建议人工评审后决定是否合入。",
    "entry_speedup_insufficient": "单函数虽然加速，但业务入口 `render_report` 未达到 ≥1.10× 且 95% 区间下界 >1.00× 的可靠收益；拒绝以单项加速代替整个仓库收益，保留原版。",
    "function_speedup_insufficient": "目标函数加速幅度或其 95% 区间未达到准入门槛，保留原版。",
    "overall_speedup_insufficient": "四档负载综合几何平均加速或其 95% 区间未达标，保留原版。",
    "guard_regression": "至少一档保护负载相对原版出现超过 5% 退化（<0.95×），保留原版。",
    "calibration_noise_exceeded": "原版同版校准波动超过预设噪声范围，测量环境不稳定，记为无法判定并保留原版。",
    "retest_noise_exceeded": "配对复测波动超过稳定性上限，记为无法判定并保留原版。",
    "measurement_failure": "隔离计时或清理未通过，无法判定。",
    "runner_unavailable": "隔离执行环境不可用，未在宿主机运行候选或计时，记为无法判定并保留原版。",
    "oracle_mismatch": "候选未通过隔离差分与独立判据核验，已拒绝且未发起计时。",
    "input_mutated": "候选原地修改输入参数，已拒绝且未发起计时。",
    "tests_failed": "候选未通过原仓库测试或改动了测试清单，已拒绝且未发起计时。",
    "out_of_scope_change": "候选试图修改受保护文件或越界目标，已拒绝且未发起计时。",
    "workload_mismatch": "候选导致入口输出偏离独立预期，已拒绝且未发起计时。",
}

HTML_CSS = """
*{box-sizing:border-box}
body{margin:0;background:#f4f6f8;color:#142e38;font:15px/1.65 system-ui,-apple-system,sans-serif;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
main{max-width:1040px;margin:auto;padding:24px 4%}
header,section{border:1px solid #dbe4e7;border-radius:14px;padding:20px 24px;margin-bottom:16px;background:#fff}
header{background:#123642;color:#fff;border:0}
header small{color:#c5ece4}
h1{margin:6px 0;font-size:clamp(22px,3.6vw,32px);color:#b3f1cf}
header.stop h1{color:#ffd591}
header.rej h1{color:#ffaba0}
h2{margin:0 0 10px;font-size:18px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:12px 0}
.kpi{border:1px solid #e1e9ed;border-radius:10px;padding:12px 14px;background:#f9fbfc}
.kpi small{display:block;color:#526a75;font-size:12px}
.kpi strong{font-size:20px;color:#142e38}
table{width:100%;border-collapse:collapse;font-size:14px;margin-top:8px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #e6edf0}
th{background:#f2f6f8;color:#2c4a55}
td.num,th.num{text-align:right}
.bar{height:6px;background:#e0eaed;border-radius:4px;margin-top:4px;overflow:hidden}
.bar div{height:100%;background:#188777}
.bar.bad div{background:#c94a29}
pre{overflow:auto;background:#112e37;color:#ebf1f2;border-radius:8px;padding:14px;font:13px/1.6 Consolas,monospace;max-height:28em}
.plus{color:#98f5c5}.minus{color:#ffb9a6}
code{font:13px/1.6 Consolas,monospace;background:#eef3f5;padding:1px 5px;border-radius:4px}
pre code{background:none;padding:0}
"""


def _per_load_intervals(ret_stats: dict, protocol: dict) -> dict[str, list[float]]:
    rng = random.Random(protocol["seed"] + 1)
    intervals: dict[str, list[float]] = {}
    for load, stats in ret_stats["loads"].items():
        ratios = stats["ratios"]
        samples = [median(rng.choices(ratios, k=len(ratios))) for _ in range(protocol["resamples"])]
        cuts = quantiles(samples, n=1000, method="inclusive")
        intervals[load] = [cuts[24], cuts[974]]
    return intervals


def decide_entry_review(
    cal_stats: dict,
    ret_stats: dict | None,
    load_intervals: dict[str, list[float]] | None,
    *,
    protocol: dict = ENTRY_REVIEW_PROTOCOL,
) -> dict:
    """Enforce calibration stability, guard protection, and true entry-level speedup."""
    lo, hi = protocol["noise_range"]
    cal_failed = [
        load for load, st in cal_stats["loads"].items()
        if not (lo <= st["median"] <= hi and st["relative_iqr"] <= protocol["max_calibration_relative_iqr"])
    ]
    if cal_failed:
        return {"decision": "inconclusive", "reason": "calibration_noise_exceeded", "failed_loads": cal_failed}

    if ret_stats is None or load_intervals is None:
        return {"decision": "inconclusive", "reason": "missing_retest", "failed_loads": []}

    noisy_retest = [
        load for load, st in ret_stats["loads"].items()
        if st["relative_iqr"] > protocol["max_retest_relative_iqr"]
    ]
    if noisy_retest:
        return {"decision": "inconclusive", "reason": "retest_noise_exceeded", "failed_loads": noisy_retest}

    regressed_guards = [
        load for load in protocol["guard_loads"]
        if load in ret_stats["loads"] and ret_stats["loads"][load]["median"] < protocol["min_per_load"]
    ]
    if regressed_guards:
        return {"decision": "keep_original", "reason": "guard_regression", "failed_loads": regressed_guards}

    fn_st = ret_stats["loads"]["function"]
    if fn_st["median"] < protocol["min_primary"] or load_intervals["function"][0] <= 1.0:
        return {"decision": "keep_original", "reason": "function_speedup_insufficient", "failed_loads": ["function"]}

    rep_st = ret_stats["loads"]["report"]
    if rep_st["median"] < protocol["min_primary"] or load_intervals["report"][0] <= 1.0:
        return {"decision": "keep_original", "reason": "entry_speedup_insufficient", "failed_loads": ["report"]}

    if ret_stats["G"] < protocol["min_geomean"] or ret_stats["interval"][0] <= 1.0:
        return {"decision": "keep_original", "reason": "overall_speedup_insufficient", "failed_loads": []}

    return {"decision": "recommend_review", "reason": "reliable_entry_speedup", "failed_loads": []}


def _validate_memory(mem: dict | None) -> dict:
    if mem is None:
        return {"baseline_peak_bytes": None, "trial_peak_bytes": None, "delta_bytes": None}
    if not isinstance(mem, dict):
        raise ValueError("invalid memory evidence")
    base = mem.get("baseline_peak_bytes")
    trial = mem.get("trial_peak_bytes")
    if base is not None and (type(base) is not int or base < 0):
        raise ValueError("invalid baseline_peak_bytes")
    if trial is not None and (type(trial) is not int or trial < 0):
        raise ValueError("invalid trial_peak_bytes")
    delta = (trial - base) if (base is not None and trial is not None) else None
    return {"baseline_peak_bytes": base, "trial_peak_bytes": trial, "delta_bytes": delta}


def _projects(root, patch, replacement):
    inv, members = repository._snapshot(root)
    path, name = patch["target_path"], patch["target_function"]
    updated, _, _ = repo_patch._replace(members[path], path, name, replacement)
    plan = {"target": [path[:-3], name]}
    projects = {"baseline": repo_patch._modules(inv, members),
                "trial": repo_patch._modules(inv, {**members, path: updated})}
    return plan, projects, repo_optimization._design(plan, patch["origin"])


def _phase(record, phase, args, counts, seen, *, live):
    # Use the existing isolated worker and replay its exact pilot, warmup and output checks.
    if live:
        row = repo_optimization._run_series(phase, counts, *args)
        record["sessions"].append(row)
    else:
        row = record["sessions"][0 if phase == "calibration" else 1]
    repo_optimization._verify_series(row, phase, counts, *args, seen)
    pairs = []
    times = {}
    for step in row["samples"]:
        if step["kind"] == "measure":
            times[step["side"]] = step["ns"]
            if len(times) == 2:
                pairs.append(dict(load=step["load"], pair=step["pair"],
                                  order=head_to_head_order(step["pair"]),
                                  incumbent_ns=times["base"], challenger_ns=times["test"]))
                times.clear()
    return pairs


def _collect_live(record, root, replacement, image):
    plan, projects, design = _projects(root, record["patch"], replacement)
    args = (plan, projects, design, image)
    record["image_id"] = image
    counts, seen, memory = {}, set(), {}
    for side, project in projects.items():
        job = dict(side=side, project=project, action="workload", memory=True)
        result = docker._container(repo_verify._VERIFY_WORKER, json.dumps(job).encode())
        if result.status != "ok" or not result.cleanup_verified:
            raise ValueError("memory probe failed")
        reply = json.loads(result.stdout)
        if reply.get("status") != "ok" or reply.get("value") != repo_optimization._oracle("report"):
            raise ValueError("memory probe workload mismatch")
        memory[side + "_peak_bytes"] = reply.get("peak")
    cal = _phase(record, "calibration", args, counts, seen, live=True)
    stats = head_to_head_statistics(cal, "calibration", loads=repo_optimization.LOADS,
                                    protocol=ENTRY_REVIEW_PROTOCOL)
    ret = None
    if decide_entry_review(stats, None, None)["reason"] == "missing_retest":
        ret = _phase(record, "retest", args, counts, seen, live=True)
    return dict(schema=TIMING_SCHEMA, loads=list(repo_optimization.LOADS), memory=memory,
                snapshot_sha256=record["snapshot_sha256"], patch_sha256=record["patch_sha256"],
                calibration_raw=cal, retest_raw=ret)


def _verify_inputs(rec, root, patch_text):
    patch, ver = rec["patch"], rec["verification"]
    replacement = rec["replacement"].encode("utf8")
    repo_patch.validate_patch(root, patch, replacement, patch_text)
    if (digest(patch) != rec["patch_sha256"] or digest(ver) != rec["verify_sha256"]
            or ver.get("patch_sha256") != digest(patch) or ver["target"] != patch["target"]
            or ver["snapshot_sha256"] != rec["snapshot_sha256"] or ver["host_fallback_executed"] is not False
            or digest(_validate_memory(rec["memory"])) != digest(rec["memory"])):
        raise ValueError("review input binding mismatch")
    if ver["status"] != "verified":
        decision = {"rejected": "rejected", "inconclusive": "inconclusive"}.get(ver["status"])
        if not decision or rec["calibration"] or rec["decision"] != decision or rec["reason"] != ver["reason"]:
            raise ValueError("unverified candidate cannot be timed")
    else:
        repo_verify.check_verified(ver)
    origin = rec["timing_origin"]
    if origin == "live_docker" and rec["calibration"]:
        if ver.get("origin") == "synthetic_fixture" or len(rec["sessions"]) != (2 if rec["retest"] else 1):
            raise ValueError("inconsistent live timing evidence")
        args = (*_projects(root, patch, replacement), rec["image_id"])
        counts, seen = {}, set()
        for phase in ("calibration", "retest"):
            if rec[phase]:
                raw = _phase(rec, phase, args, counts, seen, live=False)
                if digest(raw) != digest(rec[phase]["raw"]):
                    raise ValueError("session trace mismatch")
    elif origin == "live_docker":
        if rec["reason"] != "measurement_failure" or rec["decision"] != "inconclusive":
            raise ValueError("missing live timing evidence")
    elif origin not in ("imported", "none") or rec["sessions"] or (origin == "none") != (rec["calibration"] is None):
        raise ValueError("inconsistent timing origin")


def build_entry_review(
    root: Path,
    patch_dir: Path,
    verify_dir: Path,
    *,
    timing_evidence: dict | None = None,
    live: bool = False,
    protocol: dict = ENTRY_REVIEW_PROTOCOL,
) -> tuple[dict, str]:
    """Assemble an EV-10 entry-level review record from verified EV-08 + EV-09 + timing evidence."""
    if live and timing_evidence is not None:
        raise ValueError("live and imported timing are mutually exclusive")
    bundle, patch_text, replacement = repo_patch.verify_patch_bundle(patch_dir, root)
    ver = repo_verify.verify_verification_bundle(verify_dir, root)
    patch_sha = digest(bundle)
    if ver["patch_sha256"] != patch_sha or ver["target"] != bundle["target"]:
        raise ValueError("verification bundle does not match patch bundle")

    replay_cmd = "python -m evolab repo entry-review <snapshot> --replay <review_dir>"
    record = {
        "schema": REVIEW_SCHEMA,
        "snapshot_sha256": bundle["snapshot_sha256"],
        "patch_sha256": patch_sha,
        "verify_sha256": digest(ver),
        "protocol": dict(protocol),
        "patch": bundle,
        "replacement": replacement.decode("utf8"),
        "verification": ver,
        "sessions": [],
        "timing_origin": "imported" if timing_evidence is not None and ver["status"] == "verified" else "none",
        "memory": _validate_memory(None),
        "calibration": None,
        "retest": None,
        "order_audit": None,
        "decision": "inconclusive",
        "reason": None,
        "failed_loads": [],
        "auto_apply": False,
        "replay_command": replay_cmd,
    }

    if ver["status"] == "rejected":
        record["decision"] = "rejected"
        record["reason"] = ver["reason"] or "oracle_mismatch"
        return record, patch_text

    if ver["status"] != "verified":
        record["decision"] = "inconclusive"
        record["reason"] = ver["reason"] or "runner_unavailable"
        return record, patch_text

    if live:
        probe = docker.DockerRunner().doctor()
        if probe.get("status") != "ready":
            record["decision"] = "inconclusive"
            record["reason"] = "runner_unavailable"
            return record, patch_text
        # An imported checksum alone cannot authorize timing. Run all correctness gates afresh.
        fresh = repo_verify.run_verification(root, patch_dir)
        if fresh["patch_sha256"] != patch_sha:
            raise ValueError("patch changed during review")
        record.update(verification=fresh, verify_sha256=digest(fresh))
        if fresh["status"] != "verified":
            record.update(decision=fresh["status"], reason=fresh["reason"])
            return record, patch_text
        repo_verify.check_verified(fresh)
        record["timing_origin"] = "live_docker"
        try:
            with benchmark.exclusive():
                timing_evidence = _collect_live(record, root, replacement, probe["image_id"])
        except (docker.Unavailable, OSError, ValueError):
            record["reason"] = "measurement_failure"
            return record, patch_text

    if timing_evidence is None:
        record["decision"] = "inconclusive"
        record["reason"] = "missing_retest"
        return record, patch_text

    if not isinstance(timing_evidence, dict) or timing_evidence.get("schema") != TIMING_SCHEMA:
        raise ValueError("invalid repo-entry-timing-v1 schema")
    if timing_evidence.get("snapshot_sha256") != bundle["snapshot_sha256"]:
        raise ValueError("timing evidence snapshot_sha256 mismatch")
    if timing_evidence.get("patch_sha256") != patch_sha:
        raise ValueError("timing evidence patch_sha256 mismatch")

    expected_loads = list(repo_optimization.LOADS)
    if timing_evidence.get("loads") != expected_loads:
        raise ValueError("timing evidence loads must match entry and guard workloads")

    record["memory"] = _validate_memory(timing_evidence.get("memory"))
    cal_raw = timing_evidence.get("calibration_raw")
    cal_stats = head_to_head_statistics(cal_raw, "calibration", loads=expected_loads, protocol=protocol)
    record["calibration"] = {"raw": cal_raw, "stats": cal_stats}

    ret_raw = timing_evidence.get("retest_raw")
    if ret_raw is None:
        verdict = decide_entry_review(cal_stats, None, None, protocol=protocol)
        record["order_audit"] = cal_stats["order_audit"]
        record.update(verdict)
        return record, patch_text

    ret_stats = head_to_head_statistics(ret_raw, "retest", loads=expected_loads, protocol=protocol)
    load_intervals = _per_load_intervals(ret_stats, protocol)
    record["retest"] = {"raw": ret_raw, "stats": ret_stats, "load_intervals": load_intervals}
    record["order_audit"] = ret_stats["order_audit"]
    verdict = decide_entry_review(cal_stats, ret_stats, load_intervals, protocol=protocol)
    record.update(verdict)
    return record, patch_text


def render_review_md(record: dict, patch_text: str) -> str:
    p = record["patch"]
    st = p["change_stats"]
    mem = record["memory"]
    dec = record["decision"]
    reason = record["reason"]
    lines = [
        "# EvoLab · 仓库入口级性能评审报告",
        f"计时来源 `{record['timing_origin']}`。导入数据只用于回放，不能证明本机加速。",
        "",
        f"**裁决：`{dec}`（{VERDICT_LABELS.get(dec, dec)}）· 自动写回：`{record['auto_apply']}`**",
        "",
        REASON_LABELS.get(reason, str(reason)),
        "",
        f"- 目标函数：`{p['target']}` · 来源：`{p['origin']}` · 修改理由：{p['reason']}",
        f"- 快照摘要：`{record['snapshot_sha256'][:16]}` · 补丁摘要：`{record['patch_sha256'][:16]}` · 复验摘要：`{record['verify_sha256'][:16]}`",
        f"- 改动规模：`{st['changed_files']}` 文件、`{st['changed_functions']}` 函数、`+{st['added_lines']} / -{st['removed_lines']}` 行（`{st['diff_bytes']}` 字节）",
        f"- 内存证据：原版峰值 `{mem['baseline_peak_bytes']}` B · 候选峰值 `{mem['trial_peak_bytes']}` B · 差值 `{mem['delta_bytes']}` B",
        "",
        "## 隔离正确性复验（EV-09）",
        "",
        f"- 状态：`{record['verification']['status']}` · 容器清理确认：`{record['verification']['cleanup_verified']}` · 原快照未改动：`{record['verification']['snapshot_unchanged']}`",
    ]
    if record["verification"].get("counterexample"):
        ce = record["verification"]["counterexample"]
        lines.append(f"- 反例摘要：`{ce.get('failure_kind')}`（用例 `{ce.get('case_index')}`）")

    lines.extend(["", "## 入口与保护负载证据"])
    if record.get("order_audit"):
        oa = record["order_audit"]
        lines.append(
            f"- 配对顺序核查：`verified={oa['verified']}` · 共 `{oa['total_pairs']}` 对"
            f"（偶对 `[incumbent, challenger]` `{oa['even_pairs']}` 对，奇对 `[challenger, incumbent]` `{oa['odd_pairs']}` 对）"
        )
    if record.get("calibration"):
        lines.extend(["", "### 原版同版校准", "", "| 负载 | 角色 | 中位比 | 相对 IQR |", "| --- | --- | ---: | ---: |"])
        for ld, ls in record["calibration"]["stats"]["loads"].items():
            role = "主路径" if ld in record["protocol"]["primary_loads"] else "保护负载"
            lines.append(f"| `{ld}` | {role} | {ls['median']:.3f}× | {ls['relative_iqr']:.2%} |")
    if record.get("retest"):
        rs = record["retest"]["stats"]
        li = record["retest"]["load_intervals"]
        lo, hi = rs["interval"]
        lines.extend([
            "", "### 入口与保护负载交替配对复测", "",
            f"- 综合几何平均：**G = {rs['G']:.3f}×**（95% 区间 `[{lo:.3f}, {hi:.3f}]`）· 最差负载：**{rs['worst']:.3f}×**",
            "", "| 负载 | 角色 | 中位比 | 95% 区间 | 相对 IQR |", "| --- | --- | ---: | --- | ---: |",
        ])
        for ld, ls in rs["loads"].items():
            role = "主路径" if ld in record["protocol"]["primary_loads"] else "保护负载"
            llo, lhi = li[ld]
            lines.append(f"| `{ld}` | {role} | {ls['median']:.3f}× | `[{llo:.3f}, {lhi:.3f}]` | {ls['relative_iqr']:.2%} |")
    if not record.get("retest"):
        lines.append("\n（未产出配对复测记录，见裁决理由。）")
    if record.get("failed_loads"):
        lines.append(f"\n- 未达标负载：`{', '.join(record['failed_loads'])}`")

    lines.extend([
        "",
        "## 最小差异 (`patch.diff`)",
        "",
        "```diff",
        patch_text.rstrip("\n"),
        "```",
        "",
        "## 未覆盖边界与风险说明",
        "",
        "- 仅覆盖已登记的 4 档代表性与保护负载及单函数改动范围；生产并发、外部 I/O 与未登记入口需人工复核。",
        "- 本系统不会自动写回源仓库或提交 Git 补丁。",
        "",
        "## 复查命令",
        "",
        "```powershell",
        record["replay_command"],
        "```",
    ])
    return "\n".join(lines) + "\n"


def render_review_html(record: dict, patch_text: str) -> str:
    p = record["patch"]
    st = p["change_stats"]
    mem = record["memory"]
    dec = record["decision"]
    reason = record["reason"]
    hdr_cls = "ok" if dec == "recommend_review" else ("rej" if dec == "rejected" else "stop")

    diff_html = []
    for ln in patch_text.splitlines():
        cls = "plus" if ln.startswith("+") else ("minus" if ln.startswith("-") else "")
        diff_html.append(f'<span class="{cls}">{escape(ln)}</span>')

    retest_rows = []
    g_text = "未计时"
    if record.get("retest"):
        rs = record["retest"]["stats"]
        li = record["retest"]["load_intervals"]
        g_text = f"{rs['G']:.3f}×"
        for ld, ls in rs["loads"].items():
            role = "主路径" if ld in record["protocol"]["primary_loads"] else "保护负载"
            llo, lhi = li[ld]
            width = min(100.0, max(5.0, ls["median"] / 4.0 * 100.0))
            bad = " bad" if ls["median"] < record["protocol"]["min_per_load"] or (
                ld in record["protocol"]["primary_loads"] and ls["median"] < record["protocol"]["min_primary"]
            ) else ""
            retest_rows.append(
                f"<tr><td><code>{escape(ld)}</code></td><td>{role}</td>"
                f"<td class=\"num\"><strong>{ls['median']:.3f}×</strong>"
                f"<div class=\"bar{bad}\"><div style=\"width:{width:.1f}%\"></div></div></td>"
                f"<td class=\"num\">[{llo:.3f}, {lhi:.3f}]</td>"
                f"<td class=\"num\">{ls['relative_iqr']:.2%}</td></tr>"
            )
    else:
        retest_rows.append('<tr><td colspan="5">未产出配对复测记录（见裁决理由）。</td></tr>')

    mem_text = (
        f"{mem['baseline_peak_bytes']:,} → {mem['trial_peak_bytes']:,} B"
        if mem["baseline_peak_bytes"] is not None and mem["trial_peak_bytes"] is not None
        else "未采集"
    )
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        f"<title>EvoLab · 入口级性能评审报告 · {escape(p['target'])}</title>"
        f"<style>{HTML_CSS}</style></head><body><main>"
        f"<header class=\"{hdr_cls}\"><small>{escape(p['origin'])} · {escape(p['target'])} · {escape(record['timing_origin'])} · 自动写回关闭</small>"
        f"<h1>{escape(VERDICT_LABELS.get(dec, dec))}</h1>"
        f"<p>{escape(REASON_LABELS.get(reason, str(reason)))}</p>"
        f"<small>裁决：{escape(dec)} · 原因：{escape(str(reason))} · 摘要：{escape(digest(record)[:16])}</small></header>"
        "<section><h2>01 · 核心指标与改动边界</h2><div class=\"kpis\">"
        f"<div class=\"kpi\"><small>综合几何均值 G</small><strong>{escape(g_text)}</strong></div>"
        f"<div class=\"kpi\"><small>改动规模</small><strong>+{st['added_lines']} / -{st['removed_lines']} 行</strong></div>"
        f"<div class=\"kpi\"><small>峰值内存</small><strong>{escape(mem_text)}</strong></div>"
        f"<div class=\"kpi\"><small>隔离复验</small><strong>{escape(record['verification']['status'])}</strong></div>"
        f"</div><p><strong>修改理由：</strong>{escape(p['reason'])}</p></section>"
        "<section><h2>02 · 入口与保护负载证据</h2>"
        "<table><thead><tr><th>负载</th><th>角色</th><th class=\"num\">中位加速比</th>"
        "<th class=\"num\">95% 区间</th><th class=\"num\">相对 IQR</th></tr></thead>"
        f"<tbody>{''.join(retest_rows)}</tbody></table></section>"
        "<section><h2>03 · 最小差异 (patch.diff)</h2>"
        f"<pre><code>{'\n'.join(diff_html)}</code></pre></section>"
        "<section><h2>04 · 复查命令</h2>"
        f"<pre><code>{escape(record['replay_command'])}</code></pre></section>"
        "</main></body></html>\n"
    )


def save_review(record: dict, patch_text: str, out_dir: Path, snapshot_root: Path | None = None) -> Path:
    out = out_dir.absolute()
    for part in (*out.parents, out):
        repository._check_path(part)
    if snapshot_root is not None and out.resolve().is_relative_to(snapshot_root.resolve()):
        raise ValueError("output must be outside snapshot")
    if out.exists():
        raise ValueError("output directory already exists")
    out.mkdir(parents=True, exist_ok=False)
    write_once(out / "review.json", record)
    (out / "checksum.txt").write_text(digest(record) + "\n", encoding="ascii", newline="\n")
    (out / "patch.diff").write_bytes(patch_text.encode("utf-8"))
    (out / "report.md").write_text(render_review_md(record, patch_text), encoding="utf-8", newline="\n")
    (out / "report.html").write_text(render_review_html(record, patch_text), encoding="utf-8", newline="\n")
    return out


def replay_review(review_dir: Path, snapshot_root: Path) -> tuple[dict, str]:
    """Verify checksum, snapshot binding, alternating pair audit, recomputed stats, and rendered reports."""
    r_file = review_dir / "review.json"
    c_file = review_dir / "checksum.txt"
    d_file = review_dir / "patch.diff"
    md_file = review_dir / "report.md"
    html_file = review_dir / "report.html"
    if not all(f.is_file() for f in (r_file, c_file, d_file, md_file, html_file)):
        raise ValueError("missing entry review files")

    rec = read_json(r_file)
    if digest(rec) != c_file.read_text(encoding="ascii").strip():
        raise ValueError("entry review checksum mismatch")
    if not isinstance(rec, dict) or rec.get("schema") != REVIEW_SCHEMA:
        raise ValueError("invalid entry review schema")
    if rec.get("auto_apply") is not False:
        raise ValueError("entry review cannot enable auto_apply")
    if digest(rec.get("protocol")) != digest(ENTRY_REVIEW_PROTOCOL):
        raise ValueError("entry review protocol mismatch")

    inv = repository.inspect(snapshot_root)
    if rec.get("snapshot_sha256") != inv["manifest_sha256"]:
        raise ValueError("entry review snapshot_sha256 mismatch")

    patch_text = d_file.read_bytes().decode("utf-8")
    from hashlib import sha256
    if sha256(patch_text.encode("utf-8")).hexdigest() != rec["patch"]["diff"]["unified_sha256"]:
        raise ValueError("entry review patch.diff sha256 mismatch")

    _verify_inputs(rec, snapshot_root, patch_text)
    expected_loads = list(repo_optimization.LOADS)
    proto = rec["protocol"]
    cal = rec.get("calibration")
    ret = rec.get("retest")

    if cal is None:
        if ret is not None or rec.get("decision") not in ("rejected", "inconclusive"):
            raise ValueError("invalid decision without calibration")
    else:
        cal_stats = head_to_head_statistics(cal["raw"], "calibration", loads=expected_loads, protocol=proto)
        if digest(cal_stats) != digest(cal.get("stats")):
            raise ValueError("entry review calibration stats mismatch")
        if ret is None:
            expected_dec = decide_entry_review(cal_stats, None, None, protocol=proto)
            if digest(cal_stats["order_audit"]) != digest(rec.get("order_audit")):
                raise ValueError("calibration order audit mismatch")
        else:
            ret_stats = head_to_head_statistics(ret["raw"], "retest", loads=expected_loads, protocol=proto)
            load_intervals = _per_load_intervals(ret_stats, proto)
            if digest(ret_stats) != digest(ret.get("stats")):
                raise ValueError("entry review retest stats mismatch")
            if digest(load_intervals) != digest(ret.get("load_intervals")):
                raise ValueError("entry review per-load intervals mismatch")
            if digest(ret_stats["order_audit"]) != digest(rec.get("order_audit")):
                raise ValueError("retest order audit mismatch")
            expected_dec = decide_entry_review(cal_stats, ret_stats, load_intervals, protocol=proto)
        if (
            rec.get("decision") != expected_dec["decision"]
            or rec.get("reason") != expected_dec["reason"]
            or rec.get("failed_loads") != expected_dec["failed_loads"]
        ):
            raise ValueError("entry review decision differs from recomputed paired statistics")

    if md_file.read_text(encoding="utf-8") != render_review_md(rec, patch_text):
        raise ValueError("entry review report.md mismatch")
    if html_file.read_text(encoding="utf-8") != render_review_html(rec, patch_text):
        raise ValueError("entry review report.html mismatch")
    return rec, patch_text


def configure(actions):
    p = actions.add_parser("entry-review", allow_abbrev=False, help="deliver or replay an entry-level performance review report")
    p.add_argument("snapshot", type=Path)
    p.add_argument("--patch", type=Path, help="EV-08 patch bundle directory")
    p.add_argument("--verify-dir", type=Path, help="EV-09 verification directory")
    p.add_argument("--timing-evidence", type=Path, help="repo-entry-timing-v1 JSON")
    p.add_argument("--live", action="store_true", help="collect live paired entry timing inside Docker")
    p.add_argument("--replay", type=Path, help="verify an exported entry review directory offline")
    p.add_argument("--out", type=Path, help="new output directory outside snapshot")


def execute(args):
    if args.replay is not None:
        rec, patch_text = replay_review(args.replay, args.snapshot)
        if args.out is not None:
            save_review(rec, patch_text, args.out, args.snapshot)
        print(json.dumps({"decision": rec["decision"], "reason": rec["reason"], "checksum": digest(rec)}, ensure_ascii=False, indent=2))
        return 0
    if args.patch is None or args.verify_dir is None or args.out is None:
        raise ValueError("entry-review requires --patch, --verify-dir, and --out")
    timing = read_json(args.timing_evidence) if args.timing_evidence is not None else None
    rec, patch_text = build_entry_review(
        args.snapshot, args.patch, args.verify_dir, timing_evidence=timing, live=args.live,
    )
    save_review(rec, patch_text, args.out, args.snapshot)
    print(json.dumps({"decision": rec["decision"], "reason": rec["reason"], "report": str(args.out / "report.html")}, ensure_ascii=False, indent=2))
    if rec["decision"] in ("recommend_review", "keep_original"):
        return 0
    if rec["decision"] == "rejected":
        return 1
    return 2

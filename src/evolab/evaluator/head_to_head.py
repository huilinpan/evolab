"""EV-05: Independent incumbent-vs-challenger isolated paired retest and tamper-evident replay.

Always verifies correctness first, calibrates incumbent same-source stability,
alternates execution order on every pair, and keeps the incumbent unless the
challenger proves a reliable speedup exceeding the pre-locked practical margin.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from uuid import uuid4

from evolab.agent.model import source_ast
from evolab.benchmarks.tasks import TASKS, load_task
from evolab.contracts import Candidate, ExecutionResult, digest
from evolab.evaluator.judge import counterexample_from_verdict, judge
from evolab.evaluator.paired import (
    HEAD_TO_HEAD_PROTOCOL,
    LOADS,
    decide_head_to_head,
    fingerprints,
    head_to_head_order,
    head_to_head_statistics,
    repeats,
)
from evolab.evidence import read_json, write_once
from evolab.runner.docker import DockerRunner, IMAGE, OPTIONS, worker_for
from evolab.runner.session import CleanupFailure, Rejected, Unavailable, session

SCHEMA_VERSION = "evolab-head-to-head-v1"

REASON_LABELS = {
    "reliable_speedup": "挑战者通过正确性与校准门禁，几何平均加速、最差负载和 95% 区间下界均达标，建议替换现任。",
    "identical_source": "挑战者源码与现任完全一致，保留现任。",
    "below_practical_threshold": "挑战者相对现任的几何平均加速未达到预先锁定的实用差距门槛，保留现任。",
    "load_regression": "挑战者在至少一档负载上相对现任出现退化，保留现任。",
    "unreliable_interval": "95% 分层重采样区间下界未超过 1.0×，性能差距不可靠，保留现任。",
    "calibration_noise_exceeded": "现任同版校准波动超限，测量环境不稳定，记为无法判定并保留现任。",
    "retest_noise_exceeded": "配对复测波动超过稳定性上限，记为无法判定并保留现任。",
    "runner_unavailable": "隔离执行环境不可用，未在宿主机运行候选，记为无法判定。",
    "incumbent_ineligible": "现任版本未通过正确性门禁，无法开展配对复测，记为无法判定。",
    "measurement_interrupted": "配对测量期间发生运行错误、超时或容器传输中断，记为无法判定。",
    "cleanup_failed": "容器清理未确认，记为无法判定。",
    "challenger_static_rejected": "挑战者未通过静态 AST 检查，已拒绝且未发起计时。",
    "challenger_gate_rejected": "挑战者未通过正确性门禁，已拒绝且未发起计时。",
}


def _collect_phase(phase: str, task: str, groups: dict, pilots: dict, inc_src: str, chl_src: str, protocol: dict) -> dict:
    """Measure one phase (calibration or retest) in two isolated containers with alternating order."""
    raw = []
    warmups = {load: [] for load in LOADS}
    samples = []
    sessions = []
    cleanup = []

    def make_session(code):
        return session(code) if task == "D01" else session(code, task=task)

    try:
        with make_session(inc_src) as inc_client:
            sessions.append(inc_client.name)
            cleanup.append(True)
            with make_session(chl_src) as chl_client:
                sessions.append(chl_client.name)
                cleanup.append(True)
                sides = {"incumbent": inc_client, "challenger": chl_client}
                for load in LOADS:
                    if load not in pilots:
                        pilot_ns = inc_client.measure(groups[load])
                        if type(pilot_ns) is not int or pilot_ns <= 0:
                            raise ValueError("invalid pilot duration")
                        pilots[load] = pilot_ns
                        samples.append({"step": ["incumbent", "pilot", phase, load, 0, 1], "ns": pilot_ns})
                    count = repeats(pilots[load])
                    batch_cases = groups[load] * count
                    for w_idx in range(protocol["warmups"]):
                        w_order = head_to_head_order(w_idx)
                        w_vals = {}
                        for side in w_order:
                            ns = sides[side].measure(batch_cases)
                            samples.append({"step": [side, "warmup", phase, load, w_idx, count], "ns": ns})
                            w_vals[side + "_ns"] = ns
                        warmups[load].append({"order": w_order, **w_vals})
                    for p_idx in range(protocol["pairs"][phase]):
                        p_order = head_to_head_order(p_idx)
                        p_vals = {}
                        for side in p_order:
                            ns = sides[side].measure(batch_cases)
                            samples.append({"step": [side, "pair", phase, load, p_idx, count], "ns": ns})
                            p_vals[side + "_ns"] = ns
                        raw.append({"load": load, "pair": p_idx, "order": p_order, **p_vals})
    except CleanupFailure as exc:
        if cleanup:
            cleanup[-1] = False
        return {
            "state": "cleanup_failed",
            "error": str(exc)[:200],
            "sessions": sessions,
            "cleanup_verified": cleanup,
            "samples": samples,
            "raw": [],
            "warmups": {},
        }
    except (Rejected, Unavailable, OSError, ValueError) as exc:
        return {
            "state": "interrupted",
            "error": str(exc)[:200],
            "sessions": sessions,
            "cleanup_verified": cleanup,
            "samples": samples,
            "raw": [],
            "warmups": {},
        }

    return {
        "state": "complete",
        "sessions": sessions,
        "cleanup_verified": cleanup,
        "samples": samples,
        "raw": raw,
        "warmups": warmups,
    }


def _gate_candidate(runner: DockerRunner, cand: Candidate, cases, *, task: str, public_ids: set[str]) -> dict:
    execution = runner.execute(cand, cases)
    if execution.status == "runner_unavailable":
        return {"status": "runner_unavailable", "execution": execution.model_dump(), "counterexample": None}
    if not execution.cleanup_verified:
        return {"status": "cleanup_failed", "execution": execution.model_dump(), "counterexample": None}
    verdict = judge(execution, cases)
    ce = counterexample_from_verdict(verdict, cases, task=task, public_ids=public_ids)
    return {"status": verdict.status, "execution": execution.model_dump(), "counterexample": ce}


def run_comparison(
    task: str,
    incumbent_source: str,
    challenger_source: str,
    *,
    incumbent_id: str = "incumbent",
    challenger_id: str = "challenger",
    runner: DockerRunner | None = None,
    protocol: dict = HEAD_TO_HEAD_PROTOCOL,
) -> dict:
    """Execute an isolated, auditable incumbent-vs-challenger paired comparison."""
    if task not in TASKS:
        raise ValueError(f"unsupported task: {task!r}")
    source_ast(incumbent_source, task)

    spec, cases, groups = load_task(task)
    public_ids = {c.id for c in spec.examples}
    inc_cand = Candidate(id=incumbent_id, source=incumbent_source)
    chl_cand = Candidate(id=challenger_id, source=challenger_source)

    record = {
        "schema": SCHEMA_VERSION,
        "id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ-") + uuid4().hex[:8],
        "task": task,
        "protocol": dict(protocol),
        "inputs": fingerprints(groups),
        "worker": digest(worker_for(task)),
        "image": IMAGE,
        "options": OPTIONS,
        "incumbent": {"id": inc_cand.id, "sha256": inc_cand.sha256},
        "challenger": {"id": chl_cand.id, "sha256": chl_cand.sha256},
        "identical_source": incumbent_source == challenger_source,
        "environment": None,
        "gates": {},
        "challenger_counterexample": None,
        "pilots": {},
        "calibration": None,
        "retest": None,
        "order_audit": None,
        "summary": None,
    }

    try:
        source_ast(challenger_source, task)
    except (SyntaxError, ValueError, RecursionError, OverflowError) as exc:
        record["gates"]["challenger"] = {"status": "invalid_source", "detail": str(exc)[:160]}
        record["summary"] = {
            "decision": "challenger_rejected",
            "winner": "incumbent",
            "reason": "challenger_static_rejected",
            "failed_loads": [],
        }
        return record

    active_runner = runner or DockerRunner()
    env = active_runner.doctor()
    record["environment"] = env
    if env.get("status") != "ready":
        record["summary"] = {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": "runner_unavailable",
            "failed_loads": [],
        }
        return record

    inc_gate = _gate_candidate(active_runner, inc_cand, cases, task=task, public_ids=public_ids)
    record["gates"]["incumbent"] = {"status": inc_gate["status"], "container": inc_gate["execution"].get("container", ""),
                                    "cleanup_verified": inc_gate["execution"].get("cleanup_verified", False)}
    if inc_gate["status"] != "eligible":
        record["summary"] = {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": "incumbent_ineligible",
            "failed_loads": [],
        }
        return record

    chl_gate = _gate_candidate(active_runner, chl_cand, cases, task=task, public_ids=public_ids)
    record["gates"]["challenger"] = {"status": chl_gate["status"], "container": chl_gate["execution"].get("container", ""),
                                     "cleanup_verified": chl_gate["execution"].get("cleanup_verified", False)}
    if chl_gate["status"] in ("runner_unavailable", "cleanup_failed"):
        record["summary"] = {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": chl_gate["status"],
            "failed_loads": [],
        }
        return record
    if chl_gate["status"] != "eligible":
        record["challenger_counterexample"] = chl_gate["counterexample"]
        record["summary"] = {
            "decision": "challenger_rejected",
            "winner": "incumbent",
            "reason": "challenger_gate_rejected",
            "failed_loads": [],
            "gate_status": chl_gate["status"],
        }
        return record

    pilots: dict[str, int] = {}
    cal_run = _collect_phase("calibration", task, groups, pilots, incumbent_source, incumbent_source, protocol)
    record["pilots"] = dict(pilots)
    if cal_run["state"] != "complete":
        record["calibration"] = cal_run
        record["summary"] = {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": "cleanup_failed" if cal_run["state"] == "cleanup_failed" else "measurement_interrupted",
            "failed_loads": [],
        }
        return record

    cal_stats = head_to_head_statistics(cal_run["raw"], "calibration", protocol=protocol)
    record["calibration"] = {**cal_run, "stats": cal_stats}
    cal_check = decide_head_to_head(cal_stats, None, identical=record["identical_source"], protocol=protocol)
    if cal_check["reason"] == "calibration_noise_exceeded":
        record["order_audit"] = cal_stats["order_audit"]
        record["summary"] = cal_check
        return record

    if record["identical_source"]:
        record["order_audit"] = cal_stats["order_audit"]
        record["summary"] = {
            "decision": "keep_incumbent",
            "winner": "incumbent",
            "reason": "identical_source",
            "failed_loads": [],
        }
        return record

    ret_run = _collect_phase("retest", task, groups, pilots, incumbent_source, challenger_source, protocol)
    if ret_run["state"] != "complete":
        record["retest"] = ret_run
        record["summary"] = {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": "cleanup_failed" if ret_run["state"] == "cleanup_failed" else "measurement_interrupted",
            "failed_loads": [],
        }
        return record

    ret_stats = head_to_head_statistics(ret_run["raw"], "retest", protocol=protocol)
    record["retest"] = {**ret_run, "stats": ret_stats}
    record["order_audit"] = ret_stats["order_audit"]
    decision = decide_head_to_head(cal_stats, ret_stats, identical=False, protocol=protocol)
    decision.update(G=ret_stats["G"], worst=ret_stats["worst"], interval=ret_stats["interval"])
    record["summary"] = decision
    return record


def verify_record(record: dict) -> dict:
    """Strictly recompute calibration, alternating order audit, retest stats, and decision."""
    if not isinstance(record, dict) or record.get("schema") != SCHEMA_VERSION:
        raise ValueError("invalid head-to-head archive schema")
    protocol = record.get("protocol")
    if not isinstance(protocol, dict) or digest(protocol) != digest(HEAD_TO_HEAD_PROTOCOL):
        raise ValueError("head-to-head protocol mismatch")
    task = record.get("task")
    if task not in TASKS:
        raise ValueError("unsupported task in head-to-head archive")
    _, _, groups = load_task(task)
    if record.get("inputs") != fingerprints(groups):
        raise ValueError("head-to-head workload fingerprints mismatch")

    inc_sha = record.get("incumbent", {}).get("sha256")
    chl_sha = record.get("challenger", {}).get("sha256")
    if not isinstance(inc_sha, str) or not isinstance(chl_sha, str):
        raise ValueError("missing candidate sha256")
    if record.get("identical_source") != (inc_sha == chl_sha):
        raise ValueError("inconsistent identical_source flag")

    cal = record.get("calibration")
    ret = record.get("retest")
    summary = record.get("summary")
    if not isinstance(summary, dict) or "decision" not in summary:
        raise ValueError("missing summary decision")

    from evolab.evaluator.paired import verify_traces
    verify_traces(record, LOADS, worker=worker_for(task), image=IMAGE, options=OPTIONS)
    if cal is not None:
        if record.get("environment", {}).get("status") != "ready":
            raise ValueError("timing without environment probe")
        for side in ("incumbent", "challenger"):
            gate = record.get("gates", {}).get(side, {})
            if gate.get("status") != "eligible" or gate.get("cleanup_verified") is not True or not gate.get("container"):
                raise ValueError("timing without eligible isolated candidates")
    if cal is None:
        if summary.get("winner") != "incumbent":
            raise ValueError("cannot promote an unmeasured challenger")
        if ret is not None:
            raise ValueError("retest cannot exist without calibration")
        if summary["decision"] not in ("challenger_rejected", "inconclusive"):
            raise ValueError("invalid decision without calibration")
        return record

    if cal.get("state") != "complete":
        if ret is not None or summary["decision"] != "inconclusive":
            raise ValueError("incomplete calibration must produce inconclusive")
        return record

    cal_stats = head_to_head_statistics(cal["raw"], "calibration", protocol=protocol)
    if digest(cal_stats) != digest(cal.get("stats")):
        raise ValueError("calibration statistics mismatch")

    if ret is None:
        expected = decide_head_to_head(cal_stats, None, identical=record["identical_source"], protocol=protocol)
        if record["identical_source"] and expected["reason"] != "calibration_noise_exceeded":
            expected = {
                "decision": "keep_incumbent",
                "winner": "incumbent",
                "reason": "identical_source",
                "failed_loads": [],
            }
        if digest(expected) != digest(summary):
            raise ValueError("decision differs from calibration evidence")
        if digest(cal_stats["order_audit"]) != digest(record.get("order_audit")):
            raise ValueError("calibration order audit mismatch")
        return record

    if ret.get("state") != "complete":
        if summary["decision"] != "inconclusive":
            raise ValueError("incomplete retest must produce inconclusive")
        return record

    ret_stats = head_to_head_statistics(ret["raw"], "retest", protocol=protocol)
    if digest(ret_stats) != digest(ret.get("stats")):
        raise ValueError("retest statistics mismatch")
    if digest(ret_stats["order_audit"]) != digest(record.get("order_audit")):
        raise ValueError("retest order audit mismatch")

    expected = decide_head_to_head(cal_stats, ret_stats, identical=record["identical_source"], protocol=protocol)
    expected.update(G=ret_stats["G"], worst=ret_stats["worst"], interval=ret_stats["interval"])
    if digest(expected) != digest(summary):
        raise ValueError("head-to-head decision differs from recomputed paired statistics")
    return record


def render(record: dict) -> str:
    """Render a concise, auditable Markdown report for an incumbent-vs-challenger comparison."""
    s = record["summary"]
    reason = s["reason"]
    lines = [
        f"# EvoLab · 现任 vs 挑战者独立配对复测 · {record['task']}",
        "",
        f"**裁决：`{s['decision']}` · 保留版本：`{s['winner']}`**",
        "",
        REASON_LABELS.get(reason, reason),
        "",
        f"- 运行编号 `{record['id']}` · 协议版本 `v{record['protocol']['version']}`",
        f"- 现任 `{record['incumbent']['id']}` (`{record['incumbent']['sha256'][:12]}`) vs 挑战者 `{record['challenger']['id']}` (`{record['challenger']['sha256'][:12]}`)",
        f"- 预设门槛：几何平均 G ≥ `{record['protocol']['min_geomean']:.2f}×`，最差负载 ≥ `{record['protocol']['min_per_load']:.2f}×`，95% 区间下界 > `1.00×`",
        f"- 噪声控制：校准中位比 `[{record['protocol']['noise_range'][0]:.2f}, {record['protocol']['noise_range'][1]:.2f}]`，校准相对 IQR ≤ `{record['protocol']['max_calibration_relative_iqr']:.0%}`，复测相对 IQR ≤ `{record['protocol']['max_retest_relative_iqr']:.0%}`",
    ]
    if record.get("order_audit"):
        oa = record["order_audit"]
        lines.append(
            f"- 配对顺序核查：`verified={oa['verified']}` · 共 `{oa['total_pairs']}` 对"
            f"（偶对 `[incumbent, challenger]` `{oa['even_pairs']}` 对，奇对 `[challenger, incumbent]` `{oa['odd_pairs']}` 对）"
        )
    if record.get("challenger_counterexample"):
        ce = record["challenger_counterexample"]
        if ce.get("replayable"):
            lines.extend(["", "## 挑战者公开反例（门禁拒绝，未计时）", "", f"- 用例 `{ce['case_id']}` · 状态 `{ce['observed_status']}` · 首错索引 `{ce['first_diff_index']}`"])
        else:
            lines.extend(["", "## 挑战者门禁失败（隐藏用例已脱敏，未计时）"])

    cal = record.get("calibration")
    if cal and cal.get("state") == "complete":
        lines.extend(["", "## 现任同版校准", "", "| 负载 | 中位比 | 相对 IQR | 偶对中位 | 奇对中位 |", "| --- | ---: | ---: | ---: | ---: |"])
        for load, st in cal["stats"]["loads"].items():
            lines.append(f"| {load} | {st['median']:.3f}× | {st['relative_iqr']:.2%} | {st['even_median']:.3f}× | {st['odd_median']:.3f}× |")

    ret = record.get("retest")
    if ret and ret.get("state") == "complete":
        st = ret["stats"]
        lo, hi = st["interval"]
        lines.extend([
            "", "## 现任 vs 挑战者交替配对复测", "",
            f"几何平均 **G = {st['G']:.3f}×** · 最差负载 **{st['worst']:.3f}×** · 95% 分层重采样区间 **`[{lo:.3f}, {hi:.3f}]`**。",
            "", "| 负载 | 中位比 (现任/挑战者) | 相对 IQR | 偶对中位 | 奇对中位 |", "| --- | ---: | ---: | ---: | ---: |",
        ])
        for load, ls in st["loads"].items():
            lines.append(f"| {load} | {ls['median']:.3f}× | {ls['relative_iqr']:.2%} | {ls['even_median']:.3f}× | {ls['odd_median']:.3f}× |")

    if s.get("failed_loads"):
        lines.extend(["", f"受影响负载：`{', '.join(s['failed_loads'])}`"])
    return "\n".join(lines) + "\n"


def save(record: dict, out_dir: Path) -> Path:
    if out_dir.exists():
        raise ValueError("output directory already exists")
    checked = verify_record(record)
    out_dir.mkdir(parents=True, exist_ok=False)
    write_once(out_dir / "head_to_head.json", checked)
    (out_dir / "checksum.txt").write_text(digest(checked) + "\n", encoding="ascii", newline="\n")
    (out_dir / "report.md").write_text(render(checked), encoding="utf-8", newline="\n")
    return out_dir


def replay(folder: Path) -> dict:
    archive = folder / "head_to_head.json" if folder.is_dir() else folder
    checksum_file = archive.parent / "checksum.txt"
    if not archive.is_file() or not checksum_file.is_file():
        raise ValueError("missing head-to-head archive or checksum")
    raw = read_json(archive)
    if digest(raw) != checksum_file.read_text(encoding="ascii").strip():
        raise ValueError("head-to-head checksum mismatch")
    return verify_record(raw)

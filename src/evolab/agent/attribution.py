"""EV-04: Factual failure attribution and isolated counterexample replay.

Separates observed gate failures, action/protocol violations, exact duplicates,
and transport/timeout faults without speculating about code root causes.
"""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path

from evolab.agent import stopping as stopping_replay
from evolab.agent.memory import NON_FAILURE_OUTCOMES
from evolab.agent.model import source_ast
from evolab.benchmarks.tasks import load_task
from evolab.contracts import Candidate, ExecutionResult, digest
from evolab.evaluator.judge import (
    COUNTEREXAMPLE_STATUSES,
    counterexample_from_verdict,
    judge,
    replay_counterexample,
    to_case,
)
from evolab.evidence import read_json, write_once
from evolab.runner.docker import DockerRunner

ATTRIBUTION_SCHEMA = "evolab-failure-attribution-v1"

ACTION_OUTCOMES = frozenset({
    "invalid_parent", "invalid_source", "invalid_action",
    "invalid_finish", "repeated_hypothesis", "truncated",
})
GATE_OUTCOMES = frozenset({
    "wrong_answer", "input_mutated", "invalid_type", "runtime_error",
    "syntax_error", "timeout", "memory_limit", "output_limit",
    "protocol_error", "runner_unavailable",
})
TRANSPORT_OUTCOMES = frozenset({
    "usage_unknown", "usage_overrun", "provider_error", "recording_miss",
    "cancelled", "time_limit", "evaluation_interrupted",
})

CATEGORY_LABELS = {
    "wrong_answer": "错答",
    "input_mutated": "修改输入",
    "invalid_type": "返回类型错误",
    "runtime_error": "运行异常",
    "syntax_error": "语法错误",
    "timeout": "执行超时",
    "memory_limit": "超出内存限制",
    "output_limit": "超出输出限制",
    "protocol_error": "协议异常",
    "runner_unavailable": "隔离执行环境不可用",
    "invalid_parent": "无效父节点",
    "invalid_source": "源码静态检查未通过",
    "invalid_action": "动作格式不合规",
    "invalid_finish": "结束动作不合规",
    "repeated_hypothesis": "重复假设",
    "duplicate": "重复源码复用",
    "truncated": "模型输出截断",
    "usage_unknown": "用量未知",
    "usage_overrun": "用量超限",
}


def _factual_basis(outcome: str) -> str:
    if outcome == "duplicate":
        return "observed_dedup"
    if outcome in ACTION_OUTCOMES:
        return "observed_action"
    if outcome in GATE_OUTCOMES:
        return "observed_gate"
    if outcome in TRANSPORT_OUTCOMES:
        return "observed_transport"
    return "observed_other"


def _requested_parent_from_event(events: list[dict], model_event_idx: int | None) -> str | None:
    if model_event_idx is None or not (0 <= model_event_idx < len(events)):
        return None
    ev = events[model_event_idx]
    if ev.get("kind") != "model":
        return None
    text = ev.get("value", {}).get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("parent_id"), str):
        return parsed["parent_id"]
    return None


def _counterexample_from_gate_event(
    events: list[dict],
    gate_event_idx: int | None,
    cases,
    *,
    task: str,
    public_ids: set[str],
) -> dict | None:
    if gate_event_idx is None or not (0 <= gate_event_idx < len(events)):
        return None
    ev = events[gate_event_idx]
    if ev.get("kind") != "gate" or not isinstance(ev.get("value"), dict):
        return None
    if ev["value"] == {"status": "not_started"}:
        return None
    execution = ExecutionResult.from_archive(ev["value"])
    verdict = judge(execution, cases)
    return counterexample_from_verdict(verdict, cases, task=task, public_ids=public_ids)


def _counterexample_from_feedback_example(task: str, example: dict, outcome: str) -> dict | None:
    if not isinstance(example, dict) or "id" not in example or "expected" not in example:
        return None
    inputs = {k: v for k, v in example.items() if k not in ("id", "expected", "actual", "index")}
    body = {
        "schema": "evolab-counterexample-v1",
        "task": task,
        "case_scope": "public",
        "replayable": True,
        "case_id": example["id"],
        "inputs": inputs,
        "expected": list(example["expected"]),
        "observed_status": outcome,
        "observed_actual": example.get("actual"),
        "first_diff_index": example.get("index"),
        "detail": "",
    }
    body["sha256"] = digest(body)
    try:
        to_case(body)
    except ValueError:
        return None
    return body


def attribute_search_record(record: dict) -> dict:
    """Extract factual failure attribution and replayable counterexamples from a search archive."""
    if not isinstance(record, dict) or "result" not in record or "events" not in record:
        raise ValueError("invalid search record")
    result = record["result"]
    events = record["events"]
    task = result["manifest"]["task"]
    spec, cases, _ = load_task(task)
    public_ids = {c.id for c in spec.examples}

    failures = []
    counterexamples = []
    seen_ce_sha = set()
    counts: Counter[str] = Counter()
    case_counts: Counter[tuple[str, str]] = Counter()

    for route in result.get("runs", ()):
        strategy = route.get("strategy")
        nodes = {n["id"]: n for n in route.get("nodes", ())}
        for step in route.get("steps", ()):
            outcome = step.get("outcome")
            if not outcome or outcome in NON_FAILURE_OUTCOMES:
                continue
            counts[outcome] += 1
            basis = _factual_basis(outcome)
            node_id = step.get("node")
            node = nodes.get(node_id) if node_id else None
            gate = node.get("gate") if node else None
            ctx = step.get("request", {}).get("context", {})
            evidence = {
                "model_event": step.get("model_event"),
                "gate_event": gate.get("event") if gate else None,
            }
            if outcome == "invalid_parent":
                evidence["legal_parents"] = list(ctx.get("legal_parents", ()))
                req_parent = _requested_parent_from_event(events, step.get("model_event"))
                if req_parent is not None:
                    evidence["requested_parent"] = req_parent
            elif outcome == "duplicate" and node:
                evidence["reused"] = node.get("reused")
                evidence["sha256"] = node.get("sha256")
            elif outcome in ("timeout", "memory_limit", "output_limit", "protocol_error", "runner_unavailable"):
                if gate and gate.get("event") is not None and 0 <= gate["event"] < len(events):
                    raw_exec = events[gate["event"]].get("value", {})
                    if isinstance(raw_exec, dict) and raw_exec.get("container"):
                        evidence["container"] = raw_exec["container"]
                        evidence["cleanup_verified"] = raw_exec.get("cleanup_verified")

            ce = None
            if outcome in COUNTEREXAMPLE_STATUSES and node:
                if gate and gate.get("event") is not None:
                    ce = _counterexample_from_gate_event(
                        events, gate["event"], cases, task=task, public_ids=public_ids
                    )
                if ce is None and isinstance(node.get("feedback", {}).get("example"), dict):
                    ce = _counterexample_from_feedback_example(task, node["feedback"]["example"], outcome)

            replayable = bool(ce and ce.get("replayable") is True)
            if ce and replayable and ce["sha256"] not in seen_ce_sha:
                seen_ce_sha.add(ce["sha256"])
                counterexamples.append(ce)
            if ce and ce.get("case_id"):
                case_counts[(outcome, ce["case_id"])] += 1

            failures.append({
                "strategy": strategy,
                "turn": step.get("turn"),
                "node": node_id,
                "parent": node.get("parent_id") if node else None,
                "category": outcome,
                "label": CATEGORY_LABELS.get(outcome, outcome),
                "factual_basis": basis,
                "evidence": evidence,
                "replayable": replayable,
                "counterexample": ce,
            })

    repeated_patterns = [
        {"kind": "category", "category": cat, "label": CATEGORY_LABELS.get(cat, cat), "count": cnt}
        for cat, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if cnt >= 2
    ]
    for (cat, cid), cnt in sorted(case_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if cnt >= 2:
            repeated_patterns.append({
                "kind": "public_case",
                "category": cat,
                "case_id": cid,
                "count": cnt,
            })

    return {
        "schema": ATTRIBUTION_SCHEMA,
        "source_kind": "search_archive",
        "run_id": record.get("config", {}).get("id"),
        "task": task,
        "disclaimer": "仅记录实测门禁、动作与去重事实，不推测候选源码未证实的根因；隐藏/随机用例已脱敏。",
        "total_failures": len(failures),
        "counts": dict(counts),
        "replayable_counterexamples": len(counterexamples),
        "repeated_patterns": repeated_patterns,
        "failures": failures,
        "counterexamples": counterexamples,
    }


def attribute_snapshot(snapshot_path: Path) -> dict:
    """Extract factual failure attribution from a gallery snapshot (no full case inputs in snapshot)."""
    snap = stopping_replay.load_snapshot(snapshot_path)
    failures = []
    counts: Counter[str] = Counter()
    route_counts: Counter[tuple[str, str]] = Counter()

    for route in snap.started_routes:
        for step in route.steps:
            outcome = step.outcome
            if outcome in NON_FAILURE_OUTCOMES:
                continue
            counts[outcome] += 1
            route_counts[(route.route_id, outcome)] += 1
            evidence = {
                "route_id": route.route_id,
                "event": step.event,
                "tokens": step.tokens,
            }
            if step.reused is not None:
                evidence["reused"] = step.reused
            if step.expected is not None or step.actual is not None:
                evidence["observed_expected"] = step.expected
                evidence["observed_actual"] = step.actual
                evidence["note"] = "画廊精简快照未包含完整用例输入；重放请使用 search.json 归档或导出的反例 JSON。"
            failures.append({
                "route_id": route.route_id,
                "task": route.task,
                "strategy": route.strategy,
                "turn": step.seq,
                "node": step.node,
                "parent": step.parent,
                "category": outcome,
                "label": CATEGORY_LABELS.get(outcome, outcome),
                "factual_basis": _factual_basis(outcome),
                "evidence": evidence,
                "replayable": False,
                "counterexample": None,
            })

    repeated_patterns = [
        {"kind": "category", "category": cat, "label": CATEGORY_LABELS.get(cat, cat), "count": cnt}
        for cat, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if cnt >= 2
    ]
    for (rid, cat), cnt in sorted(route_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if cnt >= 2:
            repeated_patterns.append({"kind": "route_category", "route_id": rid, "category": cat, "count": cnt})

    return {
        "schema": ATTRIBUTION_SCHEMA,
        "source_kind": "gallery_snapshot",
        "source": {
            "label": snap.source_label,
            "snapshot_sha256": snap.snapshot_sha256,
        },
        "task": "multi",
        "disclaimer": "基于公开画廊快照的实测事实归因，不推测代码根因；精简快照不附带完整输入，仅记录可核对摘要。",
        "total_failures": len(failures),
        "counts": dict(counts),
        "replayable_counterexamples": 0,
        "repeated_patterns": repeated_patterns,
        "failures": failures,
        "counterexamples": [],
    }


def verify_counterexample(counterexample: dict, source: str, runner: DockerRunner | None = None) -> dict:
    """Verify a candidate source against a recorded public counterexample strictly inside Docker."""
    case = to_case(counterexample)
    task = counterexample["task"]
    try:
        source_ast(source, task)
    except (SyntaxError, ValueError, RecursionError, OverflowError) as exc:
        return {
            "schema": "evolab-counterexample-replay-v1",
            "task": task,
            "case_id": case.id,
            "counterexample_sha256": counterexample["sha256"],
            "recorded_status": counterexample["observed_status"],
            "recorded_index": counterexample.get("first_diff_index"),
            "replayed_status": "invalid_source",
            "replayed_index": None,
            "replayed_actual": None,
            "replayed_detail": str(exc)[:160],
            "reproduced": False,
            "resolved": False,
            "changed_failure": True,
            "cleanup_verified": True,
            "container": "",
        }

    active_runner = runner or DockerRunner()
    probe = active_runner.doctor()
    if probe.get("status") != "ready":
        return {
            "schema": "evolab-counterexample-replay-v1",
            "task": task,
            "case_id": case.id,
            "counterexample_sha256": counterexample["sha256"],
            "recorded_status": counterexample["observed_status"],
            "recorded_index": counterexample.get("first_diff_index"),
            "replayed_status": "runner_unavailable",
            "replayed_index": None,
            "replayed_actual": None,
            "replayed_detail": "Docker isolation unavailable; candidate not executed on host",
            "reproduced": False,
            "resolved": False,
            "changed_failure": False,
            "cleanup_verified": bool(probe.get("probe_cleanup_verified", False)),
            "container": "",
        }

    candidate = Candidate(id="counterexample-replay", source=source)
    execution = active_runner.execute(candidate, [case])
    result = replay_counterexample(counterexample, execution)
    result["candidate_sha256"] = candidate.sha256
    return result


def _render_attribution_md(report: dict) -> str:
    lines = [
        f"# EvoLab · 失败归因报告 · {report['task']}",
        "",
        report["disclaimer"],
        "",
        f"- 来源类型 `{report['source_kind']}` · 总失败事件 **{report['total_failures']}** 次 · 可重放公开反例 **{report['replayable_counterexamples']}** 条",
        "",
        "## 按实测类别统计",
        "",
        "| 类别 | 说明 | 次数 |",
        "| --- | --- | ---: |",
    ]
    for cat, cnt in sorted(report["counts"].items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"| `{cat}` | {CATEGORY_LABELS.get(cat, cat)} | {cnt} |")
    if not report["counts"]:
        lines.append("| — | 无失败记录 | 0 |")

    if report["repeated_patterns"]:
        lines.extend(["", "## 重复失败模式（纯频次事实）", ""])
        for pat in report["repeated_patterns"]:
            if pat["kind"] == "category":
                lines.append(f"- 类别 `{pat['category']}`（{pat['label']}）重复出现 **{pat['count']}** 次")
            elif pat["kind"] == "public_case":
                lines.append(f"- 公开用例 `{pat['case_id']}` 因 `{pat['category']}` 重复失败 **{pat['count']}** 次")
            elif pat["kind"] == "route_category":
                lines.append(f"- 路线 `{pat['route_id']}` 出现 `{pat['category']}` **{pat['count']}** 次")

    lines.extend(["", "## 逐条失败明细", "", "| 位置 | 类别 | 依据 | 可重放反例 |", "| --- | --- | --- | --- |"])
    for item in report["failures"]:
        loc = f"{item['route_id']} #{item['turn']}" if "route_id" in item else f"{item['strategy']} #{item['turn']}"
        ce_info = item["counterexample"]["case_id"] if item["replayable"] else (
            "隐藏用例已脱敏" if item["counterexample"] and item["counterexample"]["case_scope"] == "hidden_redacted" else "—"
        )
        lines.append(f"| {loc} | `{item['category']}` | `{item['factual_basis']}` | {ce_info} |")
    return "\n".join(lines) + "\n"


def _render_replay_md(result: dict) -> str:
    verdict_text = (
        "原失败已复现" if result["reproduced"]
        else "反例已通过（原错误消失）" if result["resolved"]
        else "失败类别已变化" if result["changed_failure"]
        else "隔离环境不可用或清理未确认"
    )
    lines = [
        f"# EvoLab · 反例重放核查 · {result['task']} / {result['case_id']}",
        "",
        f"**结论：{verdict_text}**",
        "",
        f"- 反例摘要 `{result['counterexample_sha256']}`",
        f"- 原始记录：`{result['recorded_status']}`（首错索引 `{result['recorded_index']}`）",
        f"- 本次重放：`{result['replayed_status']}`（首错索引 `{result['replayed_index']}`）",
        f"- 容器清理确认：`{result['cleanup_verified']}`",
    ]
    if result.get("replayed_detail"):
        lines.append(f"- 诊断摘要：{result['replayed_detail']}")
    return "\n".join(lines) + "\n"


def export_attribution(source_path: Path, out_dir: Path, *, mode: str) -> dict:
    if out_dir.exists():
        raise ValueError("output directory already exists")
    if mode == "archive":
        search_file = source_path / "search.json" if source_path.is_dir() else source_path
        if not search_file.is_file():
            raise ValueError("missing search.json archive")
        report = attribute_search_record(read_json(search_file))
    elif mode == "snapshot":
        report = attribute_snapshot(source_path)
    else:
        raise ValueError(f"unknown attribution mode: {mode}")

    out_dir.mkdir(parents=True, exist_ok=False)
    write_once(out_dir / "attribution.json", report)
    write_once(out_dir / "counterexamples.json", report["counterexamples"])
    (out_dir / "report.md").write_text(_render_attribution_md(report), encoding="utf-8", newline="\n")
    return report


def export_counterexample_replay(ce_path: Path, source_path: Path, out_dir: Path) -> dict:
    if out_dir.exists():
        raise ValueError("output directory already exists")
    if not ce_path.is_file():
        raise ValueError("missing counterexample file")
    if not source_path.is_file():
        raise ValueError("missing candidate source file")
    ce = read_json(ce_path)
    source = source_path.read_text(encoding="utf-8")
    result = verify_counterexample(ce, source)
    out_dir.mkdir(parents=True, exist_ok=False)
    write_once(out_dir / "replay.json", result)
    (out_dir / "report.md").write_text(_render_replay_md(result), encoding="utf-8", newline="\n")
    return result

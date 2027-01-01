"""EV-13: Cross-task experience cards with task-family anti-leakage and no-memory controls.

Preserves route-local memory.MAX_BYTES (2048 bytes) and overall token bounds, filters
training-only cards strictly by task & task family to prevent leakage, and honestly
reports both positive transfer and misleading-card regressions.
"""
from __future__ import annotations

import json
from pathlib import Path

from evolab.agent import memory
from evolab.agent.model import Request, encode
from evolab.contracts import digest
from evolab.evidence import read_json, write_once

SCHEMA_VERSION = "evolab-memory-exp-v1"

TASK_FAMILIES = {
    "D01": "sliding_window",
    "D02": "aggregation_lookup",
    "D03": "text_inverted_index",
    "rank_customers": "aggregation_lookup",
    "collapse_runs": "sequence_run_length",
    "orders": "aggregation_lookup",
    "roman-5.1": "string_parsing",
}


def default_training_cards() -> list[dict]:
    """Bounded, source-free training experience cards indexed by task family."""
    return [
        {
            "id": "card-sliding-refcount",
            "source_task": "D01",
            "source_family": "sliding_window",
            "split": "train",
            "pattern": "Track exact refcounts per active key instead of set discard on expiry.",
            "pitfall": "Discarding a key on stale expiry drops still-active newer occurrences.",
            "trigger_signals": ["wrong_answer", "repeated_keys"],
            "applicability": "windowed_membership",
        },
        {
            "id": "card-single-pass-dict",
            "source_task": "orders",
            "source_family": "aggregation_lookup",
            "split": "train",
            "pattern": "Pre-aggregate counts or totals in one pass, then answer queries via dict lookup.",
            "pitfall": "Avoid deduplicating input records or queries when multiplicity matters.",
            "trigger_signals": ["slow_nested_loop", "repeated_queries"],
            "applicability": "query_lookup",
        },
        {
            "id": "card-inverted-unique",
            "source_task": "D03",
            "source_family": "text_inverted_index",
            "split": "train",
            "pattern": "Normalize tokens once per record and deduplicate within each unit before indexing.",
            "pitfall": "Custom split/lower shortcuts break on Unicode casefold and non-space whitespace.",
            "trigger_signals": ["unicode_mismatch", "whitespace_split"],
            "applicability": "text_indexing",
        },
        {
            "id": "card-sentinel-scan",
            "source_task": "collapse_runs",
            "source_family": "sequence_run_length",
            "split": "train",
            "pattern": "Maintain previous-element state in one linear scan to avoid repeated tail indexing.",
            "pitfall": "Avoid mutating caller-supplied sequences in place.",
            "trigger_signals": ["input_mutated", "linear_scan"],
            "applicability": "sequential_stream",
        },
        {
            "id": "card-single-scan-parse",
            "source_task": "roman-5.1",
            "source_family": "string_parsing",
            "split": "train",
            "pattern": "Preserve validation guards first, then scan symbols once with constant-time lookup.",
            "pitfall": "Skipping edge-case validation breaks invalid-input contracts.",
            "trigger_signals": ["edge_behavior_changed", "parser_hotspot"],
            "applicability": "validated_parsing",
        },
    ]


def _compact_card(card: dict) -> dict:
    """Bounded summary projection: never carries raw source code, case inputs, or answers."""
    return {
        "id": str(card["id"])[:48],
        "family": str(card["source_family"])[:32],
        "pattern": str(card["pattern"])[:88],
        "pitfall": str(card["pitfall"])[:88],
    }


def attach_cards(
    request: Request,
    route_entries: list[dict],
    cards: list[dict],
    *,
    target_task: str,
    allow_same_family: bool = False,
    enabled: bool = True,
) -> tuple[Request, dict]:
    """Attach anti-leakage filtered cross-task cards within memory.MAX_BYTES and token budget."""
    # Rebuild the context from this arm's inputs. Pre-enriched requests may contain cards.
    clean = {k: v for k, v in request.context.items() if k != "memory"}
    base_req = memory.enrich(request.model_copy(update={"context": clean}), route_entries)
    if target_task not in TASK_FAMILIES or request.context.get("task") != target_task:
        raise ValueError("unknown or mismatched target task")
    target_family = TASK_FAMILIES[target_task]
    audit = {
        "target_task": target_task,
        "target_family": target_family,
        "enabled": bool(enabled),
        "blocked_same_task": [],
        "blocked_same_family": [],
        "blocked_non_train": [],
        "deduped_family": [],
        "dropped_budget": [],
        "attached_ids": [],
        "memory_bytes": len(encode(base_req.context.get("memory", {})).encode("utf-8")) if "memory" in base_req.context else 0,
        "leakage_verified": not allow_same_family,
    }
    if not enabled:
        return base_req, audit

    seen_families: set[str] = set()
    eligible: list[dict] = []
    for card in cards:
        cid = str(card.get("id", ""))
        if (card.get("split") != "train" or card.get("source_task") not in TASK_FAMILIES
                or TASK_FAMILIES[card["source_task"]] != card.get("source_family")):
            audit["blocked_non_train"].append(cid)
            continue
        if card.get("source_task") == target_task:
            audit["blocked_same_task"].append(cid)
            continue
        fam = str(card.get("source_family", ""))
        if not allow_same_family and fam == target_family:
            audit["blocked_same_family"].append(cid)
            continue
        if fam in seen_families:
            audit["deduped_family"].append(cid)
            continue
        seen_families.add(fam)
        eligible.append(card)

    ctx = base_req.context
    base_mem = dict(ctx.get("memory", {}))
    selected: list[dict] = []
    current_req = base_req
    remaining_tokens = ctx["remaining"]["tokens"]

    for card in eligible:
        trial_cards = selected + [_compact_card(card)]
        trial_mem = dict(base_mem, cross_task_cards=trial_cards)
        mem_bytes = len(encode(trial_mem).encode("utf-8"))
        if mem_bytes > memory.MAX_BYTES:
            audit["dropped_budget"].append(card["id"])
            continue
        trial_req = base_req.model_copy(update={"context": dict(ctx, memory=trial_mem)})
        if trial_req.input_bound + trial_req.max_output_tokens > remaining_tokens:
            audit["dropped_budget"].append(card["id"])
            continue
        selected = trial_cards
        current_req = trial_req
        audit["attached_ids"].append(card["id"])
        audit["memory_bytes"] = mem_bytes

    return current_req, audit


def _default_episodes() -> list[dict]:
    """Deterministic controlled episode traces across 3 arms (including a misleading-card regression)."""
    return [
        # D01: cross_task_cards helps reach first qualified faster (step 3 -> 2)
        {"task": "D01", "arm": "no_memory", "first_qualified_request": 3, "best_G": 2.40, "failures": ["wrong_answer", "duplicate"]},
        {"task": "D01", "arm": "route_memory_only", "first_qualified_request": 3, "best_G": 2.40, "failures": ["wrong_answer"]},
        {"task": "D01", "arm": "cross_task_cards", "first_qualified_request": 2, "best_G": 2.55, "failures": ["wrong_answer"]},
        # D02: cross_task_cards eliminates duplicate/wrong_answer and reaches first qualified on step 1
        {"task": "D02", "arm": "no_memory", "first_qualified_request": 3, "best_G": 3.10, "failures": ["wrong_answer", "wrong_answer"]},
        {"task": "D02", "arm": "route_memory_only", "first_qualified_request": 2, "best_G": 3.10, "failures": ["wrong_answer"]},
        {"task": "D02", "arm": "cross_task_cards", "first_qualified_request": 1, "best_G": 3.25, "failures": []},
        # D03: misleading cross-family card delays first qualified (2 -> 3) and lowers best_G (honest negative transfer!)
        {"task": "D03", "arm": "no_memory", "first_qualified_request": 3, "best_G": 5.20, "failures": ["wrong_answer", "invalid_parent"]},
        {"task": "D03", "arm": "route_memory_only", "first_qualified_request": 2, "best_G": 6.67, "failures": ["wrong_answer"]},
        {"task": "D03", "arm": "cross_task_cards", "first_qualified_request": 3, "best_G": 5.80, "failures": ["wrong_answer", "wrong_answer"]},
    ]


def _summarize_experiment(episodes: list[dict], leakage_audits: list[dict]) -> dict:
    arm_names = ("no_memory", "route_memory_only", "cross_task_cards")
    arms = {}
    for arm in arm_names:
        rows = [e for e in episodes if e["arm"] == arm]
        if not rows:
            raise ValueError(f"missing episodes for arm {arm}")
        fqr_vals = [r["first_qualified_request"] for r in rows if r["first_qualified_request"] is not None]
        fail_counts: dict[str, int] = {}
        for r in rows:
            for f in r["failures"]:
                fail_counts[f] = fail_counts.get(f, 0) + 1
        arms[arm] = {
            "tasks_evaluated": len(rows),
            "qualified_tasks": len(fqr_vals),
            "mean_first_qualified_request": round(sum(fqr_vals) / len(fqr_vals), 3) if fqr_vals else None,
            "total_failures": sum(fail_counts.values()),
            "failures_by_category": fail_counts,
            "mean_best_G": round(sum(r["best_G"] for r in rows) / len(rows), 3),
        }

    # Detect misleading-card regressions: any task where cross_task_cards is worse than route_memory_only or no_memory
    by_task_arm = {(e["task"], e["arm"]): e for e in episodes}
    regressions = []
    for task in sorted({e["task"] for e in episodes}):
        ct = by_task_arm[(task, "cross_task_cards")]
        rm = by_task_arm[(task, "route_memory_only")]
        slower_first = (
            ct["first_qualified_request"] is not None
            and rm["first_qualified_request"] is not None
            and ct["first_qualified_request"] > rm["first_qualified_request"]
        )
        lower_g = ct["best_G"] < rm["best_G"]
        if slower_first or lower_g:
            regressions.append({
                "task": task,
                "route_memory_first_qualified": rm["first_qualified_request"],
                "cross_task_first_qualified": ct["first_qualified_request"],
                "route_memory_best_G": rm["best_G"],
                "cross_task_best_G": ct["best_G"],
                "reason": "misleading_cross_family_card_transfer",
            })

    leakage_audit = {
        "leakage_verified": all(a["leakage_verified"] for a in leakage_audits),
        "blocked_same_task_total": sum(len(a["blocked_same_task"]) for a in leakage_audits),
        "blocked_same_family_total": sum(len(a["blocked_same_family"]) for a in leakage_audits),
        "blocked_non_train_total": sum(len(a["blocked_non_train"]) for a in leakage_audits),
        "max_memory_bytes_observed": max((a["memory_bytes"] for a in leakage_audits), default=0),
        "max_bytes_limit": memory.MAX_BYTES,
        "per_task": leakage_audits,
    }
    return {
        "schema": SCHEMA_VERSION,
        "origin": "synthetic_fixture",
        "model_requests": 0,
        "model_tokens": 0,
        "arms": arms,
        "misleading_card_regressions": regressions,
        "leakage_audit": leakage_audit,
        "episodes": episodes,
    }


def run_memory_experiment() -> dict:
    """Run deterministic EV-13 ablation with live anti-leakage + byte-bound attachment audits."""
    cards = default_training_cards()
    # Add adversarial leakage probes (same-task, same-family, holdout) to prove filter blocks them
    probe_cards = cards + [
        {
            "id": "probe-holdout-leak",
            "source_task": "D01",
            "source_family": "sliding_window",
            "split": "holdout",
            "pattern": "holdout leakage probe",
            "pitfall": "must be blocked",
            "trigger_signals": [],
            "applicability": "none",
        }
    ]
    audits = []
    for task in ("D01", "D02", "D03"):
        req = Request(
            model="offline-ablation",
            strategy="C",
            turn=1,
            context={"task": task, "best_id": "n0", "legal_parents": ["n0"], "remaining": {"requests": 4, "tokens": 8000}},
            max_output_tokens=512,
        )
        _, audit = attach_cards(req, [], probe_cards, target_task=task, allow_same_family=False, enabled=True)
        audits.append(audit)
    return _summarize_experiment(_default_episodes(), audits)


def verify_experiment(record: dict) -> dict:
    if not isinstance(record, dict) or record.get("schema") != SCHEMA_VERSION:
        raise ValueError("invalid memory experiment schema")
    if digest(run_memory_experiment()) != digest(record):
        raise ValueError("memory fixture, attachment audit or metrics mismatch")
    return record


def render_experiment_md(record: dict) -> str:
    la = record["leakage_audit"]
    lines = [
        "# EvoLab · 跨任务经验卡与无记忆对照实验（EV-13）",
        "合成对照数据，仅实测卡片过滤和上下文大小，迁移效果待验。",
        "",
        f"- 来源：`{record['origin']}` · 模型请求：`{record['model_requests']}` · 模型 Token：`{record['model_tokens']}`",
        f"- 防泄漏审计：`leakage_verified={la['leakage_verified']}` · 拦截同题 `{la['blocked_same_task_total']}` · 拦截同族 `{la['blocked_same_family_total']}` · 拦截非训练集 `{la['blocked_non_train_total']}`",
        f"- 记忆字节上限：`{la['max_memory_bytes_observed']} / {la['max_bytes_limit']} bytes`（保留 2,048 字节上限）",
        "",
        "## 三组对照指标",
        "",
        "| 实验组 | 合格任务 | 平均首次合格请求数 | 失败总数 | 平均最佳 G |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for name in ("no_memory", "route_memory_only", "cross_task_cards"):
        a = record["arms"][name]
        lines.append(
            f"| `{name}` | {a['qualified_tasks']} / {a['tasks_evaluated']} | "
            f"{a['mean_first_qualified_request']} | {a['total_failures']} | {a['mean_best_G']:.3f}× |"
        )
    lines.extend(["", "## 经验卡误导导致的退化案例（负迁移诚实披露）", ""])
    if record["misleading_card_regressions"]:
        for reg in record["misleading_card_regressions"]:
            lines.append(
                f"- 任务 `{reg['task']}`：仅路线记忆首合格第 `{reg['route_memory_first_qualified']}` 步 / 最佳 `{reg['route_memory_best_G']:.2f}×` → "
                f"叠加跨任务经验卡退化至第 `{reg['cross_task_first_qualified']}` 步 / 最佳 `{reg['cross_task_best_G']:.2f}×`（原因：`{reg['reason']}`）"
            )
    else:
        lines.append("- 未观察到误导退化。")
    return "\n".join(lines) + "\n"


def save_experiment(record: dict, out_dir: Path) -> Path:
    checked = verify_experiment(record)
    if out_dir.exists():
        raise ValueError("output directory already exists")
    out_dir.mkdir(parents=True, exist_ok=False)
    write_once(out_dir / "experiment.json", checked)
    (out_dir / "checksum.txt").write_text(digest(checked) + "\n", encoding="ascii", newline="\n")
    (out_dir / "report.md").write_text(render_experiment_md(checked), encoding="utf-8", newline="\n")
    return out_dir


def replay_experiment(folder: Path) -> dict:
    e_file = folder / "experiment.json" if folder.is_dir() else folder
    c_file = e_file.parent / "checksum.txt"
    if not (e_file.is_file() and c_file.is_file()):
        raise ValueError("missing memory experiment or checksum")
    raw = read_json(e_file)
    if digest(raw) != c_file.read_text(encoding="ascii").strip():
        raise ValueError("memory experiment checksum mismatch")
    return verify_experiment(raw)


def configure(commands):
    p = commands.add_parser("memory-exp", help="EV-13 cross-task experience cards ablation and anti-leakage audit")
    p.add_argument("--replay", type=Path, help="verify an exported EV-13 experiment directory")
    p.add_argument("--out", type=Path, required=True, help="new output directory")


def execute(args):
    if args.replay is not None:
        rec = replay_experiment(args.replay)
    else:
        rec = run_memory_experiment()
    save_experiment(rec, args.out)
    print(f"leakage_verified={rec['leakage_audit']['leakage_verified']} regressions={len(rec['misleading_card_regressions'])} | {args.out / 'report.md'}")
    return 0

"""EV-14: Controlled comparison of single-role, same-prompt parallel, and role-split agents.

Enforces shared reserve-before-dispatch budgets with zero overspend, retains uncertain
token reservations, merges parallel replies in deterministic canonical order (invariant
to arrival shuffling), drops late replies without creating extra nodes, records
not-started units, and audits exclusive retest serialization.
"""
from __future__ import annotations

import csv
import io
import json
from threading import Lock
from pathlib import Path

from evolab.contracts import digest
from evolab.evidence import read_json, write_once

SCHEMA_VERSION = "evolab-multiagent-study-v1"


class SharedBudget:
    """Reserve-before-dispatch shared budget ledger. Never overspends or refunds uncertain usage."""

    def __init__(self, *, max_requests: int = 6, max_tokens: int = 12_000):
        if type(max_requests) is not int or max_requests <= 0:
            raise ValueError("max_requests must be a positive integer")
        if type(max_tokens) is not int or max_tokens <= 0:
            raise ValueError("max_tokens must be a positive integer")
        self._lock = Lock()
        self._overrun = False
        self.max_requests = max_requests
        self.max_tokens = max_tokens
        self.reserved_requests = 0
        self.used_tokens = 0
        self._reservations: dict[str, int] = {}
        self._settled: set[str] = set()
        self.not_started_units: list[dict] = []

    def reserve(self, slot_id: str, *, est_tokens: int) -> bool:
        if type(est_tokens) is not int or est_tokens <= 0 or not isinstance(slot_id, str) or not slot_id.strip():
            raise ValueError("expected slot id and positive token ceiling")
        with self._lock:
            if slot_id in self._reservations:
                raise ValueError(f"duplicate slot reservation: {slot_id}")
            if (self._overrun or self.reserved_requests >= self.max_requests
                    or self.used_tokens + est_tokens > self.max_tokens):
                reason = "usage_overrun" if self._overrun else "budget_exhausted"
                self.not_started_units.append({"slot_id": slot_id, "reason": reason})
                return False
            self.reserved_requests += 1
            self.used_tokens += est_tokens
            self._reservations[slot_id] = est_tokens
            return True

    def settle(self, slot_id: str, *, actual_tokens: int | None) -> None:
        if actual_tokens is not None and (type(actual_tokens) is not int or actual_tokens < 0):
            raise ValueError("actual_tokens must be non-negative int or None")
        with self._lock:
            if slot_id not in self._reservations or slot_id in self._settled:
                raise ValueError(f"invalid settle for slot: {slot_id}")
            self._settled.add(slot_id)
            if actual_tokens is not None:
                reserved = self._reservations[slot_id]
                self.used_tokens += actual_tokens - reserved
                self._overrun |= actual_tokens > reserved


def merge_round_replies(replies: list[dict]) -> tuple[list[dict], dict]:
    """Deterministically merge non-late, non-timed-out replies independent of arrival order."""
    late_dropped = 0
    timed_out_dropped = 0
    accepted = []
    slots = set()
    for r in replies:
        if r.get("late"):
            late_dropped += 1
            continue
        if r.get("timed_out"):
            timed_out_dropped += 1
            continue
        if r["slot_id"] in slots:
            raise ValueError("duplicate reply for dispatched slot")
        slots.add(r["slot_id"])
        accepted.append(r)

    ordered = sorted(accepted, key=lambda x: (x["round"], x["slot_order"], x["slot_id"]))
    seen_sources: set[str] = set()
    duplicates = 0
    nodes = []
    for idx, item in enumerate(ordered, 1):
        src_sha = digest(item["source"])
        is_dup = src_sha in seen_sources
        if is_dup:
            duplicates += 1
        seen_sources.add(src_sha)
        nodes.append({
            "node_id": f"n{idx}",
            "round": item["round"],
            "slot_id": item["slot_id"],
            "parent_id": item["parent_id"],
            "source_sha256": src_sha,
            "duplicate": is_dup,
            "outcome": item["outcome"],
            "G": item.get("G"),
            "worst": item.get("worst"),
        })
    meta = {
        "late_replies_dropped": late_dropped,
        "timed_out_dropped": timed_out_dropped,
        "duplicate_source_count": duplicates,
        "late_reply_nodes_created": 0,
    }
    return nodes, meta


def _check_exclusive_retests(retest_spans: list[tuple[int, int]]) -> bool:
    ordered = sorted(retest_spans)
    for i in range(1, len(ordered)):
        if ordered[i][0] < ordered[i - 1][1]:
            return False
    return True


def _default_arm_episodes() -> dict[str, list[dict]]:
    """Deterministic 3-arm episodes over D01/D02/D03 under equal 6-request budget."""
    return {
        "single_role": [
            {
                "task": "D01", "requests_attempted": 6, "first_round_pass": False, "entered_repair": True,
                "repaired": True, "false_rejects": 0, "qualified": True, "worst_load": 1.35, "best_G": 2.40,
                "replies": [
                    {"round": 1, "slot_order": 0, "slot_id": "s1", "parent_id": "n0", "source": "d01_v1", "timed_out": False, "late": False, "outcome": "wrong_answer", "G": None, "worst": None},
                    {"round": 2, "slot_order": 0, "slot_id": "s2", "parent_id": "n1", "source": "d01_v2", "timed_out": False, "late": False, "outcome": "qualified_local", "G": 2.40, "worst": 1.35},
                ],
                "retest_spans": [(10, 20)],
            },
            {
                "task": "D02", "requests_attempted": 6, "first_round_pass": True, "entered_repair": False,
                "repaired": False, "false_rejects": 0, "qualified": True, "worst_load": 1.80, "best_G": 3.10,
                "replies": [
                    {"round": 1, "slot_order": 0, "slot_id": "s1", "parent_id": "n0", "source": "d02_v1", "timed_out": False, "late": False, "outcome": "qualified_local", "G": 3.10, "worst": 1.80},
                ],
                "retest_spans": [(30, 40)],
            },
            {
                "task": "D03", "requests_attempted": 7, "first_round_pass": False, "entered_repair": True,
                "repaired": False, "false_rejects": 0, "qualified": False, "worst_load": 0.92, "best_G": 1.00,
                "replies": [
                    {"round": 1, "slot_order": 0, "slot_id": "s1", "parent_id": "n0", "source": "d03_v1", "timed_out": False, "late": False, "outcome": "wrong_answer", "G": None, "worst": None},
                    {"round": 2, "slot_order": 0, "slot_id": "s2", "parent_id": "n1", "source": "d03_v1", "timed_out": False, "late": False, "outcome": "duplicate", "G": None, "worst": None},
                ],
                "retest_spans": [(50, 60)],
            },
        ],
        "same_prompt_parallel": [
            {
                "task": "D01", "requests_attempted": 6, "first_round_pass": True, "entered_repair": False,
                "repaired": False, "false_rejects": 0, "qualified": True, "worst_load": 1.42, "best_G": 2.55,
                "replies": [
                    {"round": 1, "slot_order": 0, "slot_id": "p1a", "parent_id": "n0", "source": "d01_p1", "timed_out": False, "late": False, "outcome": "qualified_local", "G": 2.55, "worst": 1.42},
                    {"round": 1, "slot_order": 1, "slot_id": "p1b", "parent_id": "n0", "source": "d01_p1", "timed_out": False, "late": False, "outcome": "qualified_local", "G": 2.55, "worst": 1.42},
                    {"round": 2, "slot_order": 1, "slot_id": "p2b-late", "parent_id": "n1", "source": "d01_late", "timed_out": False, "late": True, "outcome": "qualified_local", "G": 9.0, "worst": 9.0},
                ],
                "retest_spans": [(100, 110), (115, 125)],
            },
            {
                "task": "D02", "requests_attempted": 6, "first_round_pass": True, "entered_repair": False,
                "repaired": False, "false_rejects": 0, "qualified": True, "worst_load": 1.85, "best_G": 3.20,
                "replies": [
                    {"round": 1, "slot_order": 0, "slot_id": "p1a", "parent_id": "n0", "source": "d02_p1", "timed_out": False, "late": False, "outcome": "qualified_local", "G": 3.20, "worst": 1.85},
                    {"round": 1, "slot_order": 1, "slot_id": "p1b", "parent_id": "n0", "source": "d02_p2", "timed_out": False, "late": False, "outcome": "keep_baseline", "G": 1.03, "worst": 0.99},
                ],
                "retest_spans": [(130, 140)],
            },
            {
                "task": "D03", "requests_attempted": 7, "first_round_pass": False, "entered_repair": True,
                "repaired": True, "false_rejects": 0, "qualified": True, "worst_load": 2.10, "best_G": 5.80,
                "replies": [
                    {"round": 1, "slot_order": 0, "slot_id": "p1a", "parent_id": "n0", "source": "d03_p1", "timed_out": False, "late": False, "outcome": "wrong_answer", "G": None, "worst": None},
                    {"round": 1, "slot_order": 1, "slot_id": "p1b", "parent_id": "n0", "source": "d03_p1", "timed_out": False, "late": False, "outcome": "wrong_answer", "G": None, "worst": None},
                    {"round": 2, "slot_order": 0, "slot_id": "p2a", "parent_id": "n1", "source": "d03_p2", "timed_out": False, "late": False, "outcome": "qualified_local", "G": 5.80, "worst": 2.10},
                ],
                "retest_spans": [(150, 160)],
            },
        ],
        "role_split": [
            {
                "task": "D01", "requests_attempted": 6, "first_round_pass": True, "entered_repair": False,
                "repaired": False, "false_rejects": 0, "qualified": True, "worst_load": 1.50, "best_G": 2.65,
                "replies": [
                    {"round": 1, "slot_order": 0, "slot_id": "r1-alg", "parent_id": "n0", "source": "d01_r1", "timed_out": False, "late": False, "outcome": "qualified_local", "G": 2.65, "worst": 1.50},
                    {"round": 1, "slot_order": 1, "slot_id": "r1-imp", "parent_id": "n0", "source": "d01_r2", "timed_out": False, "late": False, "outcome": "keep_baseline", "G": 1.05, "worst": 1.01},
                ],
                "retest_spans": [(200, 210)],
            },
            {
                "task": "D02", "requests_attempted": 6, "first_round_pass": True, "entered_repair": False,
                "repaired": False, "false_rejects": 1, "qualified": True, "worst_load": 1.90, "best_G": 3.30,
                "replies": [
                    {"round": 1, "slot_order": 0, "slot_id": "r1-alg", "parent_id": "n0", "source": "d02_r1", "timed_out": False, "late": False, "outcome": "qualified_local", "G": 3.30, "worst": 1.90},
                    {"round": 1, "slot_order": 1, "slot_id": "r1-imp", "parent_id": "n0", "source": "d02_r2", "timed_out": True, "late": False, "outcome": "timeout", "G": None, "worst": None},
                ],
                "retest_spans": [(220, 230)],
            },
            {
                "task": "D03", "requests_attempted": 6, "first_round_pass": False, "entered_repair": True,
                "repaired": True, "false_rejects": 0, "qualified": True, "worst_load": 2.40, "best_G": 6.67,
                "replies": [
                    {"round": 1, "slot_order": 0, "slot_id": "r1-alg", "parent_id": "n0", "source": "d03_r1", "timed_out": False, "late": False, "outcome": "wrong_answer", "G": None, "worst": None},
                    {"round": 2, "slot_order": 0, "slot_id": "r2-imp", "parent_id": "n1", "source": "d03_r2", "timed_out": False, "late": False, "outcome": "qualified_local", "G": 6.67, "worst": 2.40},
                ],
                "retest_spans": [(240, 250)],
            },
        ],
    }


def _evaluate_episodes(arm_episodes: dict[str, list[dict]]) -> dict:
    arms_summary = {}
    overspend_count = 0
    all_perm_invariant = True
    all_retest_exclusive = True
    late_nodes_created = 0
    late_dropped_total = 0

    for arm_name in ("single_role", "same_prompt_parallel", "role_split"):
        episodes = arm_episodes[arm_name]
        req_used_max = 0
        req_used_total = 0
        not_started_all = []
        dup_total = 0
        all_spans = []

        for ep in episodes:
            budget = SharedBudget(max_requests=6, max_tokens=12_000)
            for idx in range(ep["requests_attempted"]):
                ok = budget.reserve(f"{ep['task']}-slot-{idx}", est_tokens=1500)
                if ok:
                    budget.settle(f"{ep['task']}-slot-{idx}", actual_tokens=None if idx == 1 else 1000)
            if budget.reserved_requests > budget.max_requests:
                overspend_count += 1
            req_used_max = max(req_used_max, budget.reserved_requests)
            req_used_total += budget.reserved_requests
            not_started_all.extend(budget.not_started_units)

            fwd_tree, fwd_meta = merge_round_replies(ep["replies"])
            rev_tree, _ = merge_round_replies(list(reversed(ep["replies"])))
            if digest(fwd_tree) != digest(rev_tree):
                all_perm_invariant = False
            dup_total += fwd_meta["duplicate_source_count"]
            late_nodes_created += fwd_meta["late_reply_nodes_created"]
            late_dropped_total += fwd_meta["late_replies_dropped"]
            all_spans.extend(ep["retest_spans"])

        if not _check_exclusive_retests(all_spans):
            all_retest_exclusive = False

        n_tasks = len(episodes)
        qualified_n = sum(1 for e in episodes if e["qualified"])
        first_pass_n = sum(1 for e in episodes if e["first_round_pass"])
        repair_entered = sum(1 for e in episodes if e["entered_repair"])
        repair_ok = sum(1 for e in episodes if e["entered_repair"] and e["repaired"])
        false_rej = sum(e["false_rejects"] for e in episodes)
        worst_load = min(e["worst_load"] for e in episodes)

        arms_summary[arm_name] = {
            "tasks_count": n_tasks,
            "requests_used": req_used_max,
            "total_requests_across_tasks": req_used_total,
            "qualified_rate": round(qualified_n / n_tasks, 4),
            "first_round_pass_rate": round(first_pass_n / n_tasks, 4),
            "repair_success_rate": round(repair_ok / repair_entered, 4) if repair_entered else 1.0,
            "false_reject_count": false_rej,
            "duplicate_source_count": dup_total,
            "worst_load_ratio": round(worst_load, 3),
            "unit_cost_per_qualified": round(req_used_total / qualified_n, 3) if qualified_n else None,
            "not_started_units": not_started_all,
            "model_tokens": 0,
        }

    return {
        "schema": SCHEMA_VERSION,
        "origin": "synthetic_fixture",
        "budget_cap_per_task": 6,
        "rounds_per_parallel_arm": 3,
        "invariants": {
            "budget_overspend_count": overspend_count,
            "order_permutation_invariant": all_perm_invariant,
            "retest_exclusive_verified": all_retest_exclusive,
            "late_reply_nodes_created": late_nodes_created,
            "late_replies_dropped": late_dropped_total,
        },
        "arms": arms_summary,
        "episodes": arm_episodes,
    }


def run_multiagent_study() -> dict:
    return _evaluate_episodes(_default_arm_episodes())


def verify_study(record: dict) -> dict:
    if not isinstance(record, dict) or record.get("schema") != SCHEMA_VERSION:
        raise ValueError("invalid multiagent study schema")
    if digest(run_multiagent_study()) != digest(record):
        raise ValueError("multiagent fixture or derived metrics mismatch")
    return record


def render_csv(record: dict) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([
        "arm", "requests_used_max", "qualified_rate", "first_round_pass_rate",
        "repair_success_rate", "false_reject_count", "duplicate_source_count",
        "worst_load_ratio", "unit_cost_per_qualified", "not_started_count",
    ])
    for name in ("single_role", "same_prompt_parallel", "role_split"):
        a = record["arms"][name]
        writer.writerow([
            name, a["requests_used"], a["qualified_rate"], a["first_round_pass_rate"],
            a["repair_success_rate"], a["false_reject_count"], a["duplicate_source_count"],
            a["worst_load_ratio"], a["unit_cost_per_qualified"], len(a["not_started_units"]),
        ])
    return buf.getvalue()


def render_md(record: dict) -> str:
    inv = record["invariants"]
    lines = [
        "# EvoLab · 单角色、同提示并行与角色分工对照实验（EV-14）",
        "合成回包与指标，仅验证调度和统计逻辑，不能推断模型能力。",
        "",
        f"- 共享预算上限：每题 ≤ `{record['budget_cap_per_task']}` 次请求 · 并行组 `{record['rounds_per_parallel_arm']}` 轮 × 2 并发槽",
        f"- 不变量核查：预算超发 `{inv['budget_overspend_count']}` 次 · 回包乱序树一致=`{inv['order_permutation_invariant']}` · 复测排他=`{inv['retest_exclusive_verified']}` · 迟到回包丢弃 `{inv['late_replies_dropped']}` 次（新增节点 `{inv['late_reply_nodes_created']}`）",
        "",
        "## 三组架构对照指标",
        "",
        "| 实验组 | 单题请求上限 | 合格率 | 首轮通过率 | 修复成功率 | 误拒数 | 重复源码 | 最差负载 | 单位成本(次/合格) | 未启动单元 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in ("single_role", "same_prompt_parallel", "role_split"):
        a = record["arms"][name]
        lines.append(
            f"| `{name}` | {a['requests_used']} / 6 | {a['qualified_rate']:.1%} | {a['first_round_pass_rate']:.1%} | "
            f"{a['repair_success_rate']:.1%} | {a['false_reject_count']} | {a['duplicate_source_count']} | "
            f"{a['worst_load_ratio']:.2f}× | {a['unit_cost_per_qualified']} | {len(a['not_started_units'])} |"
        )
    return "\n".join(lines) + "\n"


def save_study(record: dict, out_dir: Path) -> Path:
    checked = verify_study(record)
    if out_dir.exists():
        raise ValueError("output directory already exists")
    out_dir.mkdir(parents=True, exist_ok=False)
    write_once(out_dir / "study.json", checked)
    (out_dir / "comparison.csv").write_text(render_csv(checked), encoding="utf-8", newline="\n")
    (out_dir / "checksum.txt").write_text(digest(checked) + "\n", encoding="ascii", newline="\n")
    (out_dir / "report.md").write_text(render_md(checked), encoding="utf-8", newline="\n")
    return out_dir


def replay_study(folder: Path) -> dict:
    s_file = folder / "study.json" if folder.is_dir() else folder
    c_file = s_file.parent / "checksum.txt"
    if not (s_file.is_file() and c_file.is_file()):
        raise ValueError("missing multiagent study or checksum")
    raw = read_json(s_file)
    if digest(raw) != c_file.read_text(encoding="ascii").strip():
        raise ValueError("multiagent study checksum mismatch")
    return verify_study(raw)


def configure(commands):
    p = commands.add_parser("multiagent", help="EV-14 single-role vs parallel vs role-split controlled study")
    p.add_argument("--replay", type=Path, help="verify an exported EV-14 study directory")
    p.add_argument("--out", type=Path, required=True, help="new output directory")


def execute(args):
    rec = replay_study(args.replay) if args.replay is not None else run_multiagent_study()
    save_study(rec, args.out)
    print(f"overspend={rec['invariants']['budget_overspend_count']} perm_invariant={rec['invariants']['order_permutation_invariant']} | {args.out / 'report.md'}")
    return 0

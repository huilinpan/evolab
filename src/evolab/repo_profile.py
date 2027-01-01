"""EV-07: Diagnostic hotspot profiling and tamper-evident repository optimization plan.

Strictly separates diagnostic hotspot collection (`timing_phase="diagnostic_only"`)
from formal paired timing (`formal_timing_executed=False`), never imports or runs
snapshot code on the host, and produces a verifiable optimization plan with
hotspots, call counts, workloads, and explicit admission/exclusion reasons.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path

from evolab import repo_isolation, repository
from evolab.contracts import digest
from evolab.evidence import read_json, write_once
from evolab.runner import docker

PROFILE_SCHEMA = "repo-diagnostic-profile-v1"
PLAN_SCHEMA = "repo-optimization-plan-v1"

_CONTAINER_PROFILER = r"""
import base64, cProfile, json, sys, time, tracemalloc
from pathlib import Path

payload = json.loads(sys.stdin.read())
snap_dir = Path("/tmp/evolab-snap")
snap_dir.mkdir(parents=True, exist_ok=True)
for rel, b64 in payload["files"].items():
    dst = snap_dir / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(base64.b64decode(b64.encode("ascii")))

sys.path.insert(0, str(snap_dir))
entry_path, entry_fn = payload["entry"].split(":", 1)
target_map = {}
for t in payload["targets"]:
    tp, tf = t.split(":", 1)
    target_map[(str((snap_dir / tp).resolve()), tf)] = t

stats = {t: {"calls": 0, "cumulative_ns": 0, "own_ns": 0} for t in payload["targets"]}
profiler = cProfile.Profile(builtins=False)

mod_name = ".".join(Path(entry_path).with_suffix("").parts)
mod = __import__(mod_name, fromlist=[entry_fn])
fn = getattr(mod, entry_fn)

tracemalloc.start()
profiler.enable()
t0 = time.perf_counter_ns()
fn()
total_ns = max(1, time.perf_counter_ns() - t0)
profiler.disable()
_, peak_mem = tracemalloc.get_traced_memory()
tracemalloc.stop()

# Resolve paths once per code object. Generator yields may number in the millions.
for sample in profiler.getstats():
    code = sample.code
    if isinstance(code, str):
        continue
    target = target_map.get((str(Path(code.co_filename).resolve()), code.co_name))
    if target:
        stats[target]["calls"] += sample.callcount
        stats[target]["cumulative_ns"] += int(sample.totaltime * 1e9)
        stats[target]["own_ns"] += int(sample.inlinetime * 1e9)

rows = [
    {
        "target": t,
        "calls": stats[t]["calls"],
        "cumulative_ns": stats[t]["cumulative_ns"],
        "own_ns": min(stats[t]["own_ns"], stats[t]["cumulative_ns"]),
        "peak_memory_bytes": int(peak_mem) if stats[t]["calls"] > 0 else 0,
    }
    for t in payload["targets"]
]
print(json.dumps({
    "schema": "repo-diagnostic-profile-v1",
    "snapshot_sha256": payload["snapshot_sha256"],
    "entry": payload["entry"],
    "timing_phase": "diagnostic_only",
    "total_entry_ns": int(total_ns),
    "peak_memory_bytes": int(peak_mem),
    "rows": rows,
}, separators=(",", ":")))
"""


def _strict_int(value, *, positive: bool = False) -> int:
    if type(value) is not int:
        raise ValueError("expected strict integer metric")
    if positive and value <= 0:
        raise ValueError("expected positive integer metric")
    if not positive and value < 0:
        raise ValueError("expected non-negative integer metric")
    return value


def _validate_profile(profile: dict, scope: dict) -> dict:
    if not isinstance(profile, dict):
        raise ValueError("diagnostic profile must be an object")
    if profile.get("schema") != PROFILE_SCHEMA:
        raise ValueError("invalid diagnostic profile schema")
    if profile.get("timing_phase") != "diagnostic_only":
        raise ValueError("diagnostic profile must carry timing_phase=diagnostic_only")
    if profile.get("snapshot_sha256") != scope["manifest_sha256"]:
        raise ValueError("diagnostic profile snapshot_sha256 mismatch")
    if profile.get("entry") != scope["entry_target"]:
        raise ValueError("diagnostic profile entry mismatch")

    total_entry_ns = _strict_int(profile.get("total_entry_ns"), positive=True)
    peak_mem = _strict_int(profile.get("peak_memory_bytes"))
    raw_rows = profile.get("rows")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError("diagnostic profile requires non-empty rows")

    known_targets = {t["target"] for t in scope["targets"]}
    seen = set()
    cleaned_rows = []
    for row in raw_rows:
        if not isinstance(row, dict):
            raise ValueError("profile row must be an object")
        target = row.get("target")
        if type(target) is not str or target not in known_targets or target in seen:
            raise ValueError(f"unknown or duplicate profile target: {target!r}")
        seen.add(target)
        calls = _strict_int(row.get("calls"))
        cum_ns = _strict_int(row.get("cumulative_ns"))
        own_ns = _strict_int(row.get("own_ns"))
        row_mem = _strict_int(row.get("peak_memory_bytes"))
        if own_ns > cum_ns:
            raise ValueError("own_ns cannot exceed cumulative_ns")
        if calls == 0 and (cum_ns != 0 or own_ns != 0):
            raise ValueError("zero-call target cannot report non-zero time")
        cleaned_rows.append({
            "target": target,
            "calls": calls,
            "cumulative_ns": cum_ns,
            "own_ns": own_ns,
            "peak_memory_bytes": row_mem,
        })
    return {
        "schema": PROFILE_SCHEMA,
        "snapshot_sha256": scope["manifest_sha256"],
        "entry": scope["entry_target"],
        "timing_phase": "diagnostic_only",
        "total_entry_ns": total_entry_ns,
        "peak_memory_bytes": peak_mem,
        "rows": cleaned_rows,
    }


def _workloads_for_snapshot(scope: dict) -> list[dict]:
    if scope["manifest_sha256"] == repo_isolation.MANIFEST_SHA256:
        return [
            {
                "name": "function",
                "role": "primary",
                "target": "inventory_counts.py:count_orders",
                "description": "4096 笔订单 × 322 查询的主热点函数负载",
            },
            {
                "name": "report",
                "role": "primary",
                "target": scope["entry_target"],
                "description": "render_report 端到端入口负载",
            },
            {
                "name": "sparse_queries",
                "role": "guard",
                "target": "inventory_counts.py:count_orders",
                "description": "稀疏与未命中查询保护负载（含负值与越界键）",
            },
            {
                "name": "repeated_queries",
                "role": "guard",
                "target": "inventory_counts.py:count_orders",
                "description": "高频重复查询保护负载",
            },
        ]
    return [
        {
            "name": "entry_primary",
            "role": "primary",
            "target": scope["entry_target"],
            "description": "入口端到端代表性负载",
        },
        {
            "name": "target_direct",
            "role": "primary",
            "target": scope["admissible_targets"][0] if scope["admissible_targets"] else scope["entry_target"],
            "description": "准入目标函数直测负载",
        },
        {
            "name": "small_guard",
            "role": "guard",
            "target": scope["entry_target"],
            "description": "小输入退化保护负载",
        },
        {
            "name": "edge_guard",
            "role": "guard",
            "target": scope["entry_target"],
            "description": "边界与空输入保护负载",
        },
    ]


def build_plan(root: Path, profile_data: dict) -> dict:
    """Combine EV-06 static scope with validated diagnostic profile into an optimization plan."""
    scope = repository.analyze_scope(root)
    profile = _validate_profile(profile_data, scope)
    row_by_target = {r["target"]: r for r in profile["rows"]}
    total_entry_ns = profile["total_entry_ns"]

    hotspots = []
    for t in scope["targets"]:
        target_id = t["target"]
        row = row_by_target.get(target_id, {
            "target": target_id,
            "calls": 0,
            "cumulative_ns": 0,
            "own_ns": 0,
            "peak_memory_bytes": 0,
        })
        cum_share = round(row["cumulative_ns"] / total_entry_ns, 6)
        own_share = round(row["own_ns"] / total_entry_ns, 6)
        eligible = t["auto_modify_eligible"]
        active = row["calls"] > 0 and row["cumulative_ns"] > 0
        if eligible and active:
            status = "admitted"
            adm_reasons = ["reachable_from_entry", "static_contract_eligible", "active_entry_hotspot"]
            exc_reasons = []
        else:
            status = "excluded"
            adm_reasons = []
            exc_reasons = list(t["reasons"])
            if not active and "unreachable_from_entry" not in exc_reasons:
                exc_reasons.append("zero_diagnostic_calls")
        hotspots.append({
            "target": target_id,
            "path": t["path"],
            "function": t["function"],
            "calls": row["calls"],
            "cumulative_ns": row["cumulative_ns"],
            "own_ns": row["own_ns"],
            "cumulative_share": cum_share,
            "own_share": own_share,
            "peak_memory_bytes": row["peak_memory_bytes"],
            "reachable_from_entry": t["reachable_from_entry"],
            "call_chains": t["call_chains"],
            "admission_status": status,
            "admission_reasons": adm_reasons,
            "exclusion_reasons": exc_reasons,
        })

    hotspots.sort(key=lambda h: (-h["cumulative_ns"], -h["calls"], h["target"]))
    admitted = [h["target"] for h in hotspots if h["admission_status"] == "admitted"]
    recommended = admitted[0] if admitted else None

    return {
        "schema": PLAN_SCHEMA,
        "status": "ready" if recommended else "no_admissible_hotspot",
        "snapshot_sha256": scope["manifest_sha256"],
        "entry": scope["entry_target"],
        "timing_phase": "diagnostic_only",
        "formal_timing_executed": False,
        "auto_apply": False,
        "recommended_target": recommended,
        "admitted_targets": admitted,
        "workloads": _workloads_for_snapshot(scope),
        "diagnostic_summary": {
            "total_entry_ns": total_entry_ns,
            "peak_memory_bytes": profile["peak_memory_bytes"],
            "profile_sha256": digest(profile),
        },
        "hotspots": hotspots,
        "scope": {
            "admissible_targets": scope["admissible_targets"],
            "unsuitable_targets": scope["unsuitable_targets"],
            "editable_scope": scope["editable_scope"],
            "protected_files": scope["protected_files"],
        },
        "diagnostic_profile": profile,
    }


def profile_live(root: Path) -> tuple[dict, dict]:
    """Run isolated Docker diagnostic profiling; never executes snapshot code on host."""
    inventory, members = repository._snapshot(root)
    scope = repository.analyze_scope(root)
    probe = docker.DockerRunner().doctor()
    if probe.get("status") != "ready":
        plan = {
            "schema": PLAN_SCHEMA,
            "status": "runner_unavailable",
            "error": str(probe.get("error", "docker unavailable"))[:200],
            "snapshot_sha256": scope["manifest_sha256"],
            "entry": scope["entry_target"],
            "timing_phase": "diagnostic_only",
            "formal_timing_executed": False,
            "auto_apply": False,
            "recommended_target": None,
            "admitted_targets": [],
            "workloads": _workloads_for_snapshot(scope),
            "diagnostic_summary": None,
            "hotspots": [],
            "scope": {
                "admissible_targets": scope["admissible_targets"],
                "unsuitable_targets": scope["unsuitable_targets"],
                "editable_scope": scope["editable_scope"],
                "protected_files": scope["protected_files"],
            },
            "diagnostic_profile": None,
        }
        return scope, plan

    payload = {
        "snapshot_sha256": scope["manifest_sha256"],
        "entry": scope["entry_target"],
        "targets": [t["target"] for t in scope["targets"]],
        "files": {
            name: base64.b64encode(data).decode("ascii")
            for name, data in members.items()
            if name.endswith(".py")
        },
    }
    res = docker._container(
        _CONTAINER_PROFILER,
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
    )
    if res.status != "ok" or not res.cleanup_verified:
        plan = {
            "schema": PLAN_SCHEMA,
            "status": "runner_unavailable" if res.status == "runner_unavailable" else "profile_failed",
            "error": (res.stderr or res.status)[:200],
            "snapshot_sha256": scope["manifest_sha256"],
            "entry": scope["entry_target"],
            "timing_phase": "diagnostic_only",
            "formal_timing_executed": False,
            "auto_apply": False,
            "recommended_target": None,
            "admitted_targets": [],
            "workloads": _workloads_for_snapshot(scope),
            "diagnostic_summary": None,
            "hotspots": [],
            "scope": {
                "admissible_targets": scope["admissible_targets"],
                "unsuitable_targets": scope["unsuitable_targets"],
                "editable_scope": scope["editable_scope"],
                "protected_files": scope["protected_files"],
            },
            "diagnostic_profile": None,
        }
        return scope, plan

    profile_data = json.loads(res.stdout)
    return scope, build_plan(root, profile_data)


def render_plan_md(plan: dict) -> str:
    """Render a Chinese EV-07 optimization plan Markdown report."""
    lines = [
        "# EvoLab · 仓库热点诊断与优化计划",
        "",
        "> **诊断采样与正式计时严格分离**：本报告仅记录 `timing_phase=diagnostic_only` 的热点定位与准入判断，未执行正式配对计时（`formal_timing_executed=False`），亦未自动改写仓库代码（`auto_apply=False`）。",
        "",
        f"- 计划状态：`{plan['status']}` · 快照摘要：`{plan['snapshot_sha256'][:16]}`",
        f"- 入口函数：`{plan['entry']}` · 推荐优化目标：`{plan['recommended_target'] or '无'}`",
    ]
    if plan.get("error"):
        lines.append(f"- 环境/诊断说明：`{plan['error']}`")
    ds = plan.get("diagnostic_summary")
    if ds:
        lines.append(
            f"- 入口诊断总耗时：`{ds['total_entry_ns']:,} ns` · 峰值内存：`{ds['peak_memory_bytes']:,} bytes` · 采样摘要：`{ds['profile_sha256'][:16]}`"
        )

    lines.extend([
        "",
        "## 热点函数与准入评估",
        "",
        "| 目标 | 调用次数 | 累计耗时 (ns) | 占比 | 自身耗时 (ns) | 峰值内存 (B) | 准入状态 | 准入/排除理由 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ])
    for h in plan["hotspots"]:
        reasons = ", ".join(h["admission_reasons"] or h["exclusion_reasons"])
        lines.append(
            f"| `{h['target']}` | {h['calls']} | {h['cumulative_ns']:,} | {h['cumulative_share']:.1%} | "
            f"{h['own_ns']:,} | {h['peak_memory_bytes']:,} | `{h['admission_status']}` | {reasons} |"
        )
    if not plan["hotspots"]:
        lines.append("| （无诊断样本） | 0 | 0 | 0.0% | 0 | 0 | `unavailable` | 未采集隔离热点 |")

    lines.extend([
        "",
        "## 绑定的代表性与保护负载",
        "",
        "| 负载名 | 角色 | 目标 | 说明 |",
        "| --- | --- | --- | --- |",
    ])
    for w in plan["workloads"]:
        lines.append(f"| `{w['name']}` | `{w['role']}` | `{w['target']}` | {w['description']} |")

    lines.extend([
        "",
        "## 变更边界与受保护文件",
        "",
        f"- 允许修改范围：`{', '.join(plan['scope']['editable_scope']) or '无'}`",
        f"- 受保护文件：`{', '.join(plan['scope']['protected_files'])}`",
    ])
    return "\n".join(lines) + "\n"


def save_plan(scope: dict, plan: dict, out_dir: Path, snapshot_root: Path | None = None) -> Path:
    out = out_dir.absolute()
    for part in (*out.parents, out):
        repository._check_path(part)
    if snapshot_root is not None and out.resolve().is_relative_to(snapshot_root.resolve()):
        raise ValueError("output must be outside snapshot")
    if out.exists():
        raise ValueError("output directory already exists")
    out.mkdir(parents=True, exist_ok=False)
    write_once(out / "scope.json", scope)
    write_once(out / "plan.json", plan)
    (out / "checksum.txt").write_text(digest(plan) + "\n", encoding="ascii", newline="\n")
    (out / "report.md").write_text(render_plan_md(plan), encoding="utf-8", newline="\n")
    return out


def verify_plan(folder: Path, snapshot_root: Path) -> dict:
    """Verify checksum, static scope parity, and recomputed optimization plan."""
    plan_file = folder / "plan.json"
    scope_file = folder / "scope.json"
    checksum_file = folder / "checksum.txt"
    if not (plan_file.is_file() and scope_file.is_file() and checksum_file.is_file()):
        raise ValueError("missing optimization plan files")
    stored_plan = read_json(plan_file)
    stored_scope = read_json(scope_file)
    if digest(stored_plan) != checksum_file.read_text(encoding="ascii").strip():
        raise ValueError("optimization plan checksum mismatch")
    if not isinstance(stored_plan, dict) or stored_plan.get("schema") != PLAN_SCHEMA:
        raise ValueError("invalid optimization plan schema")
    if stored_plan.get("timing_phase") != "diagnostic_only" or stored_plan.get("formal_timing_executed") is not False:
        raise ValueError("optimization plan violates diagnostic/timing separation")

    fresh_scope = repository.analyze_scope(snapshot_root)
    if digest(stored_scope) != digest(fresh_scope):
        raise ValueError("stored scope differs from current snapshot")

    if stored_plan.get("diagnostic_profile") is None:
        if stored_plan.get("status") not in ("runner_unavailable", "profile_failed"):
            raise ValueError("plan without diagnostic profile must be unavailable/failed")
        keys = ("admissible_targets", "unsuitable_targets", "editable_scope", "protected_files")
        if (stored_plan.get("recommended_target") is not None or stored_plan.get("admitted_targets") != []
                or stored_plan.get("auto_apply") is not False or stored_plan.get("hotspots") != []
                or stored_plan.get("snapshot_sha256") != fresh_scope["manifest_sha256"]
                or stored_plan.get("entry") != fresh_scope["entry_target"]
                or stored_plan.get("scope") != {key: fresh_scope[key] for key in keys}
                or stored_plan.get("workloads") != _workloads_for_snapshot(fresh_scope)
                or stored_plan.get("diagnostic_summary") is not None):
            raise ValueError("unavailable plan cannot admit targets or change scope")
        return stored_plan

    rebuilt = build_plan(snapshot_root, stored_plan["diagnostic_profile"])
    if digest(rebuilt) != digest(stored_plan):
        raise ValueError("stored optimization plan differs from recomputed plan")
    return stored_plan


def configure(actions):
    p = actions.add_parser("plan", allow_abbrev=False, help="diagnostic hotspot profiling and optimization plan")
    p.add_argument("snapshot", type=Path)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--profile-evidence", type=Path, help="recorded repo-diagnostic-profile-v1 JSON")
    mode.add_argument("--live", action="store_true", help="collect diagnostic hotspot profile inside Docker")
    mode.add_argument("--verify", type=Path, help="verify an exported optimization plan directory")
    p.add_argument("--out", type=Path, help="new output directory outside snapshot")


def execute(args):
    if args.verify is not None:
        plan = verify_plan(args.verify, args.snapshot)
        if args.out is not None:
            scope = repository.analyze_scope(args.snapshot)
            save_plan(scope, plan, args.out, args.snapshot)
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    if args.live:
        scope, plan = profile_live(args.snapshot)
    else:
        prof = read_json(args.profile_evidence)
        scope = repository.analyze_scope(args.snapshot)
        plan = build_plan(args.snapshot, prof)
    if args.out is not None:
        save_plan(scope, plan, args.out, args.snapshot)
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0 if plan["status"] in ("ready", "no_admissible_hotspot") else 2

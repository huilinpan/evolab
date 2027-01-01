"""EV-G06: Optimize a first verified generated function with dedicated workloads and paired retest.

Freezes the verified contract and incumbent implementation, constructs task-specific
workloads (including a small-input guard), verifies both incumbent and challenger
against the same independent acceptance plan inside Docker, and promotes the
challenger only on a reliable speedup without small-input or per-load regression.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import random
from uuid import uuid4

from evolab import benchmark
from evolab.contracts import digest
from evolab.evaluator.paired import (
    HEAD_TO_HEAD_PROTOCOL,
    decide_head_to_head,
    head_to_head_order,
    head_to_head_statistics,
    repeats,
)
from evolab.evidence import read_json, write_once
from evolab.generation import acceptance, codegen, imports, verification
from evolab.generation.acceptance import EventInput, GenerationCase, RankingInput
from evolab.generation.proposals import Provider
from evolab.generation.report import public_tests
from evolab.generation.spec import CollapseSpec, RankingSpec, Spec
from evolab.runner.docker import COLLAPSE_WORKER, IMAGE, OPTIONS, RANKING_WORKER
from evolab.runner.session import CleanupFailure, Rejected, Unavailable, session

SCHEMA_VERSION = "evolab-gen-optimize-v1"

GEN_OPT_PROTOCOL = {
    **HEAD_TO_HEAD_PROTOCOL,
    "seed": 20261227,
    "task_family": "generation_dedicated",
    "small_guard_load": "small_guard",
}

REASON_LABELS = {
    "reliable_speedup": "挑战者通过同一规格独立复核、同版校准与全部专用负载（含小输入保护）配对复测，稳定胜出，推荐替换为交付版本。",
    "identical_source": "挑战者源码与首个合格版完全一致，保留首个合格版。",
    "below_practical_threshold": "挑战者几何平均加速未达到实用门槛，保留首个合格版。",
    "small_input_regression": "挑战者在小输入保护负载 small_guard 上出现明显退化，保留首个合格版。",
    "load_regression": "挑战者在至少一档专用负载上出现退化，保留首个合格版。",
    "unreliable_interval": "95% 分层重采样区间下界未超过 1.00×，性能收益不可靠，保留首个合格版。",
    "calibration_noise_exceeded": "首个合格版同版校准波动超过噪声阈值，记为无法判定并保留首个合格版。",
    "retest_noise_exceeded": "配对复测波动超过稳定性上限，记为无法判定并保留首个合格版。",
    "runner_unavailable": "隔离执行环境不可用，未在宿主机运行候选，保留首个合格版。",
    "incumbent_ineligible": "首个合格版未通过独立复核，无法进入性能对比，记为无法判定。",
    "measurement_interrupted": "配对测量期间发生运行错误、超时或传输中断，记为无法判定并保留首个合格版。",
    "cleanup_failed": "容器清理未确认，记为无法判定并保留首个合格版。",
    "challenger_static_rejected": "挑战者未通过静态 AST 检查，已拒绝且未发起计时，保留首个合格版。",
    "challenger_gate_rejected": "挑战者未通过同一规格的独立正确性复核，已拒绝且未发起计时，保留首个合格版。",
}


def _ranking_load(
    name: str,
    *,
    orders_count: int,
    customers_count: int,
    cancel_ratio: float,
    refund_ratio: float,
    small_guard: bool,
    seed: int,
) -> tuple[RankingInput, dict]:
    rng = random.Random(f"{seed}/rank_customers/{name}")
    customers = tuple(range(1, customers_count + 1))
    target_cancel = int(round(orders_count * cancel_ratio))
    target_refund = int(round(orders_count * refund_ratio))
    target_paid = orders_count - target_cancel - target_refund
    if target_paid < 3:
        raise ValueError("ranking workload requires paid orders")

    orders: list[tuple[int, int, str]] = []
    # Deterministic anchor orders ensure net vs paid diverges cleanly on refund-bearing loads.
    orders.append((1, 50_000, "paid"))
    orders.append((2, 30_000, "paid"))
    orders.append((3, 20_000, "paid"))
    rem_paid = target_paid - 3
    rem_refund = target_refund
    if rem_refund > 0:
        orders.append((1, -45_000, "refund"))
        rem_refund -= 1

    # Spread remaining orders across requested customers plus a small outsider pool.
    pool_hi = customers_count + max(2, customers_count // 10)
    for _ in range(rem_paid):
        owner = rng.randint(2, pool_hi)
        cents = rng.randint(50, 2_500)
        orders.append((owner, cents, "paid"))
    for _ in range(rem_refund):
        owner = rng.randint(1, pool_hi)
        cents = -rng.randint(50, 1_500)
        orders.append((owner, cents, "refund"))
    for _ in range(target_cancel):
        owner = rng.randint(1, pool_hi)
        cents = rng.randint(100, 9_000)
        orders.append((owner, cents, "cancelled"))
    rng.shuffle(orders)

    actual_cancel = sum(1 for _, _, st in orders if st == "cancelled")
    actual_refund = sum(1 for _, _, st in orders if st == "refund")
    profile = {
        "orders_count": len(orders),
        "customers_count": len(customers),
        "cancel_ratio": round(actual_cancel / len(orders), 4),
        "refund_ratio": round(actual_refund / len(orders), 4),
        "small_guard": small_guard,
    }
    return RankingInput(orders=tuple(orders), customers=customers), profile


def _collapse_load(name: str, *, seed: int) -> tuple[EventInput, dict]:
    rng = random.Random(f"{seed}/collapse_runs/{name}")
    events: list[int] = []
    if name == "small_guard":
        for val, count in ((4, 3), (1, 2), (4, 4), (-2, 2), (0, 3), (7, 1), (7, 3), (-2, 2), (9, 4), (1, 8)):
            events.extend([val] * count)
        small_guard = True
    elif name == "long_runs":
        while len(events) < 2048:
            val = rng.randrange(-100, 101)
            events.extend([val] * rng.randint(32, 64))
        events = events[:2048]
        small_guard = False
    elif name == "alternating":
        events = [1 if i % 2 == 0 else -1 for i in range(2048)]
        small_guard = False
    elif name == "mixed_runs":
        while len(events) < 2048:
            val = rng.choice((0, 1, -1, rng.randrange(-500, 501)))
            events.extend([val] * rng.choice((1, 1, 2, 4, 16)))
        events = events[:2048]
        small_guard = False
    else:
        raise ValueError(f"unknown collapse load: {name}")
    runs = sum(1 for i, v in enumerate(events) if i == 0 or v != events[i - 1])
    profile = {
        "events_count": len(events),
        "runs_count": runs,
        "compression_ratio": round(runs / len(events), 4) if events else 1.0,
        "small_guard": small_guard,
    }
    return EventInput(events=tuple(events)), profile


def build_workloads(
    spec: Spec,
    *,
    protocol: dict = GEN_OPT_PROTOCOL,
) -> tuple[dict[str, list[GenerationCase]], dict[str, dict]]:
    """Construct dedicated spec-aware workloads with independent oracle labels."""
    seed = protocol["seed"]
    loads: dict[str, list[GenerationCase]] = {}
    profiles: dict[str, dict] = {}
    if isinstance(spec, RankingSpec):
        configs = (
            ("small_guard", dict(orders_count=48, customers_count=16, cancel_ratio=0.125, refund_ratio=0.125, small_guard=True)),
            ("high_cancel", dict(orders_count=480, customers_count=48, cancel_ratio=0.60, refund_ratio=0.10, small_guard=False)),
            ("high_refund", dict(orders_count=480, customers_count=48, cancel_ratio=0.10, refund_ratio=0.50, small_guard=False)),
            ("many_customers", dict(orders_count=600, customers_count=160, cancel_ratio=0.15, refund_ratio=0.20, small_guard=False)),
        )
        for name, cfg in configs:
            inp, prof = _ranking_load(name, seed=seed, **cfg)
            loads[name] = [acceptance.checked(spec, name, inp)]
            profiles[name] = prof
    elif isinstance(spec, CollapseSpec):
        for name in ("small_guard", "long_runs", "alternating", "mixed_runs"):
            inp, prof = _collapse_load(name, seed=seed)
            loads[name] = [acceptance.checked(spec, name, inp)]
            profiles[name] = prof
    else:
        raise ValueError(f"unsupported generation spec: {type(spec).__name__}")
    return loads, profiles


def rule_optimize(spec: Spec) -> str:
    """Offline deterministic optimization candidate passing static AST checks."""
    if isinstance(spec, CollapseSpec):
        return (
            "def collapse_runs(events) -> list[int]:\n"
            "    if not events:\n"
            "        return []\n"
            "    prev = events[0]\n"
            "    result = [prev]\n"
            "    for event in events:\n"
            "        if event != prev:\n"
            "            result.append(event)\n"
            "            prev = event\n"
            "    return result\n"
        )
    condition = {"net": 'status != "cancelled"', "paid": 'status == "paid"'}[spec.metric]
    return (
        "def rank_customers(orders, customers) -> list[int]:\n"
        "    if not customers:\n"
        "        return []\n"
        "    totals = dict.fromkeys(customers, 0)\n"
        "    for customer, cents, status in orders:\n"
        f"        if {condition} and customer in totals:\n"
        "            totals[customer] += cents\n"
        "    pairs = [(-total, customer) for customer, total in totals.items()]\n"
        "    pairs.sort()\n"
        f"    return [customer for _, customer in pairs[:{spec.k:d}]]\n"
    )


def _generation_cost(gen_dir: Path, plan: acceptance.AcceptancePlan) -> dict:
    report_path = gen_dir / "report.json"
    prior = {}
    if report_path.is_file():
        try:
            loaded = read_json(report_path)
            if isinstance(loaded, dict):
                prior = loaded
        except ValueError:
            prior = {}
    provider = prior.get("provider") if isinstance(prior.get("provider"), dict) else {}
    return {
        "source_command": prior.get("command"),
        "origin": provider.get("origin") or (prior.get("candidate", {}) or {}).get("origin"),
        "model_requests": provider.get("requests", 0) if type(provider.get("requests")) is int else 0,
        "replays": provider.get("replays", 0) if type(provider.get("replays")) is int else 0,
        "repair_rounds": prior.get("repair_rounds", 0) if type(prior.get("repair_rounds")) is int else 0,
        "generation_elapsed_ms": prior.get("elapsed_ms") if type(prior.get("elapsed_ms")) is int else None,
        "spec_sha256": plan.spec_sha256,
        "oracle_version": plan.oracle_version,
        "holdout_version": plan.holdout_version,
    }


def _compact_gate(report: dict) -> dict:
    return {
        "status": report["status"],
        "deliverable": report["deliverable"],
        "public_summary": report["public_summary"],
        "properties": report["properties"],
        "holdout": report["holdout"],
        "executions": report["executions"],
    }


def _collect_phase(
    phase: str,
    task: str,
    load_names: list[str],
    groups: dict[str, list[GenerationCase]],
    pilots: dict[str, int],
    inc_src: str,
    chl_src: str,
    protocol: dict,
    *,
    checkpoint=lambda: None,
) -> dict:
    raw = []
    warmups = {load: [] for load in load_names}
    samples = []
    sessions = []
    cleanup = []

    try:
        with session(inc_src, task=task) as inc_client:
            sessions.append(inc_client.name)
            cleanup.append(True)
            checkpoint()
            with session(chl_src, task=task) as chl_client:
                sessions.append(chl_client.name)
                cleanup.append(True)
                sides = {"incumbent": inc_client, "challenger": chl_client}
                for load in load_names:
                    if load not in pilots:
                        checkpoint()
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
                            checkpoint()
                            ns = sides[side].measure(batch_cases)
                            samples.append({"step": [side, "warmup", phase, load, w_idx, count], "ns": ns})
                            w_vals[side + "_ns"] = ns
                        warmups[load].append({"order": w_order, **w_vals})
                    for p_idx in range(protocol["pairs"][phase]):
                        p_order = head_to_head_order(p_idx)
                        p_vals = {}
                        for side in p_order:
                            checkpoint()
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


def _refine_decision(decision: dict, protocol: dict) -> dict:
    out = dict(decision)
    guard = protocol.get("small_guard_load", "small_guard")
    if out.get("reason") == "load_regression" and guard in out.get("failed_loads", []):
        out["reason"] = "small_input_regression"
    return out


def run_optimization(
    gen_dir: Path,
    *,
    challenger_source: str | None = None,
    challenger_origin: str = "local_candidate",
    challenger_id: str = "challenger",
    replay_candidate: Path | None = None,
    use_rule_optimize: bool = False,
    protocol: dict = GEN_OPT_PROTOCOL,
) -> tuple[dict, str, str]:
    """Optimize a verified generated solution under isolated correctness & paired timing."""
    plan, incumbent_source = imports.recheck(gen_dir)
    spec = plan.spec

    chosen = sum(x is not None for x in (challenger_source, replay_candidate)) + int(bool(use_rule_optimize))
    if chosen != 1:
        raise ValueError("specify exactly one of challenger_source, replay_candidate, or use_rule_optimize")
    if replay_candidate is not None:
        provider = Provider(replay=replay_candidate)
        challenger_source = provider.propose(spec, examples=public_tests(plan))
        challenger_origin = "replay"
        challenger_id = replay_candidate.stem
    elif use_rule_optimize:
        challenger_source = rule_optimize(spec)
        challenger_origin = "rule_optimize"
        challenger_id = "rule-opt"

    assert challenger_source is not None
    incumbent_source = incumbent_source.replace("\r\n", "\n")
    challenger_source = challenger_source.replace("\r\n", "\n")
    loads_map, load_profiles = build_workloads(spec, protocol=protocol)
    load_names = list(loads_map)
    worker = RANKING_WORKER if isinstance(spec, RankingSpec) else COLLAPSE_WORKER

    record = {
        "schema": SCHEMA_VERSION,
        "id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ-") + uuid4().hex[:8],
        "task": spec.entry,
        "spec": spec.model_dump(mode="json"),
        "spec_sha256": plan.spec_sha256,
        "oracle_version": plan.oracle_version,
        "holdout_version": plan.holdout_version,
        "protocol": dict(protocol),
        "load_names": load_names,
        "workload_profiles": load_profiles,
        "inputs": {
            name: digest([c.model_dump(mode="json") for c in cases])
            for name, cases in loads_map.items()
        },
        "worker": digest(worker),
        "image": IMAGE,
        "options": OPTIONS,
        "generation_cost": _generation_cost(gen_dir, plan),
        "incumbent": {"id": "incumbent", "sha256": digest(incumbent_source)},
        "challenger": {"id": challenger_id, "sha256": digest(challenger_source), "origin": challenger_origin},
        "identical_source": incumbent_source == challenger_source,
        "correctness": {},
        "challenger_counterexample": None,
        "pilots": {},
        "calibration": None,
        "retest": None,
        "order_audit": None,
        "summary": None,
    }

    try:
        codegen.check_source(challenger_source, spec)
    except (SyntaxError, ValueError, RecursionError, OverflowError) as exc:
        record["correctness"]["challenger"] = {"status": "invalid_source", "reason": str(exc)[:160]}
        record["summary"] = {
            "decision": "challenger_rejected",
            "winner": "incumbent",
            "reason": "challenger_static_rejected",
            "failed_loads": [],
        }
        return record, incumbent_source, challenger_source

    inc_ver = verification.verify(incumbent_source, plan)
    record["correctness"]["incumbent"] = _compact_gate(inc_ver)
    if inc_ver["status"] in ("runner_unavailable", "cleanup_failed"):
        record["summary"] = {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": inc_ver["status"],
            "failed_loads": [],
        }
        return record, incumbent_source, challenger_source
    if inc_ver["status"] != "verified":
        record["summary"] = {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": "incumbent_ineligible",
            "failed_loads": [],
        }
        return record, incumbent_source, challenger_source

    chl_ver = verification.verify(challenger_source, plan)
    record["correctness"]["challenger"] = _compact_gate(chl_ver)
    if chl_ver["status"] in ("runner_unavailable", "cleanup_failed"):
        record["summary"] = {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": chl_ver["status"],
            "failed_loads": [],
        }
        return record, incumbent_source, challenger_source
    if chl_ver["status"] != "verified":
        record["challenger_counterexample"] = chl_ver.get("counterexample")
        record["summary"] = {
            "decision": "challenger_rejected",
            "winner": "incumbent",
            "reason": "challenger_gate_rejected",
            "failed_loads": [],
            "gate_status": chl_ver["status"],
        }
        return record, incumbent_source, challenger_source

    pilots: dict[str, int] = {}
    with benchmark.exclusive():
        cal_run = _collect_phase(
            "calibration", spec.entry, load_names, loads_map, pilots,
            incumbent_source, incumbent_source, protocol,
        )
        record["pilots"] = dict(pilots)
        if cal_run["state"] != "complete":
            record["calibration"] = cal_run
            record["summary"] = {
                "decision": "inconclusive",
                "winner": "incumbent",
                "reason": "cleanup_failed" if cal_run["state"] == "cleanup_failed" else "measurement_interrupted",
                "failed_loads": [],
            }
            return record, incumbent_source, challenger_source

        cal_stats = head_to_head_statistics(cal_run["raw"], "calibration", loads=load_names, protocol=protocol)
        record["calibration"] = {**cal_run, "stats": cal_stats}
        cal_check = decide_head_to_head(cal_stats, None, identical=record["identical_source"], protocol=protocol)
        if cal_check["reason"] == "calibration_noise_exceeded":
            record["order_audit"] = cal_stats["order_audit"]
            record["summary"] = cal_check
            return record, incumbent_source, challenger_source

        if record["identical_source"]:
            record["order_audit"] = cal_stats["order_audit"]
            record["summary"] = {
                "decision": "keep_incumbent",
                "winner": "incumbent",
                "reason": "identical_source",
                "failed_loads": [],
            }
            return record, incumbent_source, challenger_source

        ret_run = _collect_phase(
            "retest", spec.entry, load_names, loads_map, pilots,
            incumbent_source, challenger_source, protocol,
        )
        if ret_run["state"] != "complete":
            record["retest"] = ret_run
            record["summary"] = {
                "decision": "inconclusive",
                "winner": "incumbent",
                "reason": "cleanup_failed" if ret_run["state"] == "cleanup_failed" else "measurement_interrupted",
                "failed_loads": [],
            }
            return record, incumbent_source, challenger_source

    ret_stats = head_to_head_statistics(ret_run["raw"], "retest", loads=load_names, protocol=protocol)
    record["retest"] = {**ret_run, "stats": ret_stats}
    record["order_audit"] = ret_stats["order_audit"]
    decision = _refine_decision(
        decide_head_to_head(cal_stats, ret_stats, identical=False, protocol=protocol),
        protocol,
    )
    decision.update(G=ret_stats["G"], worst=ret_stats["worst"], interval=ret_stats["interval"])
    record["summary"] = decision
    return record, incumbent_source, challenger_source


def _spec_from_record(record: dict) -> Spec:
    raw = record.get("spec")
    if not isinstance(raw, dict):
        raise ValueError("missing generation spec in optimization archive")
    contract = CollapseSpec if raw.get("entry") == "collapse_runs" else RankingSpec
    spec = contract.model_validate(raw)
    if digest(spec.model_dump()) != record.get("spec_sha256"):
        raise ValueError("spec_sha256 mismatch in optimization archive")
    if spec.entry != record.get("task"):
        raise ValueError("task mismatch in optimization archive")
    return spec


def verify_record(record: dict) -> dict:
    """Strictly recompute workloads, alternating order audit, paired stats, and decision."""
    if not isinstance(record, dict) or record.get("schema") != SCHEMA_VERSION:
        raise ValueError("invalid generation optimization archive schema")
    protocol = record.get("protocol")
    if not isinstance(protocol, dict) or digest(protocol) != digest(GEN_OPT_PROTOCOL):
        raise ValueError("generation optimization protocol mismatch")

    spec = _spec_from_record(record)
    loads_map, load_profiles = build_workloads(spec, protocol=protocol)
    load_names = list(loads_map)
    if record.get("load_names") != load_names:
        raise ValueError("workload list mismatch")
    if digest(record.get("workload_profiles")) != digest(load_profiles):
        raise ValueError("workload profiles mismatch")
    expected_inputs = {
        name: digest([c.model_dump(mode="json") for c in cases])
        for name, cases in loads_map.items()
    }
    if record.get("inputs") != expected_inputs:
        raise ValueError("workload fingerprints mismatch")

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
    worker = RANKING_WORKER if isinstance(spec, RankingSpec) else COLLAPSE_WORKER
    verify_traces(record, load_names, worker=worker, image=IMAGE, options=OPTIONS)
    plan = acceptance.make_plan(spec)
    if (record.get("oracle_version") != plan.oracle_version or record.get("holdout_version") != plan.holdout_version
            or any(record["generation_cost"].get(k) != record[k] for k in ("spec_sha256", "oracle_version", "holdout_version"))):
        raise ValueError("generation contract mismatch")
    if cal is not None:
        for side in ("incumbent", "challenger"):
            gate = record.get("correctness", {}).get(side, {})
            receipts = gate.get("executions", [])
            if (gate.get("status") != "verified" or gate.get("deliverable") is not True
                    or [r.get("phase") for r in receipts] != ["development", "holdout"]
                    or any(r.get("cleanup_verified") is not True or not r.get("container")
                           or r.get("transport") != "ok" or r.get("returncode") != 0 for r in receipts)):
                raise ValueError("missing independent correctness receipts")
            for key in ("public_summary", "properties", "holdout"):
                result = gate.get(key, {})
                if (result.get("status") != "passed" or result.get("passed") != result.get("total")
                        or type(result.get("total")) is not int or result["total"] <= 0
                        or key == "holdout" and result["total"] != len(plan.holdout)):
                    raise ValueError("incomplete correctness checks")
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

    cal_stats = head_to_head_statistics(cal["raw"], "calibration", loads=load_names, protocol=protocol)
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

    ret_stats = head_to_head_statistics(ret["raw"], "retest", loads=load_names, protocol=protocol)
    if digest(ret_stats) != digest(ret.get("stats")):
        raise ValueError("retest statistics mismatch")
    if digest(ret_stats["order_audit"]) != digest(record.get("order_audit")):
        raise ValueError("retest order audit mismatch")

    expected = _refine_decision(
        decide_head_to_head(cal_stats, ret_stats, identical=record["identical_source"], protocol=protocol),
        protocol,
    )
    expected.update(G=ret_stats["G"], worst=ret_stats["worst"], interval=ret_stats["interval"])
    if digest(expected) != digest(summary):
        raise ValueError("optimization decision differs from recomputed paired statistics")
    return record


def render(record: dict) -> str:
    """Render an auditable report explicitly separating generation cost, correctness, and timing."""
    s = record["summary"]
    gc = record["generation_cost"]
    reason = s["reason"]
    lines = [
        f"# EvoLab · 生成函数性能优化验收报告 · {record['task']}",
        "",
        f"**裁决：`{s['decision']}` · 交付版本：`{s['winner']}`**",
        "",
        REASON_LABELS.get(reason, reason),
        "",
        f"- 运行编号 `{record['id']}` · 协议版本 `v{record['protocol']['version']}` · 专用种子 `{record['protocol']['seed']}`",
        f"- 现任（首个合格版）`{record['incumbent']['sha256'][:12]}` vs 挑战者 `{record['challenger']['id']}` (`{record['challenger']['sha256'][:12]}`, 来源 `{record['challenger']['origin']}`)",
        "",
        "## 生成与修复成本",
        "",
        f"- 来源命令：`{gc.get('source_command') or '未采集'}` · 来源类型：`{gc.get('origin') or '未采集'}`",
        f"- 模型请求数：`{gc['model_requests']}` · 离线回放数：`{gc['replays']}` · 修复轮次：`{gc['repair_rounds']}`",
        f"- 生成/修复耗时：`{gc['generation_elapsed_ms']} ms`" if gc.get("generation_elapsed_ms") is not None else "- 生成/修复耗时：未采集",
        "",
        "## 正确性复核",
        "",
        f"- 规格摘要：`{record['spec_sha256'][:16]}` · 判据版本：`{record['oracle_version']}` · 保留集版本：`{record['holdout_version']}`",
    ]
    for side_label, side_key in (("现任（首个合格版）", "incumbent"), ("挑战者", "challenger")):
        gate = record["correctness"].get(side_key)
        if gate:
            lines.append(f"- {side_label}：`{gate['status']}`")
    if record.get("challenger_counterexample"):
        ce = record["challenger_counterexample"]
        lines.append(f"- 挑战者公开反例：用例 `{ce.get('id')}` · 状态 `{ce.get('status')}` · 首错索引 `{ce.get('first_difference')}`（已拒绝且未发起计时）")

    lines.extend([
        "",
        "## 函数配对耗时",
        "",
        f"- 预设门槛：几何平均 G ≥ `{record['protocol']['min_geomean']:.2f}×`，最差负载（含 `small_guard`）≥ `{record['protocol']['min_per_load']:.2f}×`，95% 区间下界 > `1.00×`",
        "",
        "### 专用负载画像",
        "",
        "| 负载 | 规模与比例画像 | 小输入保护 |",
        "| --- | --- | --- |",
    ])
    for name in record["load_names"]:
        prof = record["workload_profiles"][name]
        desc = ", ".join(f"{k}={v}" for k, v in prof.items() if k != "small_guard")
        lines.append(f"| {name} | {desc} | {'是' if prof.get('small_guard') else '否'} |")

    if record.get("order_audit"):
        oa = record["order_audit"]
        lines.extend([
            "",
            f"- 配对顺序核查：`verified={oa['verified']}` · 共 `{oa['total_pairs']}` 对"
            f"（偶对 `[incumbent, challenger]` `{oa['even_pairs']}` 对，奇对 `[challenger, incumbent]` `{oa['odd_pairs']}` 对）",
        ])

    cal = record.get("calibration")
    if cal and cal.get("state") == "complete":
        lines.extend(["", "### 首个合格版同版校准", "", "| 负载 | 中位比 | 相对 IQR | 偶对中位 | 奇对中位 |", "| --- | ---: | ---: | ---: | ---: |"])
        for load, st in cal["stats"]["loads"].items():
            lines.append(f"| {load} | {st['median']:.3f}× | {st['relative_iqr']:.2%} | {st['even_median']:.3f}× | {st['odd_median']:.3f}× |")

    ret = record.get("retest")
    if ret and ret.get("state") == "complete":
        st = ret["stats"]
        lo, hi = st["interval"]
        lines.extend([
            "", "### 现任 vs 挑战者交替配对复测", "",
            f"几何平均 **G = {st['G']:.3f}×** · 最差负载 **{st['worst']:.3f}×** · 95% 分层重采样区间 **`[{lo:.3f}, {hi:.3f}]`**。",
            "", "| 负载 | 中位比 (现任/挑战者) | 相对 IQR | 偶对中位 | 奇对中位 |", "| --- | ---: | ---: | ---: | ---: |",
        ])
        for load, ls in st["loads"].items():
            lines.append(f"| {load} | {ls['median']:.3f}× | {ls['relative_iqr']:.2%} | {ls['even_median']:.3f}× | {ls['odd_median']:.3f}× |")

    if s.get("failed_loads"):
        lines.extend(["", f"受影响负载：`{', '.join(s['failed_loads'])}`"])
    return "\n".join(lines) + "\n"


def save(record: dict, incumbent_source: str, challenger_source: str, out_dir: Path) -> Path:
    if out_dir.exists():
        raise ValueError("output directory already exists")
    checked = verify_record(record)
    if digest(incumbent_source) != checked["incumbent"]["sha256"]:
        raise ValueError("incumbent source digest mismatch")
    if digest(challenger_source) != checked["challenger"]["sha256"]:
        raise ValueError("challenger source digest mismatch")
    selected_source = (
        challenger_source if checked["summary"]["decision"] == "challenger_wins" else incumbent_source
    )
    out_dir.mkdir(parents=True, exist_ok=False)
    write_once(out_dir / "optimize.json", checked)
    (out_dir / "checksum.txt").write_text(digest(checked) + "\n", encoding="ascii", newline="\n")
    (out_dir / "report.md").write_text(render(checked), encoding="utf-8", newline="\n")
    (out_dir / "incumbent.py").write_text(incumbent_source, encoding="utf-8", newline="\n")
    (out_dir / "challenger.py").write_text(challenger_source, encoding="utf-8", newline="\n")
    (out_dir / "selected.py").write_text(selected_source, encoding="utf-8", newline="\n")
    return out_dir


def replay(folder: Path) -> tuple[dict, str, str]:
    archive = folder / "optimize.json" if folder.is_dir() else folder
    base = archive.parent
    checksum_file = base / "checksum.txt"
    if not archive.is_file() or not checksum_file.is_file():
        raise ValueError("missing generation optimization archive or checksum")
    raw = read_json(archive)
    if digest(raw) != checksum_file.read_text(encoding="ascii").strip():
        raise ValueError("generation optimization checksum mismatch")
    checked = verify_record(raw)
    inc_path, chl_path, sel_path = base / "incumbent.py", base / "challenger.py", base / "selected.py"
    if not (inc_path.is_file() and chl_path.is_file() and sel_path.is_file()):
        raise ValueError("missing source artifacts in optimization archive")
    inc_src = inc_path.read_text(encoding="utf-8")
    chl_src = chl_path.read_text(encoding="utf-8")
    sel_src = sel_path.read_text(encoding="utf-8")
    if digest(inc_src) != checked["incumbent"]["sha256"] or digest(chl_src) != checked["challenger"]["sha256"]:
        raise ValueError("archived source sha256 mismatch")
    expected_sel = chl_src if checked["summary"]["decision"] == "challenger_wins" else inc_src
    if sel_src != expected_sel:
        raise ValueError("archived selected.py does not match decision")
    return checked, inc_src, chl_src

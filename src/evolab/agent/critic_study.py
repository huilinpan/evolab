"""EV-12: Controlled comparison of Basic Tests vs Property Testing vs Critic Probes.

Strictly enforces input-only critic probes (the controller computes every expected
answer via its independent reference oracle), runs live evaluations exclusively
inside Docker containers (zero host candidate execution), compares equal case budgets
plus a 6-proposal vs (5-proposal + 1-critic) budget model, and issues an explicit
negative conclusion when Critic adds zero incremental detections.
"""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import random
from time import monotonic

from evolab.benchmarks import buggy_set, d01, tasks
from evolab.contracts import Candidate, Case, digest
from evolab.evaluator.judge import judge
from evolab.evidence import read_json, write_once
from evolab.runner.docker import DockerRunner

STUDY_SCHEMA = "evolab-critic-study-v1"
OBS_SCHEMA = "evolab-critic-observations-v1"
PROBES_PER_SUITE = 12


def _make_case(task: str, cid: str, raw_inputs: dict):
    """Controller-owned ground truth computation: Critic/Property supply inputs ONLY."""
    if task == "D01":
        events = tuple(tuple(pair) for pair in raw_inputs["events"])
        window = raw_inputs["window"]
        exp = tuple(d01.reference(events, window))
        return Case(id=cid, events=events, window=window, expected=exp)
    if task == "D02":
        orders = tuple(tuple(pair) for pair in raw_inputs["orders"])
        customers = tuple(raw_inputs["customers"])
        tmp = tasks.OrderCase(id=cid, orders=orders, customers=customers, expected=(0,) * len(customers))
        return tmp.model_copy(update={"expected": tasks.reference(tmp)})
    if task == "D03":
        documents = tuple(raw_inputs["documents"])
        terms = tuple(raw_inputs["terms"])
        tmp = tasks.TextCase(id=cid, documents=documents, terms=terms, expected=(0,) * len(terms))
        return tmp.model_copy(update={"expected": tasks.reference(tmp)})
    raise ValueError(f"unsupported task: {task!r}")


def _property_inputs(task: str) -> list[dict]:
    """Deterministic metamorphic + seeded randomized property inputs (12 per task)."""
    rng = random.Random(f"ev12-prop-{task}")
    out: list[dict] = []
    if task == "D01":
        out.append({"events": [(0, 0), (1, 1), (2, 0)], "window": 5})
        out.append({"events": [(0, 0), (5, 0), (6, 1)], "window": 5})
        for _ in range(PROBES_PER_SUITE - len(out)):
            width = rng.choice((1, 3, 10, 50))
            t = rng.choice((0, 10, 1000))
            ev = []
            for _ in range(rng.randint(4, 24)):
                t += rng.choice((0, 1, width - 1, width, width + 1))
                ev.append((t, rng.randrange(0, 6)))
            out.append({"events": ev, "window": width})
    elif task == "D02":
        out.append({"orders": [(7, 50), (7, 50)], "customers": [7, 7]})
        out.append({"orders": [(0, -10), (0, -10), (2, 5), (2, 5)], "customers": [0, 2, 9]})
        for _ in range(PROBES_PER_SUITE - len(out)):
            orders = [(rng.randrange(0, 8), rng.choice((-200, -1, 0, 1, 50, 200))) for _ in range(rng.randint(4, 24))]
            customers = [rng.randrange(0, 10) for _ in range(rng.randint(2, 10))]
            out.append({"orders": orders, "customers": customers})
    elif task == "D03":
        out.append({"documents": ["alpha\nbeta", "alpha"], "terms": ["alpha", "beta"]})
        out.append({"documents": ["red  blue\ngreen\tred", "green"], "terms": ["red", "green", "blue"]})
        vocab = ["alpha", "BETA", "gamma", "x!", "Straße", "猫"]
        for _ in range(PROBES_PER_SUITE - len(out)):
            docs = [
                rng.choice((" ", "  ", "\t", "\n")).join(rng.choice(vocab) for _ in range(rng.randint(1, 6)))
                for _ in range(rng.randint(1, 6))
            ]
            terms = [rng.choice(vocab) for _ in range(rng.randint(1, 5))]
            out.append({"documents": docs, "terms": terms})
    return out[:PROBES_PER_SUITE]


def _critic_inputs(task: str) -> list[dict]:
    """Targeted boundary/precision/Unicode Critic inputs (12 per task, equal budget to Property)."""
    if task == "D01":
        raw = [
            {"events": [(2**53, 1), (2**53 + 1, 2)], "window": 1},
            {"events": [(2**53 + 2, 7), (2**53 + 3, 7), (2**53 + 4, 8)], "window": 2},
            {"events": [(0, 0), (1, 0), (2, 1)], "window": 5},
            {"events": [(0, 1), (5, 2)], "window": 5},
            {"events": [(0, 1), (3, 1), (5, 2)], "window": 5},
            {"events": [(10, 0), (10, 0), (10, 1)], "window": 1},
            {"events": [(0, 1), (1, 2), (2, 3), (100, 4)], "window": 1},
            {"events": [(2**54, 0), (2**54 + 1, 0), (2**54 + 2, 1)], "window": 1},
            {"events": [(0, 99), (4, 99), (5, 99), (9, 99)], "window": 5},
            {"events": [(0, 0)], "window": 1},
            {"events": [], "window": 1},
            {"events": [(100, 1), (100, 2), (101, 1), (102, 3)], "window": 2},
        ]
    elif task == "D02":
        raw = [
            {"orders": [(1, 2**53), (1, 1)], "customers": [1]},
            {"orders": [(0, 2**53), (0, 1), (0, -1)], "customers": [0, 0]},
            {"orders": [(7, 50), (7, 50)], "customers": [7]},
            {"orders": [(7, 120), (2, 15), (7, -50)], "customers": [7, 2]},
            {"orders": [], "customers": [1, 1]},
            {"orders": [(3, -2**53), (3, -1)], "customers": [3]},
            {"orders": [(0, 0), (0, 0)], "customers": [0, 1, 0]},
            {"orders": [(5, -100), (5, -100)], "customers": [5]},
            {"orders": [(9, 10**16), (9, 3)], "customers": [9]},
            {"orders": [(1, 10), (2, -10), (1, 10)], "customers": [2, 1, 2]},
            {"orders": [], "customers": []},
            {"orders": [(4, 1), (4, -1), (4, 1)], "customers": [4]},
        ]
    elif task == "D03":
        raw = [
            {"documents": ["ﬁle ẞ"], "terms": ["FILE", "SS"]},
            {"documents": ["ﬂoor", "FLOOR"], "terms": ["floor", "ﬂoor"]},
            {"documents": ["alpha\nbeta", "alpha"], "terms": ["alpha", "beta"]},
            {"documents": ["Red red blue", "RED"], "terms": ["red", "BLUE"]},
            {"documents": ["Straße 猫", "猫"], "terms": ["STRASSE", "猫", "猫"]},
            {"documents": ["a\rb\vc\fd", "b"], "terms": ["a", "b", "c", "d"]},
            {"documents": ["ẞ", "ß", "ss"], "terms": ["SS", "ß"]},
            {"documents": ["", "   \n\t  "], "terms": ["a"]},
            {"documents": ["z", "z", "z"], "terms": ["z", "Z"]},
            {"documents": ["a! aa", "a\tb"], "terms": ["a", "A!", "aa"]},
            {"documents": ["Σ σ ς"], "terms": ["σ", "Σ"]},
            {"documents": [], "terms": []},
        ]
    else:
        raise ValueError(task)
    return raw[:PROBES_PER_SUITE]


def build_suites() -> dict[str, dict[str, list]]:
    """Build equal-budget Property and Critic suites plus Basic examples for D01, D02, D03."""
    suites: dict[str, dict[str, list]] = {}
    for task in ("D01", "D02", "D03"):
        spec, _, _ = tasks.load_task(task)
        basic_cases = [c.model_copy(update={"id": f"basic-{c.id}"}) for c in spec.examples]
        prop_cases = [_make_case(task, f"prop-{i:02d}", inp) for i, inp in enumerate(_property_inputs(task))]
        critic_cases = [_make_case(task, f"critic-{i:02d}", inp) for i, inp in enumerate(_critic_inputs(task))]
        suites[task] = {"basic": basic_cases, "property": prop_cases, "critic": critic_cases}
    return suites


def suites_sha256(suites: dict) -> str:
    payload = {
        task: {
            sname: [c.model_dump(mode="json") for c in clist]
            for sname, clist in smap.items()
        }
        for task, smap in suites.items()
    }
    return digest(payload)


def _compute_summary(observations: list[dict], suites: dict, *, elapsed_ms: int) -> tuple[dict, dict]:
    buggy = [o for o in observations if o["is_buggy"]]
    controls = [o for o in observations if not o["is_buggy"]]

    basic_caught = sum(1 for o in buggy if o["basic_caught"])
    prop_total = sum(1 for o in buggy if o["property_caught"])
    prop_inc = sum(1 for o in buggy if o["property_caught"] and not o["basic_caught"])
    critic_total = sum(1 for o in buggy if o["critic_caught"])
    critic_inc = sum(
        1 for o in buggy if o["critic_caught"] and not o["basic_caught"] and not o["property_caught"]
    )
    total_caught = sum(1 for o in buggy if o["basic_caught"] or o["property_caught"] or o["critic_caught"])

    fp = {
        "basic": sum(1 for o in controls if o["basic_caught"]),
        "property": sum(1 for o in controls if o["property_caught"]),
        "critic": sum(1 for o in controls if o["critic_caught"]),
    }

    repro_denom = 0
    repro_num = 0
    for o in buggy:
        for sname in ("basic", "property", "critic"):
            if o[f"{sname}_caught"]:
                repro_denom += 1
                if o[f"{sname}_reproduced"]:
                    repro_num += 1
    repro_rate = round(repro_num / repro_denom, 4) if repro_denom else 1.0

    total_basic_cases = sum(len(suites[t]["basic"]) for t in ("D01", "D02", "D03"))
    total_prop_cases = sum(len(suites[t]["property"]) for t in ("D01", "D02", "D03"))
    total_critic_cases = sum(len(suites[t]["critic"]) for t in ("D01", "D02", "D03"))

    conclusion = (
        "positive_incremental_gain"
        if critic_inc > 0 and fp["critic"] == 0
        else "no_incremental_gain"
    )

    summary = {
        "total_candidates": len(observations),
        "buggy_candidates": len(buggy),
        "correct_controls": len(controls),
        "basic_caught": basic_caught,
        "property_total_caught": prop_total,
        "property_incremental": prop_inc,
        "critic_total_caught": critic_total,
        "critic_incremental_over_property": critic_inc,
        "total_caught": total_caught,
        "false_positives": fp,
        "reproducibility_rate": repro_rate,
        "suite_case_counts": {
            "basic": total_basic_cases,
            "property": total_prop_cases,
            "critic": total_critic_cases,
        },
        "test_efficiency": {
            "basic": round(basic_caught / max(1, total_basic_cases), 4),
            "property": round(prop_total / max(1, total_prop_cases), 4),
            "critic": round(critic_total / max(1, total_critic_cases), 4),
        },
        "incremental_conclusion": conclusion,
        "elapsed_ms": elapsed_ms,
        "model_tokens": 0,
    }

    # Budget experiment: 6 proposals (basic + property only) vs (5 proposals + 1 critic review slot)
    escaped_without_critic = sum(
        1 for o in buggy if not o["basic_caught"] and not o["property_caught"]
    )
    escaped_with_critic = sum(
        1 for o in buggy if not (o["basic_caught"] or o["property_caught"] or o["critic_caught"])
    )
    budget_comparison = {
        "six_proposals": {
            "total_budget": 6,
            "proposal_slots": 6,
            "critic_slots": 0,
            "bugs_blocked_before_delivery": basic_caught + prop_inc,
            "escaped_subtle_bugs": escaped_without_critic,
            "false_rejects": fp["basic"] + fp["property"],
            "model_tokens": 0,
        },
        "five_plus_one_critic": {
            "total_budget": 6,
            "proposal_slots": 5,
            "critic_slots": 1,
            "bugs_blocked_before_delivery": total_caught,
            "escaped_subtle_bugs": escaped_with_critic,
            "false_rejects": fp["critic"],
            "model_tokens": 0,
        },
    }
    return summary, budget_comparison


def _validate_observations(obs: list[dict], catalog: dict) -> list[dict]:
    if not isinstance(obs, list) or len(obs) != len(catalog["candidates"]):
        raise ValueError("observations must cover every candidate in the frozen EV-11 catalog")
    by_id = {c["id"]: c for c in catalog["candidates"]}
    seen = set()
    cleaned = []
    for row in obs:
        if not isinstance(row, dict):
            raise ValueError("observation row must be an object")
        cid = row.get("id")
        if cid not in by_id or cid in seen:
            raise ValueError(f"unknown or duplicate candidate observation: {cid!r}")
        seen.add(cid)
        meta = by_id[cid]
        for flag in (
            "basic_caught", "basic_reproduced",
            "property_caught", "property_reproduced",
            "critic_caught", "critic_reproduced",
        ):
            if type(row.get(flag)) is not bool:
                raise ValueError(f"observation flag {flag} must be boolean")
        if any(row[s + "_reproduced"] and not row[s + "_caught"] for s in ("basic", "property", "critic")):
            raise ValueError("cannot reproduce a failure that was not observed")
        cleaned.append({
            "id": cid,
            "task": meta["task"],
            "is_buggy": meta["is_buggy"],
            "mechanism": meta["mechanism"],
            "basic_tests_covered": meta["basic_tests_covered"],
            "expected_first_failure_stage": meta["expected_first_failure_stage"],
            "basic_caught": row["basic_caught"],
            "basic_reproduced": row["basic_reproduced"],
            "property_caught": row["property_caught"],
            "property_reproduced": row["property_reproduced"],
            "critic_caught": row["critic_caught"],
            "critic_reproduced": row["critic_reproduced"],
        })
    return cleaned


def run_live_experiment() -> dict:
    """Execute EV-12 across all 18 frozen candidates strictly inside Docker containers."""
    started = monotonic()
    catalog = buggy_set.load_buggy_set()
    suites = build_suites()
    s_sha = suites_sha256(suites)

    runner = DockerRunner()
    probe = runner.doctor()
    if probe.get("status") != "ready":
        return {
            "schema": STUDY_SCHEMA,
            "status": "runner_unavailable",
            "origin": "live_docker",
            "catalog_sha256": catalog["catalog_sha256"],
            "suite_sha256": s_sha,
            "executed": False,
            "host_fallback_executed": False,
            "error": str(probe.get("error", "docker unavailable"))[:200],
            "observations": [],
            "summary": None,
            "budget_comparison": None,
        }

    def interrupted():
        return dict(schema=STUDY_SCHEMA, status="runner_unavailable", origin="live_docker",
                    catalog_sha256=catalog["catalog_sha256"], suite_sha256=s_sha,
                    executed=True, host_fallback_executed=False, error="execution_or_protocol_error",
                    observations=[], summary=None, budget_comparison=None)

    observations = []
    for item in catalog["candidates"]:
        cand = Candidate(id=item["id"], source=item["candidate_source"])
        task = item["task"]
        row = {
            "id": item["id"],
            "task": task,
            "is_buggy": item["is_buggy"],
            "mechanism": item["mechanism"],
            "basic_tests_covered": item["basic_tests_covered"],
            "expected_first_failure_stage": item["expected_first_failure_stage"],
        }
        for sname in ("basic", "property", "critic"):
            cases = suites[task][sname]
            res1 = runner.execute(cand, cases)
            if res1.status != "ok" or not res1.cleanup_verified:
                return interrupted()
            v1 = judge(res1, cases)
            caught = v1.status != "eligible"
            reproduced = False
            if caught:
                # Re-run exact failing case in a fresh container to measure factual reproducibility
                fail_case = next((c for c in cases if c.id == v1.case_id), None)
                if fail_case is None:
                    return interrupted()
                res2 = runner.execute(cand, [fail_case])
                if res2.status != "ok" or not res2.cleanup_verified:
                    return interrupted()
                v2 = judge(res2, [fail_case])
                if v2.status != "eligible" and v2.case_id != fail_case.id:
                    return interrupted()
                reproduced = v2.status == v1.status and v2.case_id == v1.case_id
            row[f"{sname}_caught"] = caught
            row[f"{sname}_reproduced"] = reproduced
        observations.append(row)

    elapsed_ms = round((monotonic() - started) * 1000)
    summary, budget = _compute_summary(observations, suites, elapsed_ms=elapsed_ms)
    return {
        "schema": STUDY_SCHEMA,
        "status": "completed",
        "origin": "live_docker",
        "catalog_sha256": catalog["catalog_sha256"],
        "suite_sha256": s_sha,
        "executed": True,
        "host_fallback_executed": False,
        "observations": observations,
        "summary": summary,
        "budget_comparison": budget,
    }


def build_study_from_observations(obs_bundle: dict) -> dict:
    """Compute a tamper-evident EV-12 study from validated offline observation rows."""
    catalog = buggy_set.load_buggy_set()
    suites = build_suites()
    s_sha = suites_sha256(suites)
    if not isinstance(obs_bundle, dict) or obs_bundle.get("schema") != OBS_SCHEMA:
        raise ValueError("invalid critic observations schema")
    if obs_bundle.get("catalog_sha256") != catalog["catalog_sha256"]:
        raise ValueError("observations catalog_sha256 mismatch")
    if obs_bundle.get("suite_sha256") != s_sha:
        raise ValueError("observations suite_sha256 mismatch")
    cleaned = _validate_observations(obs_bundle.get("observations"), catalog)
    summary, budget = _compute_summary(cleaned, suites, elapsed_ms=0)
    return {
        "schema": STUDY_SCHEMA,
        "status": "completed",
        "origin": str(obs_bundle.get("origin") or "offline_observation"),
        "catalog_sha256": catalog["catalog_sha256"],
        "suite_sha256": s_sha,
        "executed": False,
        "host_fallback_executed": False,
        "observations": cleaned,
        "summary": summary,
        "budget_comparison": budget,
    }


def verify_study(study: dict) -> dict:
    """Recompute summary & budget comparison from raw observations to detect tampering."""
    catalog = buggy_set.load_buggy_set()
    suites = build_suites()
    s_sha = suites_sha256(suites)
    if not isinstance(study, dict) or study.get("schema") != STUDY_SCHEMA:
        raise ValueError("invalid critic study schema")
    if study.get("host_fallback_executed") is not False:
        raise ValueError("study violates host isolation invariant")
    if study.get("catalog_sha256") != catalog["catalog_sha256"] or study.get("suite_sha256") != s_sha:
        raise ValueError("study catalog or suite digest mismatch")
    if (study.get("status") not in ("runner_unavailable", "completed")
            or type(study.get("executed")) is not bool
            or (study["status"] == "completed" and study["executed"] != (study.get("origin") == "live_docker"))):
        raise ValueError("critic status or origin mismatch")
    if study.get("status") == "runner_unavailable":
        if study.get("summary") is not None or study.get("observations"):
            raise ValueError("unavailable study cannot carry summary or observations")
        return study
    cleaned = _validate_observations(study.get("observations"), catalog)
    elapsed_ms = study.get("summary", {}).get("elapsed_ms", 0)
    if type(elapsed_ms) is not int or elapsed_ms < 0:
        raise ValueError("invalid elapsed_ms")
    expected_summary, expected_budget = _compute_summary(cleaned, suites, elapsed_ms=elapsed_ms)
    if digest(cleaned) != digest(study.get("observations")):
        raise ValueError("critic observation metadata mismatch")
    if digest(expected_summary) != digest(study.get("summary")):
        raise ValueError("study summary differs from recomputed observations")
    if digest(expected_budget) != digest(study.get("budget_comparison")):
        raise ValueError("study budget_comparison differs from recomputed observations")
    return study


def render_matrix_csv(study: dict) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([
        "id", "task", "is_buggy", "mechanism", "basic_tests_covered",
        "basic_caught", "basic_reproduced", "property_caught", "property_reproduced",
        "critic_caught", "critic_reproduced",
    ])
    for row in study.get("observations", []):
        writer.writerow([
            row["id"], row["task"], row["is_buggy"], row["mechanism"], row["basic_tests_covered"],
            row["basic_caught"], row["basic_reproduced"], row["property_caught"], row["property_reproduced"],
            row["critic_caught"], row["critic_reproduced"],
        ])
    return buf.getvalue()


def render_study_md(study: dict) -> str:
    lines = [
        "# EvoLab · 属性测试与 Critic 增量检错对照实验（EV-11 / EV-12）",
        "",
        f"- 实验状态：`{study['status']}` · 数据来源：`{study['origin']}` · 宿主机回退：`{study['host_fallback_executed']}`",
        f"- 候选集摘要：`{study['catalog_sha256'][:16]}` · 套件摘要：`{study['suite_sha256'][:16]}`",
    ]
    if study["status"] != "completed":
        lines.extend(["", f"> 隔离环境未就绪：`{study.get('error', 'runner_unavailable')}`，未在宿主机运行候选。"])
        return "\n".join(lines) + "\n"

    s = study["summary"]
    b = study["budget_comparison"]
    concl = (
        "正向增量：Critic 在等量用例预算下额外检出属性测试遗漏的边界缺陷，且误拒为 0。"
        if s["incremental_conclusion"] == "positive_incremental_gain"
        else "负结论：Critic 相对属性测试未带来无误拒的新增检错收益（增量 = 0 或存在误拒），不建议在该场景引入额外 Critic 成本。"
    )
    lines.extend([
        "",
        f"**实验结论：`{s['incremental_conclusion']}`** — {concl}",
        "",
        "## 检错增量、误拒、重现率与效率",
        "",
        "| 检错层 | 用例数 | 检出错误候选 | 相对前层新增 | 正确候选误拒 | 测试有效率 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
        f"| 基础测试 (`basic`) | {s['suite_case_counts']['basic']} | {s['basic_caught']} / {s['buggy_candidates']} | — | {s['false_positives']['basic']} / {s['correct_controls']} | {s['test_efficiency']['basic']:.4f} |",
        f"| 属性测试 (`property`) | {s['suite_case_counts']['property']} | {s['property_total_caught']} / {s['buggy_candidates']} | +{s['property_incremental']} | {s['false_positives']['property']} / {s['correct_controls']} | {s['test_efficiency']['property']:.4f} |",
        f"| Critic 探针 (`critic`) | {s['suite_case_counts']['critic']} | {s['critic_total_caught']} / {s['buggy_candidates']} | +{s['critic_incremental_over_property']} | {s['false_positives']['critic']} / {s['correct_controls']} | {s['test_efficiency']['critic']:.4f} |",
        "",
        f"- 联合总检出：**{s['total_caught']} / {s['buggy_candidates']}** · 失败重现率：**{s['reproducibility_rate']:.1%}** · 耗时：`{s['elapsed_ms']} ms` · 模型 Token：`{s['model_tokens']}`",
        "",
        "## 固定预算情景推算（6 次提案 vs 5 次提案 + 1 次 Critic 复核）",
        "两列都使用相同的冻结候选。未运行两组模型提案，不能据此估算真实预算收益。",
        "",
        "| 方案 | 提案配额 | 复核配额 | 交付前拦截缺陷 | 漏网隐蔽缺陷 | 误拒数 | 模型 Token |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| 6 次提案 (`six_proposals`) | {b['six_proposals']['proposal_slots']} | {b['six_proposals']['critic_slots']} | {b['six_proposals']['bugs_blocked_before_delivery']} | {b['six_proposals']['escaped_subtle_bugs']} | {b['six_proposals']['false_rejects']} | {b['six_proposals']['model_tokens']} |",
        f"| 5+1 复核 (`five_plus_one_critic`) | {b['five_plus_one_critic']['proposal_slots']} | {b['five_plus_one_critic']['critic_slots']} | {b['five_plus_one_critic']['bugs_blocked_before_delivery']} | {b['five_plus_one_critic']['escaped_subtle_bugs']} | {b['five_plus_one_critic']['false_rejects']} | {b['five_plus_one_critic']['model_tokens']} |",
        "",
        "## 逐候选检错明细",
        "",
        "| 候选编号 | 任务 | 错误机制 | 基础覆盖 | Basic | Property | Critic |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ])
    for row in study["observations"]:
        lines.append(
            f"| `{row['id']}` | {row['task']} | `{row['mechanism']}` | {'是' if row['basic_tests_covered'] else '否'} | "
            f"{'检出' if row['basic_caught'] else '通过'} | {'检出' if row['property_caught'] else '通过'} | {'检出' if row['critic_caught'] else '通过'} |"
        )
    return "\n".join(lines) + "\n"


def save_study(study: dict, out_dir: Path) -> Path:
    checked = verify_study(study)
    if out_dir.exists():
        raise ValueError("output directory already exists")
    out_dir.mkdir(parents=True, exist_ok=False)
    write_once(out_dir / "study.json", checked)
    (out_dir / "matrix.csv").write_text(render_matrix_csv(checked), encoding="utf-8", newline="\n")
    (out_dir / "checksum.txt").write_text(digest(checked) + "\n", encoding="ascii", newline="\n")
    (out_dir / "report.md").write_text(render_study_md(checked), encoding="utf-8", newline="\n")
    return out_dir


def replay_study(folder: Path) -> dict:
    s_file = folder / "study.json" if folder.is_dir() else folder
    c_file = s_file.parent / "checksum.txt"
    if not (s_file.is_file() and c_file.is_file()):
        raise ValueError("missing critic study or checksum")
    raw = read_json(s_file)
    if digest(raw) != c_file.read_text(encoding="ascii").strip():
        raise ValueError("critic study checksum mismatch")
    return verify_study(raw)


def configure(commands):
    p = commands.add_parser("critic", help="EV-11 frozen buggy set and EV-12 property vs critic study")
    sub = p.add_subparsers(dest="critic_op", required=True)
    cat = sub.add_parser("catalog", help="export the frozen EV-11 buggy candidate catalog")
    cat.add_argument("--out", type=Path, help="optional JSON output file")

    exp = sub.add_parser("experiment", help="run or replay the EV-12 property vs critic study")
    mode = exp.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="evaluate all 18 candidates inside Docker")
    mode.add_argument("--observations", type=Path, help="evaluate from validated observation JSON")
    mode.add_argument("--replay", type=Path, help="verify and re-render an exported study directory")
    exp.add_argument("--out", type=Path, required=True, help="new output directory")


def execute(args):
    if args.critic_op == "catalog":
        cat = buggy_set.load_buggy_set()
        if args.out is not None:
            if args.out.exists():
                raise ValueError("output path already exists")
            write_once(args.out, cat)
        print(json.dumps(cat["counts"] | {"catalog_sha256": cat["catalog_sha256"]}, ensure_ascii=False, indent=2))
        return 0
    if args.replay is not None:
        study = replay_study(args.replay)
        save_study(study, args.out)
        print(f"{study['status']} | {args.out / 'report.md'}")
        return 0
    if args.observations is not None:
        study = build_study_from_observations(read_json(args.observations))
        save_study(study, args.out)
        print(f"{study['summary']['incremental_conclusion']} | {args.out / 'report.md'}")
        return 0
    study = run_live_experiment()
    save_study(study, args.out)
    print(f"{study['status']} | {args.out / 'report.md'}")
    return 0 if study["status"] == "completed" else 2

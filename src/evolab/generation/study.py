"""Fixed two-family exercise. Keep generated drafts, mutations and controls separate."""
from dataclasses import asdict, dataclass
from time import monotonic

from evolab.contracts import digest
from evolab.evidence import write_once
from evolab.generation import repair, review, workflow
from evolab.generation.acceptance import make_plan
from evolab.generation.proposals import Provider, SYSTEM, read_recording
from evolab.generation.spec import parse_requirement

RANK = "rank_customers"
EVENTS = "collapse_runs"
REQUIREMENTS = {
    RANK: "排除取消订单，按净消费额取前 2 名，同额按客户编号升序。",
    EVENTS: "事件编号相邻去重，非连续重复保留。",
}
RANK_CONTROL = """def rank_customers(orders, customers):
    totals = dict.fromkeys(customers, 0)
    for owner, cents, status in orders:
        if owner in totals and status != 'cancelled':
            totals[owner] += cents
    return sorted(totals, key=lambda owner: (-totals[owner], owner))[:2]
"""
EVENT_CONTROL = """def collapse_runs(events):
    result = []
    for event in events:
        if not result or result[-1] != event:
            result.append(event)
    return result
"""
BLOCKERS = {"model_unavailable", "model_error", "replay_miss", "runner_unavailable", "cleanup_failed"}


@dataclass(frozen=True)
class Job:
    name: str
    task: str
    command: str
    source: str | None = None


JOBS = (
    Job("generate-rank", RANK, "generate"),
    Job("generate-events", EVENTS, "generate"),
    Job("refund", RANK, "repair", RANK_CONTROL.replace("+= cents", "+= abs(cents)")),
    Job("tie", RANK, "repair", RANK_CONTROL.replace("(-totals[owner], owner)", "-totals[owner]")),
    Job("repeat-query", RANK, "repair", RANK_CONTROL.replace("sorted(totals,", "sorted(customers,")),
    Job("global-dedup", EVENTS, "repair", "def collapse_runs(events):\n    return list(dict.fromkeys(events))\n"),
    Job("correct-rank", RANK, "review", RANK_CONTROL),
    Job("correct-events", EVENTS, "review", EVENT_CONTROL),
)


def freeze():
    plans = {}
    for task, text in REQUIREMENTS.items():
        decision = parse_requirement(text)
        if decision.status != "ready" or decision.spec.entry != task:
            raise ValueError("study contract unavailable")
        plans[task] = review.with_probes(make_plan(decision.spec))
    return plans


def manifest(plans, mode, recordings):
    return dict(schema=1, mode=mode, requirements=REQUIREMENTS, jobs=[asdict(j) for j in JOBS],
                repair_limit=repair.LIMIT, system_sha256=digest(SYSTEM), recordings=recordings,
                plans={k: digest(p.model_dump(mode="json")) for k, p in plans.items()})


def _tokens(calls, key):
    if not calls or any(key not in (c["usage"] or {}) for c in calls):
        return None
    return sum(c["usage"][key] for c in calls)


def _row(job, report):
    row = dict(name=job.name, task=job.task, command=job.command)
    if report is None:
        return dict(row, status="not_started", stop="not_started")
    provider = report["provider"]
    attempts = report.get("attempts", [])
    first = attempts[0] if attempts else {}
    failures = first.get("failed_cases", [])
    calls = provider["calls"]
    stop = report.get("stop", report["status"])
    return dict(row, status=report["status"], stop=stop, first=first.get("status", "no_candidate"),
                detected=bool(failures), probe_only=bool(failures) and all(s.startswith("probe-") for s in failures),
                entered_repair=any(c["action"] == "repair" for c in calls),
                repair_rounds=report.get("repair_rounds", 0), elapsed_ms=report["elapsed_ms"],
                requests=provider["requests"], replays=provider["replays"],
                prompt_tokens=_tokens(calls, "prompt_tokens"), completion_tokens=_tokens(calls, "completion_tokens"),
                containers=sum(bool(e["container"]) for e in report.get("executions", [])))


def _score(rows, field="status"):
    return dict(passed=sum(r[field] == "verified" for r in rows), total=len(rows))


def summarize(mode, reports):
    rows = [_row(job, reports.get(job.name)) for job in JOBS]
    started = [r for r in rows if r["status"] != "not_started"]
    scored = [r for r in started if r["stop"] not in BLOCKERS]
    generated = [r for r in scored if r["command"] == "generate"]
    seeded = [r for r in scored if r["command"] == "repair"]
    controls = [r for r in scored if r["command"] == "review"]
    passed = (all(r["status"] == "verified" for r in scored)
              and all(r["detected"] and r["entered_repair"] for r in seeded))
    status = "blocked" if len(scored) != len(JOBS) else "passed" if passed else "failed"
    return dict(status=status, mode=mode, model_version=reports[JOBS[0].name]["provider"]["model_version"],
                first_pass=_score(generated, "first"), final_pass=_score(generated),
                generated_repair=_score([r for r in generated if r["entered_repair"]]),
                seeded_repair=_score([r for r in seeded if r["entered_repair"]]),
                review=dict(detected=sum(r["detected"] for r in seeded), incorrect=len(seeded),
                            incremental=sum(r["probe_only"] for r in seeded), correct=len(controls),
                            false_rejects=sum(r["status"] != "verified" for r in controls)),
                blocked=len(started)-len(scored), not_started=len(rows)-len(started),
                timeouts=sum(r["status"] == "timeout" for r in started),
                requests=sum(r["requests"] for r in started), replays=sum(r["replays"] for r in started),
                containers=sum(r["containers"] for r in started), cases=rows)


def markdown(summary):
    origin = "离线回放，未进行模型推理" if summary["mode"] == "replay" else "本地模型"
    lines = [f"# 生成与修复 · {origin} · {summary['status']}", "",
             "仅覆盖订单排行与相邻去重两个任务族。环境故障、未启动和预置错误均不计入生成得分。", ""]
    for key, title in [("first_pass", "首稿通过"), ("final_pass", "最终通过"),
                       ("generated_repair", "生成后修复"), ("seeded_repair", "预置错误修复")]:
        score = summary[key]
        value = f"{score['passed']} / {score['total']}" if score["total"] else "无可计样本"
        lines.append(f"- {title}　{value}")
    review = summary["review"]
    lines.extend([
        f"- 错误检出 {review['detected']} / {review['incorrect']}，其中仅新增探针检出 {review['incremental']}。",
        f"- 正确对照 {review['correct']}，误拒 {review['false_rejects']}。",
        f"- 请求 {summary['requests']}，回放 {summary['replays']}，候选容器 {summary['containers']}。",
        f"- 环境或来源阻塞 {summary['blocked']}，未启动 {summary['not_started']}，超时 {summary['timeouts']}。", "",
        "| 任务 | 首稿或原稿 | 停止原因 | 修复轮数 | 请求 | 回放 | 输入 / 输出 Token | 毫秒 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for row in summary["cases"]:
        name = row["name"]
        if row["status"] == "not_started":
            lines.append(f"| {name} | 未启动 | — | — | — | — | — | — |")
            continue
        tokens = " / ".join("未采集" if row[k] is None else str(row[k]) for k in ("prompt_tokens", "completion_tokens"))
        lines.append(f"| [{name}]({name}/report.md) | {row['first']} | {row['stop']} | {row['repair_rounds']} "
                     f"| {row['requests']} | {row['replays']} | {tokens} | {row['elapsed_ms']} |")
    return "\n".join(lines) + "\n"


def run(args, plans):
    out = args.out
    recordings = {}
    if args.replay_dir is not None:
        for task in plans:
            recordings[task] = read_recording(args.replay_dir / f"{task}.replay.json", task)
    mode = "replay" if recordings else "local_model"
    out.mkdir(parents=True)
    write_once(out/"manifest.json", manifest(plans, mode, {k: digest(v) for k, v in recordings.items()}))
    reports = {}
    local = Provider(local_model=args.local_model) if not recordings else None
    for job in JOBS:
        started = monotonic()
        provider = None
        if job.command != "review":
            if recordings:
                provider = Provider(recording=recordings[job.task])
            else:
                local = local.fresh_local_session()
                provider = local
        report = workflow.run_plan(plans[job.task], job.command, job.source, provider, out/job.name,
                                   auto_repair=job.command == "generate", started=started)
        reports[job.name] = report
        if report.get("stop", report["status"]) in BLOCKERS:
            break
    summary = summarize(mode, reports)
    write_once(out/"summary.json", summary)
    (out/"summary.md").write_bytes(markdown(summary).encode())
    return summary


def execute(args):
    from evolab.generation.study_evidence import verify, index

    plans = freeze()
    if args.verify is not None:
        if args.out is not None:
            raise ValueError("--verify does not write outputs")
        summary, fingerprint = verify(args.verify, plans, args.expect)
        print(f"evidence verified | result={summary['status']} | {fingerprint}")
        return 0
    if args.expect is not None or args.out is None:
        raise ValueError("supply --out for a new study and use --expect only with --verify")
    summary = run(args, plans)
    write_once(args.out/"index.json", index(args.out))
    _, fingerprint = verify(args.out, plans, None)
    print(f"{summary['status']} | {args.out/'summary.md'} | {fingerprint}")
    return {"passed": 0, "failed": 1, "blocked": 2}[summary["status"]]

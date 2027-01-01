"""EV-16. Local counterfactual scheduling trials with a fixed validator and no deployment path."""
from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import re

from evolab.agent import stopping
from evolab.agent.experience import TASK_FAMILIES
from evolab.contracts import digest
from evolab.evidence import decode_json, read_json, write_once

REGISTRY = {p.id: p for p in stopping.DEFAULT_POLICIES}
TRAIN = ("D01",)
VALIDATE = ("D02", "D03")
FIXED = ("max_5", "max_4", "stale_3")
START = "full"
ARMS = ("initial", "fixed", "feedback", "disconnected")


def _score(routes, policy):
    rows = []
    for route in routes:
        trial = stopping.replay_route(route, REGISTRY[policy])
        rows.append(dict(route=route.route_id, task=route.task, requests=trial.stop_requests,
                         tokens=trial.stop_tokens, reason=trial.stop_reason,
                         stop_best=trial.stop_best, full_best=trial.full_best,
                         missed=not trial.same_best, relative_loss=trial.relative_g_loss,
                         failures=sum(s.outcome not in ("qualified_local", "duplicate")
                                      for s in route.steps[:trial.stop_requests])))
    return dict(policy=policy, routes=rows, regressions=[r["route"] for r in rows if r["missed"]],
                worst_loss=max(r["relative_loss"] for r in rows),
                requests=sum(r["requests"] for r in rows), tokens=sum(r["tokens"] for r in rows))


def _rank(score):
    # Full history is always a candidate. A lost best node outranks any resource saving.
    return len(score["regressions"]), score["worst_loss"], score["requests"], score["tokens"]


def _propose(parent):
    if parent is None:
        return "max_5"
    score = parent["train"]
    if score["regressions"]:
        return "stale_3" if score["policy"] == "max_5" else START
    return {"max_5": "max_4", "max_4": "stale_2", "stale_3": "stale_2"}.get(score["policy"], START)


def _train(arm, train):
    baseline = _score(train, START)
    lineage = []
    for i, fixed_policy in enumerate(FIXED):
        parent = lineage[-1] if arm == "feedback" and lineage else None
        if arm == "initial":
            policy = START
        elif arm == "fixed":
            policy = fixed_policy
        else:
            policy = _propose(parent)
        lineage.append(dict(id=f"{arm}-{i+1}", parent=parent["id"] if parent else "root",
                            reads=[digest(parent["train"])] if parent else [],
                            train=_score(train, policy)))
    best = min([baseline, *(item["train"] for item in lineage)], key=_rank)
    return dict(lineage=lineage, candidate=best["policy"])


def _split(snapshot):
    groups = {task: [] for task in TRAIN + VALIDATE}
    for route in snapshot.started_routes:
        if route.task not in groups or route.total_requests > 6:
            raise ValueError("unexpected development task or request cap")
        groups[route.task].append(route)
    if not all(groups.values()):
        raise ValueError("insufficient development families, expected D01, D02 and D03")
    return groups


def freeze(snapshot_path, seal_sha256=None):
    if seal_sha256 is not None and not re.fullmatch("[0-9a-f]{64}", seal_sha256):
        raise ValueError("expected lowercase SHA-256 commitment")
    snapshot = stopping.load_snapshot(snapshot_path)
    groups = _split(snapshot)
    train = [r for t in TRAIN for r in groups[t]]
    validation = [r for t in VALIDATE for r in groups[t]]
    # Complete every proposal before exposing any validation result.
    arms = {name: _train(name, train) for name in ARMS}
    for arm in arms.values():
        arm["validation"] = _score(validation, arm["candidate"])
    best = min(arms, key=lambda name: _rank(arms[name]["validation"]))
    chosen = arms[best]["candidate"]
    rollback = chosen == START and any(a["validation"]["regressions"] for a in arms.values())
    return dict(schema="evolab-policy-study-v1", scope="offline_prototype", snapshot=snapshot.snapshot_sha256,
                registry=[asdict(p) for p in REGISTRY.values()], train=list(TRAIN), validation=list(VALIDATE),
                families={k: TASK_FAMILIES[k] for k in groups}, trials_per_arm=len(FIXED), request_cap=6,
                validator="retain_all_best_nodes_then_minimize_requests_then_tokens_v1",
                route_counts={t: len(rows) for t, rows in groups.items()},
                not_started=len(snapshot.not_started_slots), arms=arms, selected_arm=best, selected=chosen,
                rollback=rollback, active=START, auto_apply=False, model_requests=0,
                seal_sha256=seal_sha256)


def render(rec):
    lines = ["# EvoLab 受限调度实验", "",
             "只回放历史前缀。D01 用于提案，D02 和 D03 用于选型，公开路线不能充当独立封存任务。",
             "每组按相同顺序读取同一组路线。断开继承后，确定性提案在每轮从起点重新开始。",
             "先保留全部最佳节点，再按请求数和 Token 数选型。所有版本均须人工发布。", "",
             "| 组别 | 三轮提案 | 入围 | 验证请求 | 验证 Token | 丢失最佳路线数 | 最大 G 损失 |",
             "| --- | --- | --- | ---: | ---: | ---: | ---: |"]
    detail = []
    for name, arm in rec["arms"].items():
        path = " → ".join(row["train"]["policy"] for row in arm["lineage"])
        v = arm["validation"]
        lines.append(f"| {name} | {path} | {arm['candidate']} | {v['requests']} | {v['tokens']} | "
                     f"{len(v['regressions'])} | {v['worst_loss']:.2%} |")
        for task in VALIDATE:
            rows = [r for r in v["routes"] if r["task"] == task]
            missed = ", ".join(r["route"] for r in rows if r["missed"]) or "无"
            detail.append(f"- {name} / {task} 的失败步骤共 {sum(r['failures'] for r in rows)} 次，丢失最佳的路线为 {missed}。")
    lines += ["", f"选择 `{rec['selected']}`，验证退化回滚 `{rec['rollback']}`，运行配置保持 `full`。",
              "封存结果单独记录在 confirmation.json。未生成该文件时，独立确认仍待验。",
              "", "## 各题验证结果", "", *detail]
    return "\n".join(lines) + "\n"


def save(folder, rec):
    folder.mkdir(parents=True, exist_ok=False)
    write_once(folder / "study.json", rec)
    (folder / "checksum.txt").write_text(digest(rec) + "\n", encoding="ascii")
    (folder / "report.md").write_text(render(rec), encoding="utf8", newline="\n")


def _verify_plan(folder, snapshot):
    rec = read_json(folder / "study.json")
    if (not isinstance(rec, dict) or digest(rec) != (folder / "checksum.txt").read_text("ascii").strip()
            or digest(rec) != digest(freeze(snapshot, rec.get("seal_sha256")))
            or (folder / "report.md").read_text("utf8") != render(rec)):
        raise ValueError("policy plan, lineage or report mismatch")
    return rec


def _confirmation(rec, raw, snapshot):
    if rec["selected"] == START or sha256(raw).hexdigest() != rec["seal_sha256"]:
        raise ValueError("no validated alternative or sealed input hash mismatch")
    data = decode_json(raw)
    if (not isinstance(data, dict) or set(data) != {"schema", "origin", "task", "runs"}
            or data["schema"] != "evolab-sealed-routes-v1"
            or data["origin"] not in ("synthetic_fixture", "external_trace")):
        raise ValueError("invalid sealed input")
    task = data["task"]
    if not isinstance(task, str) or task not in TASK_FAMILIES or TASK_FAMILIES[task] in rec["families"].values():
        raise ValueError("unknown or overlapping task family")
    sealed = stopping.parse_snapshot(dict(runs=data["runs"]))
    if not sealed.started_routes or sealed.not_started_slots:
        raise ValueError("sealed routes must be nonempty and complete")
    def fingerprint(route):
        return digest([asdict(s) for s in route.steps])
    development = stopping.load_snapshot(snapshot)
    if development.snapshot_sha256 != rec["snapshot"]:
        raise ValueError("development snapshot changed")
    seen = {fingerprint(r) for r in development.started_routes}
    for r in sealed.started_routes:
        key = fingerprint(r)
        if key in seen or r.task != "H01" or r.total_requests > rec["request_cap"]:
            raise ValueError("overlapping, duplicate or invalid sealed route")
        seen.add(key)
    baseline = _score(sealed.started_routes, START)
    trial = _score(sealed.started_routes, rec["selected"])
    rollback = _rank(trial) >= _rank(baseline)
    return dict(plan_sha256=digest(rec), seal_sha256=rec["seal_sha256"], task=task, family=TASK_FAMILIES[task],
                origin=data["origin"], baseline=baseline, trial=trial, rollback=rollback, auto_apply=False,
                active=START, outcome="rollback" if rollback else "manual_review_only", feedback_used=False)


def confirm(folder, snapshot, sealed):
    rec = _verify_plan(folder, snapshot)
    if not rec["seal_sha256"] or rec["selected"] == START:
        raise ValueError("confirmation requires a precommitted input and validated improvement")
    # Exclusive creation consumes the single opening even on a failed read. Never train on this data.
    write_once(folder / "opened.json", dict(plan_sha256=digest(rec)))
    raw = sealed.read_bytes()
    result = _confirmation(rec, raw, snapshot)
    with (folder / "sealed-input.json").open("xb") as stream:
        stream.write(raw)
    write_once(folder / "confirmation.json", result)
    return result


def replay(folder, snapshot):
    rec = _verify_plan(folder, snapshot)
    if any((folder / name).exists() for name in ("opened.json", "sealed-input.json", "confirmation.json")):
        if read_json(folder / "opened.json") != dict(plan_sha256=digest(rec)):
            raise ValueError("changed opening receipt")
        expected = _confirmation(rec, (folder / "sealed-input.json").read_bytes(), snapshot)
        if digest(read_json(folder / "confirmation.json")) != digest(expected):
            raise ValueError("confirmation mismatch")
    return rec


def configure(commands):
    p = commands.add_parser("policy-study", allow_abbrev=False, help="offline scheduling policy experiment")
    p.add_argument("--snapshot", type=Path, required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--confirm", type=Path)
    mode.add_argument("--replay", type=Path)
    p.add_argument("--seal-sha256")
    p.add_argument("--sealed", type=Path)


def execute(args):
    if (args.sealed is not None) != (args.confirm is not None) or (args.seal_sha256 and not args.out):
        raise ValueError("pin --seal-sha256 with --out and supply --sealed only with --confirm")
    if args.out:
        rec = freeze(args.snapshot, args.seal_sha256)
        save(args.out, rec)
    elif args.confirm:
        rec = confirm(args.confirm, args.snapshot, args.sealed)
        print(rec["outcome"])
        return 0
    else:
        rec = replay(args.replay, args.snapshot)
    print(f"offline_prototype | selected={rec['selected']} | rollback={rec['rollback']} | {digest(rec)}")
    return 0

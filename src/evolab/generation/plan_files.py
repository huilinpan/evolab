"""Portable draft files and the explicit confirmation boundary."""
import json
import re

from evolab.contracts import digest
from evolab.evidence import decode_json, write_once
from evolab.generation import function_spec, planning
from evolab.generation.imports import read_file
from evolab.generation.proposals import PLAN_SYSTEM, Planner
from evolab.generation.spec import CollapseSpec, RankingSpec

REJECTED = "confirmation_rejected · 请核对最新草案及公开示例，确认时传入审阅过的完整摘要。"
HEX = re.compile("[0-9a-f]{64}")


def _markdown(data):
    stats = data["planning"]
    lines = [f"# 需求草案 · 第 {data['revision']} 版 · {data['status']}", "",
             f"规划来源 `{stats['origin']}` · 请求 {stats['requests']} 次 · 回放 {stats['replays']} 条",
             "", "## 原需求与补充", ""]
    for part in [data["requirement"], *data["answers"]]:
        # Indented literal text, never treat user-provided Markdown as a link or HTML.
        lines.extend(["    " + json.dumps(part, ensure_ascii=False), ""])
    if data["questions"]:
        prefix = "    " if data["schema_version"] == function_spec.VERSION else "- "
        lines.extend(["## 待处理", "", *[prefix+q for q in data["questions"]], ""])
    if spec := data["spec"]:
        signature = data.get("signature") or f"{spec['entry']}({', '.join(spec['args'])}) -> {spec['result']}"
        lines.extend(["## 请核对函数与约束", "", f"`{signature}`", ""])
        if data["schema_version"] == function_spec.VERSION:
            if data["status"] == "draft":
                lines.append("    仅为草案，尚无可用的独立验收依据。")
            elif spec["reference"]:
                lines.append("    绑定独立判据 " + spec["reference"])
            else:
                lines.append("    仅人工样例，不能作为正式优化基线。")
        else:
            lines.extend("- "+s for s in data["assumptions"])
        lines.extend(["", "## 结构化规格、原文依据和公开示例", ""])
        visible_spec = {key: value for key, value in spec.items() if key != "examples"}
        for section in (visible_spec, data.get("evidence"), data["examples"]):
            if section:
                rendered = json.dumps(section, indent=2, ensure_ascii=False)
                if data["schema_version"] == function_spec.VERSION and len(rendered) > 65536:
                    rendered = json.dumps(section, ensure_ascii=False, separators=(",",":"))
                lines.extend("    "+line for line in rendered.split("\n"))
                lines.append("")
        if data["status"] == "awaiting_confirmation":
            lines.extend(["请逐项核对。确认仅表示认可需求，代码还须独立验证。", ""])
    lines.append(f"本版 SHA-256 `{data['plan_sha256']}`")
    return ("\n".join(lines)+"\n").encode()


def _json(path):
    return decode_json(read_file(path, 1_048_576).encode())


def _check(condition):
    if not condition:
        raise ValueError(REJECTED)


def _read(folder, *, confirm=None, revise=False):
    """Treat the whole directory as untrusted. Never load an indicated provider here."""
    try:
        _check(not (folder/"superseded.json").exists())
        data = _json(folder/"plan.json")
        fingerprint = data.pop("plan_sha256")
        _check(digest(data) == fingerprint and (revise or confirm == fingerprint))
        _check(data["status"] == "awaiting_confirmation" or (revise and data["status"] == "needs_clarification"))
        text, answers, previous = data["requirement"], data["answers"], data["previous_sha256"]
        _check(isinstance(text, str) and isinstance(answers, list) and all(isinstance(x, str) for x in answers))
        _check((not answers and previous is None) or (answers and HEX.fullmatch(previous)))
        if data["schema_version"] == function_spec.VERSION:
            rebuilt = function_spec.draft(function_spec.parse(data["original"]), answers, previous,
                                          origin=data["planning"]["origin"])
            _check(rebuilt["plan_sha256"] == fingerprint and digest(rebuilt["planning"]) == digest(_json(folder/"calls.json")))
            _check(read_file(folder/"plan.md", 2_097_152).encode() == _markdown(rebuilt))
            return rebuilt
        stats, reply = data["planning"], data["proposal"]
        _check(digest(_json(folder/"calls.json")) == digest(stats))
        if stats["origin"] == "rules":
            _check(reply is None and not stats["calls"] and not stats["requests"] and not stats["replays"])
        else:
            call, = stats["calls"]
            _check(reply is not None and call["action"] == "plan" and call["status"] == "proposed")
            _check(call["parent_sha256"] == previous and call["provider"] == stats["origin"]
                   and call["operation"] == "plan" and call["prompt_sha256"] == digest(PLAN_SYSTEM)
                   and call["call_id"] == call["run_id"] + "-1")
            _check(call["request_sha256"] == data["request_sha256"] and call["response_sha256"] == digest(reply))
            if stats["origin"] == "replay":
                _check(stats["requests"] == 0 and stats["replays"] == 1 and HEX.fullmatch(stats["recording_sha256"]))
            else:
                _check(stats["origin"] == "local_model" and stats["requests"] == 1 and not stats["replays"]
                       and HEX.fullmatch(stats["model_version"]))
        decision = planning.interpret(text, answers, reply)
        rebuilt = planning.materialize(text, answers, previous, stats, reply, decision)
        _check(rebuilt["plan_sha256"] == fingerprint)
        _check(read_file(folder/"plan.md", 1_048_576).encode() == _markdown(rebuilt))
        return rebuilt
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError) as exc:
        raise ValueError(REJECTED) from exc


def confirmed(folder, token):
    draft = _read(folder, confirm=token)
    if draft["schema_version"] == function_spec.VERSION:
        spec = function_spec.parse(draft["spec"])
    else:
        model = CollapseSpec if draft["task"] == "collapse_runs" else RankingSpec
        spec = model.model_validate(draft["spec"])
    ref = {key: draft[key] for key in ("schema_version", "plan_sha256", "revision", "previous_sha256",
                                       "request_sha256", "requirement_sha256", "planning")}
    ref.update(task=spec.entry, spec_sha256=digest(spec.model_dump()), examples_sha256=digest(draft["examples"]))
    return spec, ref


def execute(args):
    out = args.out
    if args.verify is not None:
        if (not args.expect or any(x is not None for x in
                (out, args.answer, args.planner_replay, args.planner_local_model))):
            raise ValueError("use plan --verify DIR --expect SHA256 only")
        draft = _read(args.verify, confirm=args.expect)
        print(f"draft verified | {draft['status']} | {draft['plan_sha256']}")
        return 0
    if out is None or args.expect is not None:
        raise ValueError("supply --out for a draft and use --expect only with --verify")
    if out.exists():
        raise ValueError("output directory already exists")
    if (args.revise is None) != (args.answer is None):
        raise ValueError("--revise requires --answer and vice versa")
    planner = None
    if args.planner_replay is not None or args.planner_local_model is not None:
        planner = Planner(replay=args.planner_replay, local_model=args.planner_local_model)
    text, answers, previous = args.requirement, [], None
    original = function_spec.load_spec(args.function_spec) if args.function_spec else None
    origin = "user_spec"
    if text is not None and planner is None:
        original = function_spec.registered(text)
        origin = "rules"
    if args.revise is not None:
        old = _read(args.revise, revise=True)
        if old["schema_version"] == function_spec.VERSION:
            original = function_spec.parse(old["original"])
            origin = old["planning"]["origin"]
        text, answers = old["requirement"], [*old["answers"], args.answer]
        previous = old["plan_sha256"]
    if original:
        if planner:
            raise ValueError("a typed function contract does not use a planner")
        try:
            data = function_spec.draft(original, answers, previous, origin=origin)
        except ValueError as exc:
            raise ValueError("invalid_spec · 请核对待回答的问题与补充条件。") from exc
    else:
        data = planning.create(text, answers=answers, previous=previous, planner=planner)
    out.mkdir(parents=True)
    write_once(out/"plan.json", data, compact=original is not None)
    write_once(out/"calls.json", data["planning"])
    if previous and data["status"] in {"awaiting_confirmation", "needs_clarification"}:
        # Claim the previous head once. A concurrent loser never publishes a reviewable copy.
        write_once(args.revise/"superseded.json", dict(previous=previous, successor=data["plan_sha256"]))
    (out/"plan.md").write_bytes(_markdown(data))
    print(f"{data['status']} | {out/'plan.md'} | {data['plan_sha256']}")
    for question in data["questions"]:
        print(question)
    return 0 if data["status"] == "awaiting_confirmation" else 2

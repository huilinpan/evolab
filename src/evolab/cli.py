"""Local EvoLab commands."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

from evolab import benchmark
from evolab import repository
from evolab.agent import command as search_command
from evolab.agent import calibration, history
from evolab.runner.docker import DockerRunner, Unavailable
from evolab.verification import render, replay, save, verify


def main(argv=None):
    parser = argparse.ArgumentParser(prog="evolab")
    commands = parser.add_subparsers(dest="command", required=True)
    from evolab.generation import pipeline
    pipeline.configure(commands)
    search_command.configure(commands)
    history.configure(commands)
    calibration.configure(commands)
    repository.configure(commands)
    from evolab import affinity
    affinity.configure(commands)
    from evolab import resource_window
    resource_window.configure(commands)
    from evolab.agent import critic_study
    critic_study.configure(commands)
    from evolab.agent import experience
    experience.configure(commands)
    from evolab.agent import multiagent
    multiagent.configure(commands)
    from evolab.agent import policy_study
    policy_study.configure(commands)
    from evolab import ci_gate
    ci_gate.configure(commands)
    bundle = commands.add_parser("bundle", help="export or check a portable offline replay")
    mode = bundle.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path, help="new directory for a local replay")
    mode.add_argument("--verify", type=Path, help="check files and replay sealed records")
    bundle.add_argument("--archive", type=Path, action="append", default=[])
    bundle.add_argument("--include-source", action="store_true", help="include local unredacted evidence")
    web = commands.add_parser("serve", help="local experiment viewer, read-only by default")
    web.add_argument("--archive", type=Path, action="append", default=[], help="read-only SQLite source")
    web.add_argument("--runs-dir", type=Path, default=Path("runs/web"))
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--allow-run", action="store_true", help="enable local offline Docker runs")
    web.add_argument("--patch-review",type=Path,help="explicit local patch review directory")
    web.add_argument("--review-expect",help="retained review index SHA-256")
    commands.add_parser("doctor", help="probe the locked local Linux environment")
    plan = commands.add_parser("plan", help="review or revise a requirement before generating any code")
    inputs = plan.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--requirement", help="Chinese requirement")
    inputs.add_argument("--function-spec", type=Path, help="bounded Python pure function JSON contract")
    inputs.add_argument("--revise", type=Path, help="previous draft to clarify")
    inputs.add_argument("--verify", type=Path, help="rebuild a current draft read-only without model or Docker")
    plan.add_argument("--expect", help="external draft digest required by --verify")
    plan.add_argument("--answer", help="clarification for --revise")
    planners = plan.add_mutually_exclusive_group()
    planners.add_argument("--planner-replay", type=Path, help="one input-bound planning response")
    planners.add_argument("--planner-local-model", type=Path, help="explicit local GGUF planner")
    plan.add_argument("--out", type=Path, help="new directory for a draft or revision")
    for name, help_text in [
        ("generate", "generate or recheck one function using Docker"),
        ("review", "review a function without changing it"),
        ("repair", "try at most two public-feedback repairs"),
    ]:
        command = commands.add_parser(name, help=help_text)
        request = command.add_mutually_exclusive_group(required=True)
        request.add_argument("--requirement", help="Chinese customer ranking or adjacent deduplication")
        request.add_argument("--spec", type=Path, help="contract JSON with optional labelled examples")
        command.add_argument("--suggestions", type=Path, help="typed reference tasks only, JSON list of inputs without answers")
        if name == "generate":
            request.add_argument("--from-plan", type=Path, help="reviewed draft directory")
            command.add_argument("--confirm", help="SHA-256 copied from the reviewed draft")
            request.add_argument("--recheck", type=Path, help="retest an exported solution inside Docker")
            command.add_argument("--auto-repair", action="store_true",
                                 help="review the first draft and try up to two public-feedback repairs")
        else:
            command.add_argument("--source", type=Path, required=True, help="read-only Python input")
        if name != "review":
            provider = command.add_mutually_exclusive_group()
            provider.add_argument("--replay", type=Path, help="local candidate responses in JSON")
            provider.add_argument("--local-model", type=Path, help="explicit GGUF file for llama-cpp-python")
        command.add_argument("--out", type=Path, required=True, help="new output directory")
    study = commands.add_parser("generation-study", help="run or verify the fixed two-family generation study")
    mode = study.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay-dir", type=Path, help="directory containing one replay per task family")
    mode.add_argument("--local-model", type=Path, help="explicit local GGUF model")
    mode.add_argument("--verify", type=Path, help="inspect saved evidence without executing candidates")
    study.add_argument("--expect", help="externally recorded SHA-256 of index.json for --verify")
    study.add_argument("--out", type=Path, help="new study directory")
    diag = commands.add_parser("diagnose", help="factual failure attribution or isolated counterexample replay")
    diag_src = diag.add_mutually_exclusive_group(required=True)
    diag_src.add_argument("--archive", type=Path, help="search.json or search run directory")
    diag_src.add_argument("--snapshot", type=Path, help="gallery HTML or snapshot JSON")
    diag_src.add_argument("--replay-counterexample", type=Path, help="recorded public counterexample JSON")
    diag.add_argument("--source", type=Path, help="candidate Python source for --replay-counterexample")
    diag.add_argument("--out", type=Path, required=True, help="new output directory")

    cmp_cmd = commands.add_parser("compare", help="independent incumbent-vs-challenger paired retest or replay")
    cmp_cmd.add_argument("--task", choices=["D01", "D02", "D03"], help="task for live isolated comparison")
    cmp_cmd.add_argument("--incumbent", type=Path, help="incumbent Python source file")
    cmp_cmd.add_argument("--challenger", type=Path, help="challenger Python source file")
    cmp_cmd.add_argument("--replay", type=Path, help="existing head-to-head archive directory to verify offline")
    cmp_cmd.add_argument("--out", type=Path, required=True, help="new output directory")

    opt_cmd = commands.add_parser("optimize", help="optimize a verified generated function with paired retest")
    opt_cmd.add_argument("--from", dest="gen_dir", type=Path, help="verified generate/repair export directory")
    opt_src = opt_cmd.add_mutually_exclusive_group()
    opt_src.add_argument("--challenger", type=Path, help="challenger Python source file")
    opt_src.add_argument("--replay-candidate", type=Path, help="offline candidate replay JSON")
    opt_src.add_argument("--rule-optimize", action="store_true", help="use deterministic offline rule optimization")
    opt_cmd.add_argument("--replay-archive", type=Path, help="existing optimization archive directory to verify offline")
    opt_cmd.add_argument("--out", type=Path, required=True, help="new output directory")
    env = commands.add_parser("environment", help="read-only host metadata without Docker or model dispatch")
    step = env.add_mutually_exclusive_group()
    step.add_argument("--prepare", choices=["A","B"], help="offline registration draft, no admission")
    step.add_argument("--check-draft", type=Path, help="rebuild draft and compare current configuration")
    step.add_argument("--control-history", type=Path, help="recompute one archived public control batch")
    env.add_argument("--out", type=Path, help="new draft directory")
    env.add_argument("--expect", help="independently retained registration digest")
    env.add_argument("--plan", type=Path)
    env.add_argument("--wheel", type=Path)
    runtime = env.add_mutually_exclusive_group()
    runtime.add_argument("--runtime-template", action="store_true", help="include a blank inventory in --check-draft")
    runtime.add_argument("--runtime-record", type=Path, help="check a supplied inventory offline, never dispatch")
    env.add_argument("--runtime-expect", help="retained digest of the submitted inventory")
    check = commands.add_parser("verify", help="verify the hand-written D01 fixtures")
    check.add_argument("--task", choices=["D01"], required=True)
    check.add_argument("--candidates", choices=["fixtures"], required=True)
    check.add_argument("--offline", required=True, action="store_true")
    report = commands.add_parser("report", help="check evidence and print the recorded report")
    report.add_argument("--run", default="latest")
    bench = commands.add_parser("bench", help="D01 paired development measurements")
    mode = bench.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true", help="run the fixed Docker experiment")
    mode.add_argument("--replay", metavar="ID", help="recompute from recorded measurements")
    bench.add_argument("--runs-dir", type=Path, default=Path("runs/bench"))
    for cmd in [check, report]:
        cmd.add_argument("--runs-dir", type=Path, default=Path("runs"))
    args = parser.parse_args(argv)
    try:
        if args.command == "pipeline":
            return pipeline.execute(args)
        if args.command == "plan":
            from evolab.generation.plan_files import execute
            return execute(args)
        if args.command in ("generate", "review", "repair"):
            from evolab.generation.workflow import execute
            return execute(args)
        if args.command == "generation-study":
            from evolab.generation.study import execute
            return execute(args)
        if args.command == "diagnose":
            from evolab.agent import attribution
            if args.replay_counterexample is not None:
                if args.source is None:
                    raise ValueError("--replay-counterexample requires --source")
                with benchmark.exclusive():
                    res = attribution.export_counterexample_replay(args.replay_counterexample, args.source, args.out)
                print(f"{res['replayed_status']} | {args.out / 'report.md'}")
                if res["resolved"]:
                    return 0
                if res["replayed_status"] in ("runner_unavailable", "cleanup_failed"):
                    return 2
                return 1
            mode = "archive" if args.archive is not None else "snapshot"
            target = args.archive if args.archive is not None else args.snapshot
            res = attribution.export_attribution(target, args.out, mode=mode)
            print(f"failures={res['total_failures']} counterexamples={res['replayable_counterexamples']} | {args.out / 'report.md'}")
            return 0
        if args.command == "compare":
            from evolab.evaluator import head_to_head
            if args.replay is not None:
                if any(v is not None for v in (args.task, args.incumbent, args.challenger)):
                    raise ValueError("--replay cannot be combined with live comparison inputs")
                rec = head_to_head.replay(args.replay)
                head_to_head.save(rec, args.out)
                print(f"{rec['summary']['decision']} | {args.out / 'report.md'}")
                return 0
            if not (args.task and args.incumbent and args.challenger):
                raise ValueError("live compare requires --task, --incumbent and --challenger")
            if not args.incumbent.is_file() or not args.challenger.is_file():
                raise ValueError("missing incumbent or challenger source file")
            with benchmark.exclusive():
                rec = head_to_head.run_comparison(
                    args.task,
                    args.incumbent.read_text(encoding="utf-8"),
                    args.challenger.read_text(encoding="utf-8"),
                    incumbent_id=args.incumbent.stem,
                    challenger_id=args.challenger.stem,
                )
            head_to_head.save(rec, args.out)
            decision = rec["summary"]["decision"]
            print(f"{decision} | {args.out / 'report.md'}")
            if decision in ("challenger_wins", "keep_incumbent"):
                return 0
            if decision == "challenger_rejected":
                return 1
            return 2
        if args.command == "optimize":
            from evolab.generation import optimize
            if args.replay_archive is not None:
                if args.gen_dir or args.challenger or args.replay_candidate or args.rule_optimize:
                    raise ValueError("--replay-archive cannot be combined with live optimization inputs")
                rec, inc_src, chl_src = optimize.replay(args.replay_archive)
                optimize.save(rec, inc_src, chl_src, args.out)
                print(f"{rec['summary']['decision']} | {args.out / 'report.md'}")
                return 0
            if args.gen_dir is None:
                raise ValueError("live optimize requires --from <verified_gen_dir>")
            if args.challenger is not None:
                if not args.challenger.is_file():
                    raise ValueError("missing challenger source file")
                rec, inc_src, chl_src = optimize.run_optimization(
                    args.gen_dir,
                    challenger_source=args.challenger.read_text(encoding="utf-8"),
                    challenger_id=args.challenger.stem,
                )
            elif args.replay_candidate is not None:
                rec, inc_src, chl_src = optimize.run_optimization(
                    args.gen_dir,
                    replay_candidate=args.replay_candidate,
                )
            elif args.rule_optimize:
                rec, inc_src, chl_src = optimize.run_optimization(
                    args.gen_dir,
                    use_rule_optimize=True,
                )
            else:
                raise ValueError("specify one of --challenger, --replay-candidate, or --rule-optimize")
            optimize.save(rec, inc_src, chl_src, args.out)
            decision = rec["summary"]["decision"]
            print(f"{decision} | {args.out / 'report.md'}")
            if decision in ("challenger_wins", "keep_incumbent"):
                return 0
            if decision == "challenger_rejected":
                return 1
            return 2
        if args.command == "affinity":
            return affinity.execute(args)
        if args.command == "resource-window":
            return resource_window.execute(args)
        if args.command == "critic":
            from evolab.agent import critic_study
            return critic_study.execute(args)
        if args.command == "memory-exp":
            from evolab.agent import experience
            return experience.execute(args)
        if args.command == "multiagent":
            from evolab.agent import multiagent
            return multiagent.execute(args)
        if args.command == "policy-study":
            from evolab.agent import policy_study
            return policy_study.execute(args)
        if args.command == "ci-gate":
            from evolab import ci_gate
            return ci_gate.execute(args)
        if args.command == "repo":
            return repository.execute(args)
        if args.command == "environment":
            from evolab.preparation import execute
            return execute(args)
        if args.command == "calibrate":
            return calibration.execute(args)
        if args.command == "bundle":
            from evolab.web.bundle import execute
            return execute(args)
        if args.command == "serve":
            try:
                import uvicorn
                from evolab.web.app import create_app
            except ImportError as exc:
                raise ValueError("install the web extra with pip install -e .[web]") from exc
            if not 1 <= args.port <= 65535:
                raise ValueError("invalid port")
            if (args.patch_review is None)!=(args.review_expect is None):
                raise ValueError("use --patch-review and --review-expect together")
            options = {"patch_review":(args.patch_review,args.review_expect)} if args.patch_review else {}
            app = create_app(args.runs_dir, args.archive, allow_run=args.allow_run, **options)
            uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False, access_log=False)
            return 0
        if args.command == "doctor":
            with benchmark.exclusive():
                result = DockerRunner().doctor()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "ready" else 2
        if args.command == "history":
            try:
                if args.operation == "import":
                    with benchmark.exclusive():
                        return history.execute(args)
                return history.execute(args)
            except (ArithmeticError, AttributeError, KeyError, IndexError, TypeError, SyntaxError) as exc:
                raise ValueError("invalid history evidence") from exc
        if args.command in ("search", "schedule", "resume", "stopping"):
            return search_command.execute(args)
        if args.command == "bench":
            if args.replay is not None:
                batch = benchmark.replay(args.runs_dir, args.replay)
                if batch["protocol"]["version"] == 1:
                    print("旧计时协议仅复算统计，缺少门禁响应及实际批量证据。", file=sys.stderr)
            else:
                with benchmark.exclusive():
                    batch = benchmark.run()
                    folder = benchmark.save(batch, args.runs_dir)
                    batch = benchmark.replay(args.runs_dir, batch["id"])
                    print(folder / "report.md")
            print(benchmark.render(batch), end="")
            return 0 if benchmark.finished(batch) else 2
        if args.command == "report":
            batch = replay(args.runs_dir, args.run)
            if batch["schema"] < 3:
                print("历史版本回放不认证当前固定套件及探针覆盖。", file=sys.stderr)
            print(render(batch), end="")
        else:
            with benchmark.exclusive():
                batch = verify(DockerRunner())
            path = save(batch, args.runs_dir)
            print(f"{batch['status']} | {path / 'report.md'}")
            if batch["status"] == "blocked":
                print(batch["environment"].get("error", "execution unavailable"), file=sys.stderr)
    except (ValueError, OSError, Unavailable, RecursionError, sqlite3.Error) as exc:
        print(f"evolab: {exc}", file=sys.stderr)
        return 2
    return {"passed": 0, "blocked": 2}.get(batch["status"], 1)

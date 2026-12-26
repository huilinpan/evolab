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
    search_command.configure(commands)
    history.configure(commands)
    calibration.configure(commands)
    repository.configure(commands)
    from evolab import affinity
    affinity.configure(commands)
    from evolab import resource_window
    resource_window.configure(commands)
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
    commands.add_parser("doctor", help="probe the locked local Linux environment")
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
        if args.command == "affinity":
            return affinity.execute(args)
        if args.command == "resource-window":
            return resource_window.execute(args)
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
            app = create_app(args.runs_dir, args.archive, allow_run=args.allow_run)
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
        if args.command in ("search", "schedule", "resume"):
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

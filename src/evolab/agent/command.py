"""Local command. Ctrl+C requests cooperative cancellation at a dispatch boundary."""
import json
import signal
import threading
from pathlib import Path
from uuid import uuid4

from evolab import benchmark
from evolab.agent.archive import render, replay, save
from evolab.agent.evaluation import Journal
from evolab.agent.model import RecordedAdapter
from evolab.agent.recovery import resume
from evolab.agent.scheduler import schedule
from evolab.agent.search import STRATEGIES, Budget, run
from evolab.agent import stopping as stopping_replay
from evolab.agent.storage import Recorder, database
from evolab.benchmarks.tasks import TASKS


def configure(commands):
    parser = commands.add_parser("search", help="offline A/B/C search or read-only replay")
    parser.add_argument("--task", choices=tuple(TASKS), help="default D01, inferred on replay")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="default, never calls a provider")
    mode.add_argument("--replay", metavar="ID", help="run id or latest")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--recording", type=Path)
    parser.add_argument("--policy", choices=["legacy", "guided-v1", "guided-v2"], help="offline search policy")
    parser.add_argument("--no-memory", action="store_true", help="omit route history from requests")
    batch = commands.add_parser("schedule", help="offline parallel validation, exclusive timing")
    restart = commands.add_parser("resume", help="continue one verified, offline SQLite run")
    restart.add_argument("--run", required=True)
    restart.add_argument("--db", type=Path, required=True)
    restart.add_argument("--runs-dir", type=Path)
    restart.add_argument("--review", help="acknowledge the specific unconfirmed operation")
    restart.add_argument("--cancel-file", type=Path)
    stop = commands.add_parser("stopping", help="offline early-stopping prefix replay from a gallery snapshot")
    stop.add_argument("--snapshot", type=Path, default=Path("docs/index.html"),
                      help="gallery HTML or snapshot JSON file (read-only)")
    stop.add_argument("--out", type=Path, required=True, help="new output directory for summary.json, routes.csv, report.html")
    batch.add_argument("--tasks", nargs="+", choices=tuple(TASKS), required=True)
    for cmd, default in ((parser, "AB"), (batch, "B")):
        cmd.add_argument("--strategy", choices=STRATEGIES, default=default)
        cmd.add_argument("--runs-dir", type=Path, default=Path("runs/search"))
        cmd.add_argument("--db", type=Path, help="live SQLite journal, default RUNS_DIR/history.sqlite3")
        cmd.add_argument("--cancel-file", type=Path)
        for name in Budget.model_fields:
            cmd.add_argument(f"--max-{name}", type=int, default=getattr(Budget(), name))


def _batch(args, db, budget, check_cancel):
    args.runs_dir.mkdir(parents=True, exist_ok=True)
    path = args.runs_dir / f"schedule-{uuid4().hex}.json"
    trace = []
    with path.open("x", encoding="utf8") as stream:
        audit = dict(tasks=args.tasks, strategy=args.strategy, jobs=trace)
        try:
            records = schedule(db, args.tasks, args.strategy, budget, trace, cancelled=check_cancel)
            audit["runs"] = [r["config"]["id"] for r in records]
        finally:
            json.dump(audit, stream, indent=2)
    for record in records:
        folder = save(record, args.runs_dir)
        print(record["result"]["manifest"]["task"], record["result"]["stop"], folder / "report.md")
    print(path)
    return 0 if all(r["result"]["status"] == "completed" for r in records) else 2


def _restart(args):
    if not args.db.is_file():
        raise ValueError("missing history database")
    cancel = threading.Event()
    previous = signal.signal(signal.SIGINT, lambda *_: cancel.set())
    try:
        with benchmark.exclusive(reclaim=True), database(args.db) as db:
            record = resume(db, args.run, review=args.review,
                            cancelled=lambda: cancel.is_set() or bool(args.cancel_file and args.cancel_file.exists()))
            root = args.runs_dir or args.db.parent
            folder = root / args.run
            if folder.exists():
                if replay(root, args.run) != record or (folder/"report.md").read_text("utf8") != render(record):
                    raise ValueError("archive conflict, use history export to a fresh directory")
            else:
                save(record, root)
    finally:
        signal.signal(signal.SIGINT, previous)
    print(folder / "report.md")
    return 0 if record["result"]["status"] == "completed" else 2


def _stopping(args):
    payload = stopping_replay.export(args.snapshot, args.out)
    ov = payload["overview"]
    print(f"planned={ov['planned_slots']} started={ov['started_routes']} not_started={ov['not_started_slots']} "
          f"requests={ov['total_requests']} tokens={ov['total_tokens']}")
    for p in payload["policies"]:
        loss = "—" if p["max_relative_g_loss"] is None else f"{p['max_relative_g_loss']:.2%}"
        print(f"{p['id']:8s} | requests={p['requests']:3d} | tokens={p['tokens']:6d} | "
              f"same={p['same_best_count']}/{p['started_routes']} | max_g_loss={loss}")
    print(args.out / "report.html")
    return 0


def execute(args):
    if args.command == "stopping":
        return _stopping(args)
    if args.command == "resume":
        try:
            return _restart(args)
        except (ArithmeticError, AttributeError, KeyError, IndexError, TypeError, SyntaxError) as exc:
            raise ValueError("invalid recovery prefix") from exc
    if args.command == "search" and args.replay is not None:
        if args.db:
            raise ValueError("use history --db PATH replay ID for database replay")
        record = replay(args.runs_dir, args.replay)
        if args.policy and record["config"].get("policy","legacy") != args.policy:
            raise ValueError("archive policy mismatch")
        if args.task and record["result"]["manifest"]["task"] != args.task:
            raise ValueError("archive task mismatch")
    else:
        budget = Budget(**{name: getattr(args, "max_" + name) for name in Budget.model_fields})
        batch = args.command == "schedule"
        if batch and (len(args.tasks) < 2 or len(set(args.tasks)) != len(args.tasks)):
            raise ValueError("schedule requires two or three distinct tasks")
        baseline = args.baseline.read_text("utf-8-sig") if not batch and args.baseline else None
        model = None
        if not batch and args.recording:
            raw = json.loads(args.recording.read_text("utf-8-sig"))
            if (not isinstance(raw, dict) or set(raw) != {"model", "responses"}
                    or not isinstance(raw["model"], str) or not isinstance(raw["responses"], dict)):
                raise ValueError("expected a model name and request-indexed responses")
            model = RecordedAdapter(raw["model"], raw["responses"])
        cancelled = threading.Event()

        def check_cancel():
            if args.cancel_file and args.cancel_file.exists():
                cancelled.set()
            return cancelled.is_set()

        previous = signal.signal(signal.SIGINT, lambda *_: cancelled.set())
        try:
            with benchmark.exclusive(), database(args.db or args.runs_dir / "history.sqlite3") as db:
                if batch:
                    return _batch(args, db, budget, check_cancel)
                record = run(task=args.task or "D01", strategy=args.strategy, budget=budget, baseline=baseline,
                             policy=args.policy or "legacy",
                             memory_enabled=not args.no_memory,
                             adapter=model, journal=Journal(cancelled=check_cancel, recorder=Recorder(db)))
                folder = save(record, args.runs_dir)
        finally:
            signal.signal(signal.SIGINT, previous)
        print(folder / "report.md")
    print(render(record), end="")
    return 0 if record["result"]["status"] == "completed" else 2

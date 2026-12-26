"""One fixed offline development pass. Reanalysis never dispatches work."""
import json
from pathlib import Path

from evolab import benchmark
from evolab.agent.archive import replay, save
from evolab.agent.evaluation import Journal
from evolab.agent.search import Budget, run
from evolab.agent.storage import Recorder, artifacts, database, recover
from evolab.benchmarks.tasks import TASKS
from evolab.contracts import Candidate, digest
from evolab.evidence import read_json, write_once
from evolab.evaluator.paired import PROTOCOL
from evolab.verification import RUN_ID

DEVELOPMENT = ("D01", "D02", "D03")
ORDER = "ABC"


def configure(commands):
    p = commands.add_parser("calibrate", help="offline D01-D03 controls and usage, or verify one pass")
    modes = p.add_mutually_exclusive_group(required=True)
    modes.add_argument("--offline", action="store_true", help="run built-in simulations in Docker")
    modes.add_argument("--review", type=Path, help="recompute from one saved calibration directory")
    p.add_argument("--out", type=Path, help="new directory, required with --offline")
    seals = p.add_mutually_exclusive_group()
    seals.add_argument("--seal-development", type=Path, help="save recomputed development choices once")
    seals.add_argument("--check-development", type=Path, help="compare development choices with saved evidence")


def design():
    return dict(schema=1, tasks=list(DEVELOPMENT), strategy=ORDER, limits=Budget().model_dump(),
                protocol=PROTOCOL, unit="simulated_utf8_bytes", formal=False, paid=False)


def collect(root):
    with benchmark.exclusive():
        root.mkdir(parents=True, exist_ok=False)
        (root/"design.json").write_text(json.dumps(design(), indent=2), encoding="utf8")
        with database(root/"history.sqlite3") as db:
            for task in DEVELOPMENT:
                record = run(task=task, strategy=ORDER, journal=Journal(recorder=Recorder(db)))
                save(record, root)
                stop = record["result"]["stop"]
                # Noise invalidates this task's comparisons. Never retry the task.
                if stop not in ("completed", "noise_stop"):
                    break


def records(root):
    if digest(read_json(root/"design.json")) != digest(design()):
        raise ValueError("unexpected calibration protocol")
    return checked_development(root, "handwritten_simulation", lambda task: f"{task.lower()}-script-v1")


def checked_development(root, origin, model_for):
    """Check both copies and the full stop prefix for a fixed D01-D03 pass."""
    with database(root/"history.sqlite3", readonly=True) as db:
        keys = [row[0] for row in db.execute("SELECT run_id FROM runs ORDER BY rowid")]
        if not 0 < len(keys) <= len(DEVELOPMENT):
            raise ValueError("unexpected calibration size")
        if set(keys) != {p.name for p in root.iterdir() if RUN_ID.fullmatch(p.name)}:
            raise ValueError("calibration folder mismatch")
        result = []
        for task, key in zip(DEVELOPMENT, keys):
            record = recover(db, key)
            config = record["config"]
            if (config.get("task", "D01") != task or config["strategy"] != ORDER
                    or config["limits"] != Budget().model_dump() or config.get("memory") is not True
                    or config["baseline"] != TASKS[task].baseline
                    or config["origin"] != origin
                    or config["model"] != model_for(task)):
                raise ValueError("unexpected calibration configuration")
            if replay(root, key) != record:
                raise ValueError("calibration archive differs from database")
            for name, text in artifacts(record):
                if (root/key/name).read_text("utf8") != text:
                    raise ValueError("inconsistent calibration attachment")
            result.append(record)
            if record["result"]["stop"] not in ("completed", "noise_stop"):
                break
        else:
            if len(result) != len(DEVELOPMENT):
                raise ValueError("missing calibration task")
        if len(result) != len(keys):
            raise ValueError("extra runs after calibration stopped")
        return result


def describe(record):
    result = record["result"]
    control = result.get("control", {})
    stats = control.get("summary", {}).get("calibration", {})
    groups = {}
    for load, group in stats.get("loads", {}).items():
        spread = group["iqr"] / group["median"]
        low, high = PROTOCOL["noise_range"]
        groups[load] = dict(pairs=len(group["ratios"]), median=group["median"], relative_iqr=spread,
                            stable=low <= group["median"] <= high and spread <= PROTOCOL["max_relative_iqr"])
    routes = []
    for route in result["runs"]:
        used = route["used"]
        requests = [dict(turn=s["turn"], outcome=s["outcome"], node=s.get("node"),
                         reserved=s["reserved"], elapsed_ns=s["ended_ns"]-s["started_ns"])
                    for s in route["steps"]]
        routes.append(dict(strategy=route["strategy"], selected=route["selected"], stop=route["stop"],
                           decision=route["decision"], elapsed_ns=route["elapsed_ns"], used=used,
                           held=used["tokens"]-used["input_tokens"]-used["output_tokens"], steps=requests))
    return dict(id=record["config"]["id"], task=result["manifest"]["task"], stop=result["stop"],
                setup_ns=result["setup_ns"], elapsed_ns=result["elapsed_ns"], measured_ns=result["measured_ns"],
                control_samples=control.get("prefixes", []), controls=groups, routes=routes,
                missing_strategies=list(ORDER[len(routes):]))


def summarize(batch):
    tasks = [describe(record) for record in batch]
    routes = [r for t in tasks for r in t["routes"]]
    used = {k: sum(r["used"][k] for r in routes)
            for k in ("requests", "proposals", "input_tokens", "output_tokens", "tokens")}
    return dict(design=design(), tasks=tasks, missing_tasks=list(DEVELOPMENT[len(tasks):]),
                planned_routes=len(DEVELOPMENT)*len(ORDER), started_routes=len(routes),
                conclusive_routes=sum(r["decision"] != "inconclusive" for r in routes),
                stable_controls=sum(bool(t["controls"]) and all(g["stable"] for g in t["controls"].values())
                                    for t in tasks),
                used=used, held=sum(r["held"] for r in routes),
                elapsed_ns=sum(t["elapsed_ns"] for t in tasks), provider_usage=None, estimated_bill=None)


def development_seal(batch, summary):
    """Project a verified development archive only, with a row for every planned route."""
    slots = []
    for i, task in enumerate(DEVELOPMENT):
        record = batch[i] if i < len(batch) else None
        result = record["result"] if record else None
        runs = result["runs"] if result else []
        if [r["strategy"] for r in runs] != list(ORDER[:len(runs)]):
            raise ValueError("unexpected route order")
        for j, strategy in enumerate(ORDER):
            route = runs[j] if j < len(runs) else None
            selected = route["selected"] if route else None
            source_hash = None
            if selected is not None:
                node, = (n for n in route["nodes"] if n["id"] == selected)
                source_hash = Candidate(id=selected, source=node["source"]).sha256
                if source_hash != node["sha256"]:
                    raise ValueError("selected source mismatch")
            slots.append(dict(task=task, strategy=strategy,
                              run_id=record["config"]["id"] if record else None,
                              decision=route["decision"] if route else "not_started",
                              selected=selected, source_sha256=source_hash,
                              stop=route["stop"] if route else result["stop"] if result else "prior_task_stopped",
                              simulated_usage=route["used"] if route else None))
    return dict(schema="development-seal-v1", formal=False, paid=False, confirmation_enabled=False,
                summary_sha256=digest(summary), archives=[digest(r) for r in batch], slots=slots)


def execute(args):
    if args.offline != (args.out is not None):
        raise ValueError("use --offline --out NEW_DIR or --review DIR")
    seal_file = args.seal_development or args.check_development
    if seal_file and (args.offline or seal_file.resolve().is_relative_to(args.review.resolve())):
        raise ValueError("development seal requires review and a path outside the archive")
    root = args.out if args.offline else args.review
    if args.offline:
        collect(root)
    try:
        batch = records(root)
        summary = summarize(batch)
    except (ArithmeticError, AttributeError, KeyError, IndexError, TypeError, SyntaxError) as exc:
        raise ValueError("invalid calibration evidence") from exc
    body = json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False)
    if args.offline:
        (root/"calibration.json").write_text(body+"\n", encoding="utf8", newline="\n")
    elif digest(read_json(root/"calibration.json")) != digest(summary):
        raise ValueError("calibration summary differs from evidence")
    if seal_file:
        seal = development_seal(batch, summary)
        if args.seal_development:
            write_once(seal_file, seal)
        elif digest(read_json(seal_file)) != digest(seal):
            raise ValueError("development seal differs from reconstructed choices")
        body = json.dumps(dict(seal_sha256=digest(seal), formal=False, slots=len(seal["slots"])))
    print(body)
    return 0 if all(t["stop"] == "completed" for t in summary["tasks"]) else 2

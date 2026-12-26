"""Print a reproducible draft, never enqueue runs. Run with PYTHONPATH=src."""
import argparse
import ast
from decimal import Decimal, localcontext
import hashlib
from itertools import permutations
import json
import re
from pathlib import Path
import subprocess

from evolab.agent.model import OUTPUT_LIMIT
from evolab.agent.search import Budget
from evolab.evidence import read_json
from evolab.evaluator.paired import PROTOCOL
from evolab.runner.docker import IMAGE, OPTIONS, WALL_SECONDS

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def ceiling(draft, input_rate, output_rate, currency):
    """Scenario only. A rate is a fixed number of currency units per million tokens."""
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("use a three-letter uppercase currency code")
    for rate in (input_rate, output_rate):
        if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", rate):
            raise ValueError("rates must be nonnegative decimal strings (up to 12 places)")
    with localcontext() as ctx:
        ctx.prec = 50
        prices = Decimal(input_rate), Decimal(output_rate)
        groups = {}
        total = Decimal(0)
        for key, strategy in draft["strategies"].items():
            slots = sum(row["strategy"] == key for row in draft["schedule"])
            cap = strategy["limits"]
            tokens = cap["tokens"]
            max_output = min(tokens, cap["requests"] * draft["max_output_tokens"])
            # Input and output share the same cap. Do not charge the cap twice.
            outputs = max_output if prices[1] > prices[0] else 0
            bound = ((tokens-outputs)*prices[0] + outputs*prices[1]) * slots / 1_000_000
            groups[key] = dict(slots=slots, max_output_per_slot=max_output, ceiling=format(bound, "f"))
            total += bound
    return dict(currency=currency, input_per_million=input_rate, output_per_million=output_rate,
                scope="hypothetical_search_tokens_only", by_strategy=groups, ceiling=format(total, "f"))


def plan():
    tasks = json.loads((HERE/"tasks.json").read_text("utf8"))
    rules = json.loads((HERE/"constraints.json").read_bytes())
    raw = (HERE/"baselines.py").read_text("utf8")
    sources = {fn.name: ast.get_source_segment(raw, fn)+"\n" for fn in ast.parse(raw).body
               if isinstance(fn, ast.FunctionDef)}
    if ([t["id"] for t in tasks] != [f"T{i:02}" for i in range(1,7)]
            or set(sources) != {t["entry"] for t in tasks}
            or set(rules["arguments"]) != {t["id"] for t in tasks}):
        raise ValueError("draft contracts and sources disagree")
    for t in tasks:
        t["source"] = sources[t["entry"]]
        t["source_sha256"] = sha(t["source"].encode())
        names = [a.arg for a in ast.parse(t["source"]).body[0].args.args]
        arguments = rules["arguments"][t["id"]]
        if set(names) != set(arguments) or len(names) != 2:
            raise ValueError("public argument definitions differ from baseline")
        if t["version"] != rules["version"]:
            raise ValueError("public constraints version mismatch")
        t["constraints"] = dict(common=rules["common"], argument_order=names, arguments=arguments)
        t["contract_sha256"] = sha(json.dumps(t, sort_keys=True, ensure_ascii=False).encode())
    caps = Budget().model_dump()
    strategies = {
        "A": dict(limits=dict(caps, requests=1, proposals=1), parent="baseline", prompt="linear"),
        "B": dict(limits=caps, parent="latest", prompt="linear"),
        "C": dict(limits=caps, parent="bounded_pool", prompt="branch", proposals_per_round=2),
    }
    # Within each task each strategy occupies each position once.
    # Within a repetition all six strategy orders appear exactly once.
    orders = list(permutations("ABC"))
    schedule = []
    for repeat in range(3):
        for t, order in zip(tasks, orders, strict=True):
            for s in order[repeat:]+order[:repeat]:
                schedule.append(dict(sequence=len(schedule)+1, task=t["id"], strategy=s,
                                     repeat=repeat+1, status="not_started", result=None))
    upper = {k: sum(strategies[row["strategy"]]["limits"][k] for row in schedule) for k in caps}
    tracked = [ROOT/n for n in ("pyproject.toml","requirements.lock","requirements-web.lock")]
    tracked += [p for p in (ROOT/"src/evolab").rglob("*") if p.is_file()
                and p.suffix in (".py",".json",".txt",".html",".js",".css")]
    tracked += [HERE/n for n in ("tasks.json","constraints.json","baselines.py","plan.py","README.md")]
    files = {p.relative_to(ROOT).as_posix(): sha(p.read_bytes()) for p in sorted(tracked)}
    def git(*args):
        return subprocess.check_output(["git",*args],cwd=ROOT).decode().strip()
    return dict(schema="e20-draft-v1", frozen=False, execution_enabled=False,
                scenario=None, estimated_bill=None, paid_enabled=False,
                model=None, sampling=None, prices=None, total_spend_limit=None,
                code=dict(head=git("rev-parse","HEAD"), dirty=bool(git("status","--porcelain")),
                          files=files, snapshot_sha256=sha(json.dumps(files,sort_keys=True).encode())),
                environment=dict(image=IMAGE, options=OPTIONS, batch_seconds=WALL_SECONDS),
                tasks=tasks, strategies=strategies, primary_comparison=["B","C"],
                memory="run_only", max_output_tokens=OUTPUT_LIMIT,
                template_draft="{task_id_lower}-{prompt}-v1", prompt_versions_frozen=False,
                stop="first_limit_or_controller_stop", measurement_draft=PROTOCOL,
                confirmation="sealed_all_searches_first_no_fallback", confirmation_started=False,
                planned=len(schedule), started=0, completed=0, upper=upper, schedule=schedule)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Print a draft and optional hypothetical search budget.")
    parser.add_argument("--input-per-million")
    parser.add_argument("--output-per-million")
    parser.add_argument("--currency")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true", help="Inspect reviewed public material offline")
    mode.add_argument("--calibrate-public", type=Path, help="Run six public baseline controls in a new directory")
    mode.add_argument("--review-public", type=Path, help="Recompute saved public controls without Docker")
    parser.add_argument("--quote", type=Path, help="Optional draft tariff JSON for offline checks")
    parser.add_argument("--scope", type=Path, help="Optional draft spending scope JSON for offline checks")
    args = parser.parse_args()
    rates = args.input_per_million, args.output_per_million, args.currency
    if (args.quote or args.scope) and not (args.preflight and args.quote and args.scope):
        parser.error("supply both --quote and --scope with --preflight")
    if (args.preflight or args.calibrate_public or args.review_public) and any(r is not None for r in rates):
        parser.error("hypothetical rates must be requested separately")
    from evolab.runner.docker import Unavailable
    try:
        draft = plan()
        if args.calibrate_public or args.review_public:
            from evolab.benchmarks import controls
            action = controls.collect if args.calibrate_public else controls.review
            report = action(args.calibrate_public or args.review_public, draft)
            print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
            raise SystemExit(0 if report["status"] == "stable" else 2)
        if args.preflight:
            from evolab.agent.preflight import preflight
            quote = read_json(args.quote) if args.quote else None
            scope = read_json(args.scope) if args.scope else None
            if args.quote and (type(quote) is not dict or type(scope) is not dict):
                raise ValueError("expected two JSON objects")
            draft = preflight(draft, ceiling, quote, scope)
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RecursionError, SyntaxError,
            ArithmeticError, Unavailable) as exc:
        parser.error(f"invalid draft or evidence ({type(exc).__name__})")
    if any(r is not None for r in rates):
        if None in rates:
            parser.error("supply both rates and currency together")
        try:
            draft["scenario"] = ceiling(draft, *rates)
        except ValueError as exc:
            parser.error(str(exc))
    print(json.dumps(draft, ensure_ascii=False, indent=2, allow_nan=False))

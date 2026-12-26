"""One offline pass over reviewed public loads. Same source on both sides, no proposals."""
from statistics import median
from uuid import uuid4

from evolab import benchmark
from evolab.agent.preflight import preflight
from evolab.benchmarks.public import prepare
from evolab.contracts import Candidate, ExecutionResult, digest
from evolab.evaluator.paired import PROTOCOL, repeats
from evolab.evaluator.timing import check_trial, claim
from evolab.evidence import read_json, write_once
from evolab.runner.docker import DockerRunner, validate_probe


def design(plan):
    preview = preflight(plan, None)
    return dict(schema="public-controls-v1", formal=False, plan_sha256=preview["plan_sha256"],
                scoring=preview["scoring"], tasks=[{k:v for k,v in item.items() if k != "prompts"}
                                                   for item in preview["tasks"]])


def _gate(raw, cases, seen):
    result = ExecutionResult.from_archive(raw)
    if result.container:
        claim(seen, result.container)
    return benchmark._gate_status(result, cases)


def _collect(runner, suite, batch_id):
    task = suite.spec.id
    row = dict(batch=batch_id, task=task, gates={}, attempts=[])
    for name in ("baseline", "identical"):
        result = runner.execute(Candidate(id=name, source=suite.baseline), suite.cases)
        row["gates"][name] = result.model_dump()
        if benchmark._gate_status(result, suite.cases) != "eligible":
            return row
    entry = dict(name="identical", attempts=row["attempts"])
    benchmark._measure(entry, suite.groups, {}, baseline=suite.baseline,
                       candidate=suite.baseline, task=task)
    for i, attempt in enumerate(row["attempts"]):
        attempt["binding"] = digest([batch_id, task, row["gates"], i, attempt])
    return row


def _inspect(row, suite, batch_id, seen):
    task = suite.spec.id
    if (set(row) != {"task", "batch", "gates", "attempts"} or row["task"] != task
            or row["batch"] != batch_id or type(row["attempts"]) is not list):
        raise ValueError("invalid control identity")
    gates = {}
    for name in ("baseline", "identical"):
        gates[name] = _gate(row["gates"][name], suite.cases, seen)
        if gates[name] != "eligible":
            break
    if set(gates) != set(row["gates"]):
        raise ValueError("unexpected gates")
    item = dict(task=task, gates=gates, evidence_sha256=digest(row), groups=[], measured_ns=0)
    if any(v != "eligible" for v in gates.values()):
        if row["attempts"]:
            raise ValueError("timing after gate failure")
        return dict(item, state="gate_failed")
    pilots = {}
    for i, attempt in enumerate(row["attempts"]):
        body = {k:v for k,v in attempt.items() if k != "binding"}
        if attempt["binding"] != digest([batch_id, task, row["gates"], i, body]):
            raise ValueError("control attempt mismatch")
        item["measured_ns"] += check_trial("identical", attempt, pilots, seen)
    summary = benchmark.analyze(dict(name="identical", gate="eligible", attempts=row["attempts"]),
                                pilots, candidate=suite.baseline, baseline=suite.baseline)
    if "calibration" not in summary:
        return dict(item, state="control_failed", reason=summary["reason"])
    low, high = PROTOCOL["noise_range"]
    samples = row["attempts"][-1]["raw"]["calibration"]
    for slot, name in suite.profile_names.items():
        stats = summary["calibration"]["loads"][slot]
        spread = stats["iqr"]/stats["median"]
        times = [r[k] for r in samples if r["load"] == slot for k in ("base_ns", "test_ns")]
        item["groups"].append(dict(slot=slot, name=name, pilot_ns=pilots[slot],
            repeats=repeats(pilots[slot]), pairs=len(stats["ratios"]), median_ratio=stats["median"],
            relative_iqr=spread, median_rpc_ns=median(times), max_rpc_ns=max(times),
            stable=low <= stats["median"] <= high and spread <= PROTOCOL["max_relative_iqr"]))
    stable = summary["decision"] == "keep_baseline"
    if stable != all(g["stable"] for g in item["groups"]):
        raise ValueError("control decision mismatch")
    return dict(item, state="stable" if stable else "noise_stop")


def _pass(root, plan, runner):
    spec = design(plan)
    live = runner is not None
    if live:
        root.mkdir(parents=True, exist_ok=False)
        header = dict(id=uuid4().hex, design=spec, environment=runner.doctor())
        write_once(root/"design.json", header)
    else:
        header = read_json(root/"design.json")
    if (set(header) != {"id", "design", "environment"} or digest(header["design"]) != digest(spec)
            or not isinstance(header["id"], str) or len(header["id"]) != 32):
        raise ValueError("control design mismatch")
    env = header["environment"]
    validate_probe(env)
    seen = set()
    if env.get("probe_container"):
        claim(seen, env["probe_container"])
    batch_id = digest(header)
    rows = []
    reason = "runner_unavailable"
    if env["status"] == "ready":
        for definition in plan["tasks"]:
            suite = prepare(definition)
            file = root/(suite.spec.id+".json")
            if live:
                raw = _collect(runner, suite, batch_id)
                write_once(file, raw)
            else:
                raw = read_json(file)
            row = _inspect(raw, suite, batch_id, seen)
            rows.append(row)
            reason = row["state"]
            if reason not in ("stable", "noise_stop"):
                break
    missing = [dict(task=t["id"], reason=reason) for t in plan["tasks"][len(rows):]]
    stable = sum(r["state"] == "stable" for r in rows)
    summary = dict(batch=batch_id, formal=False, planned=6, stable=stable, tasks=rows, missing=missing,
                   status="stable" if stable == 6 else "blocked")
    if live:
        write_once(root/"summary.json", summary)
    else:
        files = {"design.json", "summary.json"} | {r["task"]+".json" for r in rows}
        if ({p.name for p in root.iterdir()} != files
                or digest(read_json(root/"summary.json")) != digest(summary)):
            raise ValueError("public control summary or files disagree")
    return summary


def collect(root, plan):
    with benchmark.exclusive():
        return _pass(root, plan, DockerRunner())


def review(root, plan):
    return _pass(root, plan, None)

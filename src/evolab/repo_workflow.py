"""Shared, local-only repository controller and deterministic offline review."""
from datetime import date
from hashlib import sha256
import json
from pathlib import Path

from evolab import benchmark, preparation, repo_adapters as adapters, repo_execution as execution
from evolab import repo_isolation as iso, repo_optimization as opt, repo_validation as rv, repository
from evolab.contracts import digest
from evolab.evidence import write_once
from evolab.runner import docker, supervisor


def configure(actions):
    for name, description in (("propose", "export a pinned local diff without execution"),
                              ("optimize", "validate a pinned project in local Docker, never write back"),
                              ("review", "recompute the complete repository run without Docker")):
        cmd = actions.add_parser(name, allow_abbrev=False, help=description)
        cmd.add_argument("snapshot", type=Path, help="orders directory or pinned roman-5.1.tar.gz")
        cmd.add_argument("--project", choices=tuple(adapters.ADAPTERS), required=True)
        cmd.add_argument("--workload", choices=("render_report", "encode_then_parse"))
        cmd.add_argument("--wheel", type=Path, required=True)
        if name == "review":
            cmd.add_argument("--run", type=Path, required=True)
            cmd.add_argument("--expect", required=True, help="independently retained result digest")
        else:
            cmd.add_argument("--out", type=Path, required=True)
            cmd.add_argument("--candidate", type=Path, help="one manual replacement function")
            cmd.add_argument("--reason", help="rationale required for a manual proposal")
            if name == "optimize":
                cmd.add_argument("--plan-expect", help="optionally pin a prior proposal")


def wire(project, index):
    job = project.packet(index)
    raw = json.dumps(job, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > docker.PROTOCOL_BYTES:
        raise ValueError("repository request too large")
    return raw


def prepare(args, manual, day):
    if manual is not None:
        manual.validate()
    project = adapters.ADAPTERS[args.project](args.snapshot, manual, day)
    p = project.proposal
    p.validate()
    entry = project.projects["baseline"]["workload"]
    if args.workload is not None and args.workload != entry[1]:
        raise ValueError("wrong workload for project")
    exports = dict(project.exports, **{"replacement.txt": p.replacement})
    plan = dict(schema="repository-workflow-v1", project=args.project, contract=project.metadata,
                change_date=day, origin=p.origin, reason=p.reason, entry=entry, timer=project.timer,
                dependencies="Python 3.12 stdlib", test_action="unittest.loadTestsFromName",
                modules={k: digest(v) for k, v in project.projects.items()},
                exports={k: sha256(v).hexdigest() for k, v in exports.items()},
                contract_sha256=digest(project.contract), package=preparation.package(args.wheel),
                steps=[dict(side=s, action=a, stdin_sha256=sha256(wire(project, i)).hexdigest())
                       for i, (s, a) in enumerate(rv.PHASES)],
                input_sha256=digest(project.inputs), expected_sha256=digest(project.expected),
                loads=list(opt.LOADS), protocol=opt.PROTOCOL, image=docker.IMAGE,
                gate_worker_sha256=sha256(supervisor.WORKER.encode()).hexdigest(),
                timer_sha256=sha256(opt.TIMER.read_text("utf8").encode()).hexdigest(),
                gate_options=supervisor.OPTIONS, timer_options=docker.OPTIONS,
                retries=0, auto_apply=False, clock="controller_roundtrip_ns")
    return project, plan, exports


def inspect_tests(value, project, step):
    meta = project.metadata
    ids = meta["test_ids"]
    expected = dict(module=project.projects["baseline"]["tests"][0], tests=len(ids),
                    passed=True, succeeded=ids)
    observed = value[0] if type(value) is list and len(value) == 1 and type(value[0]) is dict else {}
    succeeded = observed.get("succeeded")
    if type(succeeded) is not list:
        succeeded = []
    count = observed.get("tests")
    step.update(tests_run=count if type(count) is int and count >= 0 else None,
                missing_success=[k for k in ids if k not in succeeded])
    if digest(value) != digest([expected]):
        return "tests_failed"


def check(project, step, reply, prior):
    if type(reply) is not dict or set(reply) != {"status", "value"} or reply["status"] != "ok":
        return "worker_error"
    action, value = step["action"], reply["value"]
    meta = project.metadata
    if action == "tests":
        return inspect_tests(value, project, step)
    if action == "contract":
        issue = project.check_contract(value, prior.get("baseline"))
        if issue:
            step["location"] = issue
            return "oracle_mismatch" if not issue.startswith("boundary") else "edge_behavior_changed"
        prior[step["side"]] = value
        return None
    output = value
    if action == "profile":
        if type(value) is not dict or set(value) != {"rows", "output"}:
            return "invalid_profile"
        output = value["output"]
    if digest(output) != digest(project.expected["report"]):
        return "workload_mismatch"
    if action == "profile":
        try:
            rows = rv.rank_profile(meta, value["rows"])
        except ValueError:
            return "invalid_profile"
        step["ranking"] = rows
        if not rows or not rows[0]["cumulative_ns"]:
            return "no_matching_hotspot"
        if any(r["calls"] != meta["profile_calls"] or not r["own_ns"] for r in rows):
            return "invalid_profile"
        if rows[0]["target"] != meta["target"] or (len(rows) > 1 and
                rows[0]["cumulative_ns"] == rows[1]["cumulative_ns"]):
            return "no_matching_hotspot"
    return None


def capture(folder, name, live, produce):
    if live:
        write_once(folder / name, produce())
    return execution._read(folder, name)


def doctor():
    try:
        return dict(status="ready", probe=supervisor.ready())
    except (docker.Unavailable, OSError, ValueError) as exc:
        return dict(status="runner_unavailable", failure=type(exc).__name__)


def assess(folder, project, plan, live, *, expected_evidence=None):
    """Emit or replay a single prefix. A terminal step always ends dispatch."""
    anchor = digest(plan)
    records = {}

    def record(name, produce):
        value = capture(folder, name, live, produce)
        records[name] = digest(value)
        return value

    env = record("environment.json", doctor)
    steps, phases, counts, seen, prior = [], {}, {}, set(), {}
    result = dict(schema="repository-result-v1", scope="local_observation", plan_sha256=anchor,
                  origin=plan["origin"], project=plan["project"], steps=steps, phases=phases,
                  repeats=counts, evidence=records, adopted=False, cleanup_verified=None)

    def finish(status, reason):
        rollback = opt._rollback(project.metadata, project.projects)
        return dict(result, status=status, reason=reason, rollback=rollback)

    if env["status"] == "runner_unavailable" and set(env) == {"status", "failure"}:
        return finish("inconclusive", "runner_unavailable")
    if env["status"] != "ready" or set(env) != {"status", "probe"}:
        raise ValueError("invalid runner receipt")
    probe = env["probe"]
    docker.validate_probe(probe)
    if probe["status"] != "ready":
        raise ValueError("no successful isolation probe")
    image = probe["image_id"]
    head = digest([anchor, digest(env)])
    for i, spec in enumerate(plan["steps"]):
        payload = wire(project, i)
        if sha256(payload).hexdigest() != spec["stdin_sha256"]:
            raise ValueError("phase input drift")
        name = f"gate-{i}.json"
        where = f"step {i + 1} ({name}, {spec['side']} {spec['action']})"
        try:
            row = record(name, lambda: dict(previous=head, index=i, request=spec,
                                            event=supervisor.run(payload, image)))
        except (OSError, ValueError, RecursionError) as exc:
            if live:
                raise
            raise ValueError(f"{where}: missing or unreadable receipt") from exc
        # The caller has checked the external result digest. Identify the first
        # changed receipt before a shorter replay prefix can mask it as extra files.
        if expected_evidence is not None and records[name] != expected_evidence.get(name):
            item = row.get("event") if isinstance(row, dict) else None
            if isinstance(item, dict) and (item.get("removed") is not True or
                                           item.get("instance") != item.get("cleanup_instance")):
                raise ValueError(f"{where}: cleanup identity or removal mismatch")
            raise ValueError(f"{where}: receipt evidence mismatch")
        event = row["event"]
        if digest(row) != digest(dict(previous=head, index=i, request=spec, event=event)):
            raise ValueError("gate receipt binding mismatch")
        head = digest(row)
        if event["name"] in seen or event["instance"] in seen:
            raise ValueError("repeated repository instance")
        seen.update([event["name"], event["instance"]])
        reason, body = execution._envelope(event, image)
        result["cleanup_verified"] = reason != "cleanup_unverified"
        step = dict(side=spec["side"], action=spec["action"], receipt=name)
        steps.append(step)
        if not reason:
            try:
                step["resources"] = execution._resources(body["before"], body["after"], probe["limits"])
            except (KeyError, TypeError, ValueError):
                reason = "invalid_resources"
        if reason:
            step["reason"] = reason
            return finish("inconclusive", reason)
        reason = step["reason"] = check(project, step, body["response"], prior)
        if reason:
            status = "keep_original" if reason == "no_matching_hotspot" else "rejected"
            return finish(status, reason)

    for phase in opt.PHASES:
        name = phase + ".json"
        # Only replay of a complete series advances shared repeat counts.
        row = record(name, lambda: opt._run_series(phase, counts.copy(), project.metadata,
                                                    project.projects, plan, image, workload=project))
        if row["failure"] is not None:
            if row["phase"] != phase or not isinstance(row["failure"], str):
                raise ValueError("invalid failed series")
            result["failed_phase"] = phase
            result["failure"] = row["failure"]
            result["cleanup_verified"] = bool(row["sides"]) and all(
                s["removed"] is True and s["instance"] for s in row["sides"].values())
            return finish("inconclusive", "measurement_failure")
        series = opt._verify_series(row, phase, counts, project.metadata, project.projects,
                                    plan, image, seen, workload=project)
        phases[phase] = series
        if phase == "calibration" and not opt._stable(series):
            return finish("inconclusive", "noise_stop")
    return finish(*opt._decision(phases["retest"]))


def review(args, folder, expected):
    for path in (*folder.parents, folder):
        repository._check_path(path)
    saved = execution._read(folder, "plan.json")
    if (type(saved) is not dict or saved.get("origin") not in adapters.ORIGINS[:2]
            or type(saved.get("reason")) is not str or type(saved.get("change_date")) is not str
            or date.fromisoformat(saved["change_date"]).isoformat() != saved["change_date"]):
        raise ValueError("invalid proposal record")
    manual = None
    if saved["origin"] == "manual":
        manual = adapters.Proposal("manual", iso._file(folder / "replacement.txt"), saved["reason"])
    project, plan, exports = prepare(args, manual, saved["change_date"])
    if digest(plan) != digest(saved) or any(iso._file(folder / k) != v for k, v in exports.items()):
        raise ValueError("project, package, proposal or patch changed")
    result = execution._read(folder, "result.json")
    if digest(result) != expected:
        raise ValueError("wrong external result digest")
    rebuilt = assess(folder, project, plan, False, expected_evidence=result["evidence"])
    files = ["plan.json", "result.json", "report.html", *exports, *rebuilt["evidence"]]
    repository._exact_tree(folder, files)
    if digest(rebuilt) != expected:
        raise ValueError("repository evidence mismatch")
    from evolab.repo_report import render
    if iso._file(folder / "report.html") != render(plan, rebuilt, exports):
        raise ValueError("report differs from verified evidence")
    return rebuilt


def run(args):
    if args.operation == "review":
        return review(args, args.run.absolute(), args.expect)
    if bool(args.candidate) != bool(args.reason):
        raise ValueError("use --candidate and --reason together")
    manual = adapters.Proposal("manual", iso._file(args.candidate), args.reason) if args.candidate else None
    project, plan, exports = prepare(args, manual, date.today().isoformat())
    if getattr(args, "plan_expect", None) is not None and digest(plan) != args.plan_expect:
        raise ValueError("unexpected proposal")
    folder = args.out.absolute()
    opt._outside(folder, args.snapshot)
    write_once(folder / "plan.json", plan)
    for name, data in exports.items():
        with (folder / name).open("xb") as f:
            f.write(data)
    if args.operation == "propose":
        return dict(status="proposed", plan_sha256=digest(plan), origin=plan["origin"])
    from evolab.repo_report import render
    with benchmark.exclusive():
        result = assess(folder, project, plan, True)
        write_once(folder / "result.json", result)
        with (folder / "report.html").open("xb") as f:
            f.write(render(plan, result, exports))
    return review(args, folder, digest(result))


def execute(args):
    try:
        result = run(args)
    except (KeyError, TypeError, IndexError, AttributeError, ArithmeticError, SyntaxError) as exc:
        raise ValueError("invalid repository project or evidence") from exc
    summary = {k: result[k] for k in ("status", "origin", "plan_sha256")}
    if args.operation != "propose":
        summary.update(result_sha256=digest(result), reason=result["reason"],
                       cleanup_verified=result["cleanup_verified"])
    print(json.dumps(summary, indent=2))
    return 0 if result["status"] in ("proposed", "recommend_review") else 2

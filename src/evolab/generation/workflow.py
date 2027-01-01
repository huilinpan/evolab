"""Freeze a trusted contract, then generate, recheck, review or repair one function."""
from time import monotonic
from uuid import uuid4

from evolab.contracts import Candidate
from evolab.generation import codegen, function_spec, repair, review
from evolab.generation.acceptance import make_plan
from evolab.generation.imports import exported_spec, import_spec, read_file, recheck
from evolab.generation.proposals import ProposalError, Provider
from evolab.generation.report import REASONS, public_tests, save_report, write_json
from evolab.generation.spec import RankingSpec, parse_requirement
from evolab.generation.verification import verify


def _provider(args):
    if getattr(args, "local_model", None) or getattr(args, "replay", None):
        if getattr(args, "recheck", None):
            raise ValueError("recheck does not accept a proposal provider")
        return Provider(replay=args.replay, local_model=args.local_model)
    return None


def _generate(plan, source, provider, out, *, auto_repair):
    if source is None:
        origin = provider.origin if provider else "rule_codegen"
        source = (provider.propose(plan.spec, examples=public_tests(plan)) if provider
                  else codegen.generate(plan.spec))
        if auto_repair:
            return repair.examine(plan, source, provider, out, repair=True, initial_origin=origin)
        action = "generate"
    else:
        origin = "local_candidate"
        action = "recheck"
    candidate = Candidate(id="candidate-1", source=source)
    (out / "solution.py").write_bytes(source.encode())
    report = verify(source, plan)
    report["candidate"] = dict(id=candidate.id, sha256=candidate.sha256, origin=origin,
                               parent=None, action=action, attempt=1)
    return report


def execute(args):
    started = monotonic()
    out = args.out
    if out.exists():
        raise ValueError("output directory already exists")
    folder, token = getattr(args, "from_plan", None), getattr(args, "confirm", None)
    if folder is None and token is not None:
        raise ValueError("--confirm requires --from-plan")
    auto_repair = getattr(args, "auto_repair", False)
    suggestions = getattr(args, "suggestions", None)
    source, plan_ref = None, None
    if folder is not None:
        from evolab.generation.plan_files import confirmed
        spec, plan_ref = confirmed(folder, token)
        if isinstance(spec, function_spec.FunctionSpec):
            from evolab.generation import function_workflow
            return function_workflow.execute(args, spec, started, plan_ref)
        if suggestions:
            raise ValueError("--suggestions requires a typed function")
        plan = make_plan(spec)
        if auto_repair:
            plan = review.with_probes(plan)
    elif getattr(args, "recheck", None):
        if suggestions:
            raise ValueError("--recheck uses frozen inputs only")
        if auto_repair:
            raise ValueError("--auto-repair cannot be used with --recheck")
        if (args.recheck/"function_manifest.json").is_file():
            from evolab.generation import function_workflow
            return function_workflow.execute(args, function_spec.load_spec(args.recheck/"spec.json"), started)
        plan, source = recheck(args.recheck)
    else:
        decision, extras = import_spec(args.spec) if args.spec else (parse_requirement(args.requirement), ())
        if isinstance(decision, function_spec.FunctionSpec):
            from evolab.generation import function_workflow
            return function_workflow.execute(args, decision, started)
        if suggestions:
            raise ValueError("--suggestions requires a typed function")
        if decision.status != "ready":
            out.mkdir(parents=True)
            report = decision.model_dump(mode="json", exclude={"spec"})
            save_report(out, dict(report, deliverable=False))
            print(decision.status, *decision.questions, sep="\n")
            return 2
        plan = make_plan(decision.spec, extras) if extras else make_plan(decision.spec)
        if args.command != "generate" or auto_repair:
            plan = review.with_probes(plan)
        if args.command != "generate":
            source = read_file(args.source)

    provider = _provider(args)
    report = run_plan(plan, args.command, source, provider, out, auto_repair=auto_repair, started=started,
                      plan_ref=plan_ref)
    print(f"{report['status']} | {out / 'report.md'}")
    if report["status"] == "verified":
        return 0
    if report.get("stop") in {"invalid_response", "model_unavailable", "replay_miss", "model_error"}:
        return 2
    return 1 if report["status"] in {"invalid_source", *repair.FAILURES} else 2


def run_plan(plan, command, source, provider, out, *, auto_repair, started, plan_ref=None):
    """Use the same frozen plan and evidence writer for single and study runs."""
    out.mkdir(parents=True)
    spec = plan.spec
    write_json(out / "tests.json", public_tests(plan))
    if plan_ref is not None:
        from evolab.contracts import digest
        plan_ref["acceptance_sha256"] = digest(plan.model_dump(mode="json"))
        write_json(out / "plan_ref.json", plan_ref)
    if command == "generate":
        try:
            report = _generate(plan, source, provider, out, auto_repair=auto_repair)
        except ProposalError as exc:
            report = dict(status=str(exc), deliverable=False, questions=[REASONS[str(exc)]])
        if auto_repair:
            report["auto_repair"] = True
    else:
        report = repair.examine(plan, source, provider, out, repair=command == "repair")
        if command == "review":
            report["deliverable"] = False

    origin = report["candidate"]["origin"] if "candidate" in report else provider.origin
    write_json(out / "spec.json", exported_spec(plan, origin))
    if command != "review" and "candidate" in report:
        report["recheck"] = f"python -m evolab generate --recheck . --out ../recheck-{uuid4().hex[:8]}"
    if isinstance(spec, RankingSpec):
        report.update(metric=spec.metric, k=spec.k)
    report.update(
        command=command, task=spec.entry, version=spec.version, spec_sha256=plan.spec_sha256,
        oracle_version=plan.oracle_version, holdout_version=plan.holdout_version,
        provider=provider.stats if provider else dict(
            origin="rule_repair" if command == "repair" else origin,
            requests=0, replays=0, calls=[], model_version=None),
        elapsed_ms=round((monotonic() - started) * 1000),
    )
    if plan_ref is not None:
        report["plan_ref"] = plan_ref
    save_report(out, report)
    return report

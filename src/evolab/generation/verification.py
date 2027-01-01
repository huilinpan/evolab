"""Only the controller issues verdicts. A failed development gate seals off the holdout."""
import json
import platform

from evolab import benchmark
from evolab.evaluator.judge import judge
from evolab.generation import codegen
from evolab.generation.acceptance import AcceptancePlan
from evolab.generation.spec import CollapseSpec
from evolab.runner import docker


def _count(cases):
    return {"status": "not_started", "passed": 0, "total": len(cases)}


def _preview(value):
    # Do not project arbitrary candidate strings or diagnostic streams.
    if type(value) is list:
        return [x if type(x) in (int, bool) else None for x in value[:1024]]
    return None


def _record_development(report, cases, result, verdict, review):
    # The standard judge stops on the first difference. During review, also
    # judge each public row separately to establish which tests regressed.
    if verdict.status not in {"eligible", "input_mutated", "wrong_answer", "invalid_type"}:
        return
    rows = json.loads(result.stdout)["rows"]
    for case, row in zip(cases, rows, strict=True):
        summary = report["public_summary"] if case.id in report["public"] else report["properties"]
        if review and verdict.status != "eligible":
            single = result.model_copy(update={"stdout": json.dumps({"status": "ok", "rows": [row]})})
            current = judge(single, [case])
            if current.status == "protocol_error":
                return "protocol_error"
        else:
            current = verdict
        status = current.status if case.id == current.case_id else "passed"
        record = dict(id=case.id, expected=list(case.expected), actual=_preview(row["value"]),
                      status=status, mutated=row["mutated"])
        if case.id in report["public"]:
            report["public"][case.id] = record
        if status != "passed":
            summary["status"] = status
            example = dict(record, **case.inputs.model_dump(mode="json"),
                           first_difference=current.index)
            report.setdefault("counterexample", example)
            if review:
                report.setdefault("development_failures", {})[case.id] = example
                continue
            break
        summary["passed"] += 1
        if summary["passed"] == summary["total"]:
            summary["status"] = "passed"


def _run(execute, source, cases, phase, report, review=False):
    result = execute(source, [case.inputs for case in cases])
    evidence = dict(phase=phase, cleanup_verified=result.cleanup_verified,
                    container=result.container, transport=result.status, returncode=result.returncode)
    report["executions"].append(evidence)
    if not result.cleanup_verified and result.container:
        status = "cleanup_failed"
    elif result.status == "ok" and (
            not result.cleanup_verified or not result.container or result.returncode != 0):
        status = "protocol_error"
    else:
        verdict = judge(result, cases)
        status = verdict.status
        if phase == "development":
            status = _record_development(report, cases, result, verdict, review) or status
    if phase == "holdout":
        if status == "eligible":
            report["holdout"].update(status="passed", passed=len(cases))
        else:
            report["holdout"]["status"] = status
    elif report["public_summary"]["status"] == "not_started":
        report["public_summary"]["status"] = status
    return status


def _isolated(source, plan, report, review):
    runner = docker.DockerRunner()
    probe = runner.doctor()
    env = report["environment"]
    if probe.get("probe_cleanup_verified") is False:
        env.update(status="runner_unavailable", probe_cleanup_verified=False)
        return "cleanup_failed"
    if probe.get("status") != "ready":
        env["status"] = "runner_unavailable"
        return "runner_unavailable"
    try:
        docker.validate_probe(probe)
    except ValueError as exc:
        raise docker.Unavailable("invalid probe") from exc
    env.update({key: probe[key] for key in ("status", "server", "image_id", "probe_cleanup_verified")})
    execute = runner.execute_events if isinstance(plan.spec, CollapseSpec) else runner.execute_ranking
    status = _run(execute, source, plan.public + plan.properties, "development", report, review)
    if status != "eligible":
        return status
    status = _run(execute, source, plan.holdout, "holdout", report)
    return "verified" if status == "eligible" else status


def verify(source: str, plan: AcceptancePlan, *, review=False) -> dict:
    report = dict(
        executions=[], static={"passed": False},
        environment=dict(status="not_started", python=platform.python_version(), image=docker.IMAGE,
                         wall_seconds=docker.WALL_SECONDS, stream_bytes=docker.OUTPUT_BYTES,
                         protocol_bytes=docker.PROTOCOL_BYTES, memory_mib=512, cpus=1, pids=32),
        public={c.id: dict(id=c.id, status="not_checked") for c in plan.public},
        public_summary=_count(plan.public), properties=_count(plan.properties), holdout=_count(plan.holdout),
    )
    try:
        ast_hash = codegen.check_source(source, plan.spec)
    except (SyntaxError, ValueError, RecursionError, OverflowError) as exc:
        report["static"]["reason"] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        status = "invalid_source"
    else:
        report["static"].update(passed=True, ast_sha256=ast_hash)
        try:
            with benchmark.exclusive():
                status = _isolated(source, plan, report, review)
        except (docker.Unavailable, OSError):
            status = "runner_unavailable"
            report["environment"]["status"] = status
    report["public"] = list(report["public"].values())
    report.update(status=status, deliverable=status == "verified")
    return report

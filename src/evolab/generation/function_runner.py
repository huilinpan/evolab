"""Controller-side judging of generic functions. No candidate source runs here."""
import ast
import platform

from evolab import benchmark
from evolab.agent.model import checked_function
from evolab.contracts import digest
from evolab.evidence import decode_json
from evolab.generation import codegen
from evolab.generation.function_spec import check_value
from evolab.runner import docker

BUILTINS = codegen._BUILTINS | {"any", "all", "str", "bool"}
METHODS = codegen._METHODS | {"lower", "upper", "strip", "join", "split", "count", "startswith", "endswith"}


def check_source(spec, source):
    tree = checked_function(source, spec.entry, spec.args)
    fn = tree.body[0]
    annotations = [(arg.annotation, param.type) for arg, param in zip(fn.args.args, spec.parameters, strict=True)]
    for node, name in [*annotations, (fn.returns, spec.result)]:
        if node is not None and ast.unparse(node).replace(" ", "") != name:
            raise ValueError("annotation does not match contract")
    return codegen.check_body(tree, builtins=BUILTINS, methods=METHODS)


def _judge(spec, row, expected):
    state = row["status"]
    if type(row["mutated"]) is not bool or set(row) != (
            {"status","mutated","value"} if state == "ok" else {"status","mutated"}):
        raise ValueError
    if state not in {"ok","invalid_type","output_limit","runtime_error"}:
        raise ValueError
    if row["mutated"]:
        return "input_mutated"
    if state != "ok":
        return state
    try:
        check_value(spec.result, row["value"], spec.limits)
    except ValueError:
        return "invalid_type"
    return "passed" if digest(row["value"]) == digest(expected) else "wrong_answer"


def _batch(runner, spec, source, cases, phase, report):
    result = runner.execute_function(spec, source, [c.inputs for c in cases])
    report["executions"].append(dict(phase=phase, transport=result.status, container=result.container,
                                     cleanup_verified=result.cleanup_verified, returncode=result.returncode))
    if not result.cleanup_verified and result.container:
        return "cleanup_failed"
    if result.status != "ok":
        return result.status
    if not result.container or not result.cleanup_verified or result.returncode != 0:
        return "protocol_error"
    try:
        reply = decode_json(result.stdout.encode())
        if reply == {"status":"syntax_error"}:
            return "syntax_error"
        if (not isinstance(reply,dict) or set(reply) != {"status","rows"} or reply["status"] != "ok"
                or not isinstance(reply["rows"], list) or len(reply["rows"]) != len(cases)):
            return "protocol_error"
        statuses = [_judge(spec, row, case.expected) for case,row in zip(cases, reply["rows"], strict=True)]
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return "protocol_error"
    group = report[phase]
    group["passed"] = statuses.count("passed")
    if phase == "development":
        for i, (status, case, row) in enumerate(zip(statuses,cases,reply["rows"],strict=True)):
            report["public"].append(dict(id=i+1, status=status))
            if status != "passed" and "counterexample" not in report:
                example = dict(id=i+1, status=status, inputs=case.inputs, expected=case.expected)
                if status == "wrong_answer":
                    example["actual"] = row["value"]
                report["counterexample"] = example
    return next((s for s in statuses if s != "passed"), "passed")


def _isolated(spec, source, public, private, report, checkpoint):
    runner = docker.DockerRunner()
    probe = runner.doctor()
    if probe.get("probe_cleanup_verified") is False:
        return "cleanup_failed"
    if probe.get("status") != "ready":
        return "runner_unavailable"
    docker.validate_probe(probe)
    report["environment"].update({k:probe[k] for k in ("server","image_id","probe_cleanup_verified")})
    for phase, cases in (("development",public),("holdout",private)):
        if not cases:
            return "examples_passed"
        checkpoint()
        status = _batch(runner,spec,source,cases,phase,report)
        report[phase]["status"] = status
        if status != "passed":
            return status
    return "verified" if spec.reference else "examples_passed"


def verify(spec, source, public, private, checkpoint=lambda: None):
    report = dict(static=dict(passed=False), executions=[], public=[],
                  environment=dict(python=platform.python_version(), image=docker.IMAGE,
                                   wall_seconds=docker.WALL_SECONDS, memory_mib=512, cpus=1),
                  development=dict(total=len(public), passed=0, status="not_started"),
                  holdout=dict(total=len(private), passed=0, status="not_started"))
    try:
        identity = check_source(spec,source)
    except (ValueError, SyntaxError, OverflowError, RecursionError):
        status = "invalid_source"
    else:
        report["static"].update(passed=True, ast_sha256=identity)
        status = "draft"
        if public and not spec.unresolved and spec.example_origin == "user":
            try:
                with benchmark.exclusive():
                    status = _isolated(spec, source, public, private, report, checkpoint)
            except (OSError, docker.Unavailable, ValueError):
                status = "runner_unavailable"
    report.update(status=status, deliverable=status == "verified")
    return report

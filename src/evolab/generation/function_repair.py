"""Review and repair typed functions using only reproducible public observations."""
import ast
import hashlib
from difflib import unified_diff

from evolab.contracts import digest
from evolab.generation import function_runner
from evolab.generation.proposals import ProposalError
from evolab.generation.repair import LIMIT

REPAIRABLE = {"invalid_type", "wrong_answer", "input_mutated", "runtime_error", "output_limit"}


def _hint(source, status, reference):
    """Return a location to inspect. No trace or root-cause claim."""
    nodes = list(ast.walk(ast.parse(source)))
    if status == "input_mutated":
        for node in nodes:
            if (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store)
                    or isinstance(node, ast.Attribute) and node.attr in {"append","pop","sort","extend","reverse"}):
                return node.lineno
    if status == "wrong_answer":
        for node in nodes:
            if (reference in {"runs-v1", "unique-strings-v1"} and isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name) and node.func.id == "sorted"):
                return node.lineno
            if (reference == "unique-strings-v1" and isinstance(node, ast.Attribute)
                    and node.attr in {"lower", "upper", "strip"}):
                return node.lineno
            if (reference == "closed-intervals-v1" and isinstance(node, ast.Compare)
                    and any(isinstance(op, (ast.Lt, ast.Gt)) for op in node.ops)):
                return node.lineno
        for node in nodes:
            if reference == "runs-v1" and isinstance(node, ast.AugAssign):
                return node.lineno
            if reference == "closed-intervals-v1" and isinstance(node, ast.For):
                return node.lineno
    return next((n.lineno for n in nodes if isinstance(n, ast.Return)), 1)


def _reproduce(spec, source, public, case, executions, name):
    replay = function_runner.verify(spec, source, [public[case["id"] - 1]], [])
    executions.extend(dict(x, version=name, phase="reproduce") for x in replay["executions"])
    observed = replay.get("counterexample")
    if not observed:
        return None, replay["status"] if replay["status"] != "examples_passed" else "not_reproduced"
    if digest(observed) != digest(dict(case, id=1)):
        return None, "not_reproduced"
    return dict(reproduced=True, case=case, line_hint=_hint(source, case["status"], spec.reference)), None


def examine(spec, source, public, private, out, provider, command, origin, layers):
    attempts, executions, regressions = [], [], []
    seen = set()
    initial = source
    previous = None
    for index in range(LIMIT + 1):
        name = f"v{index}"
        raw = source.encode()
        (out / f"{name}.py").write_bytes(raw)
        result = function_runner.verify(spec, source, public, private)
        executions.extend(dict(x, version=name) for x in result["executions"])
        failed = {x["id"] for x in result["public"] if x["status"] != "passed"}
        status = result["status"]
        version = dict(id=name, origin=origin, sha256=hashlib.sha256(raw).hexdigest(),
                       parent=attempts[-1]["sha256"] if attempts else None,
                       action="repair" if index else ("generate" if command == "generate" else "review"))
        findings = []
        attempts.append(dict(version, status=status, findings=findings, failed_cases=sorted(failed),
                             static=result["static"], development=result["development"], holdout=result["holdout"]))
        if status == "verified":
            stop = "already_correct" if command == "repair" and not index else status
            break
        if result["holdout"]["status"] != "not_started":
            stop = "holdout_failed" if status in REPAIRABLE else status
            break
        if status not in REPAIRABLE or not failed or not result.get("counterexample"):
            stop = status
            break
        if previous is not None:
            regressions = sorted(failed - previous)
            if regressions or failed == previous:
                stop = "regression" if regressions else "no_progress"
                break
        finding, stop = _reproduce(spec, source, public, result["counterexample"], executions, name)
        if not finding:
            break
        finding["layer"] = layers[finding["case"]["id"] - 1]
        findings.append(finding)
        if command == "review":
            stop = status
            break
        if index == LIMIT:
            stop = "budget_exhausted"
            break
        if provider is None:
            stop = "provider_required"
            break
        previous = failed
        seen.add(result["static"]["ast_sha256"])
        try:
            proposed = provider.repair(spec, source, finding)
        except ProposalError as exc:
            stop = str(exc)
            break
        try:
            identity = function_runner.check_source(spec, proposed)
        except (ValueError, SyntaxError, RecursionError, OverflowError):
            identity = None  # Record the failed static check as its own version.
        if identity in seen:
            stop = "duplicate"
            break
        source, origin = proposed, provider.origin

    if len(attempts) > 1:
        delta = unified_diff(initial.splitlines(), source.splitlines(), fromfile="v0.py",
                             tofile=name+".py", lineterm="")
        (out/"changes.diff").write_bytes(("\n".join(delta)+"\n").encode())
    result.update(candidate=version, executions=executions, attempts=attempts, stop=stop,
                  findings=findings, regressions=regressions, repair_rounds=len(attempts)-1)
    return source, result

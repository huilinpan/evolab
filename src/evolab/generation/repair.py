"""Bounded public-feedback repair. Never receives holdout rows or oracle code."""
import ast
from difflib import unified_diff

from evolab.contracts import Candidate
from evolab.generation import codegen, review
from evolab.generation.proposals import ProposalError
from evolab.generation.verification import verify

LIMIT = 2
FAILURES = {"wrong_answer", "invalid_type", "input_mutated"}


def _replace(source, node, text):
    lines = source.encode().splitlines(keepends=True)
    prefix = b"".join(lines[:node.lineno-1]) + lines[node.lineno-1][:node.col_offset]
    suffix = lines[node.end_lineno-1][node.end_col_offset:] + b"".join(lines[node.end_lineno:])
    return (prefix + text.encode() + suffix).decode()


def _targeted(source, finding):
    rule = finding["rule"]
    node = review.location(source, rule)
    if rule == "non_adjacent":
        if isinstance(node, ast.Return) and ast.unparse(node.value) == "list(dict.fromkeys(events))":
            return _replace(source, node.value,
                            "[v for i, v in enumerate(events) if not i or v != events[i - 1]]")
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            item, result = node.left, node.comparators[0]
            if isinstance(item, ast.Name) and isinstance(result, ast.Name):
                return _replace(source, node, f"(not {result.id} or {result.id}[-1] != {item.id})")
    if rule == "refund" and isinstance(node, ast.Call) and len(node.args) == 1:
        return _replace(source, node, ast.unparse(node.args[0]))
    if rule == "tie_break" and isinstance(node, ast.Lambda) and len(node.args.args) == 1:
        field = node.body
        if isinstance(field, ast.Tuple) and len(field.elts) == 2:
            field = field.elts[0]
        if isinstance(field, ast.UnaryOp) and isinstance(field.op, ast.USub):
            return _replace(source, node.body, f"({ast.unparse(field)}, {node.args.args[0].arg})")
    raise ProposalError("no_patch")


def _diff(before, after, start, end):
    return "".join(unified_diff(before.splitlines(True), after.splitlines(True),
                                fromfile=start, tofile=end))


def _identity(source, spec):
    try:
        return codegen.check_source(source, spec)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return None


def examine(plan, initial, provider, output, *, repair, initial_origin="local_candidate"):
    """Verify a frozen version once. Only a public wrong answer can trigger repair."""
    versions, executions, seen = [], [], set()
    current, previous_failures = initial, None
    origin, regressions = initial_origin, []
    first_action = "review" if initial_origin == "local_candidate" else "generate"
    for index in range(LIMIT + 1):
        name = f"v{index}"
        candidate = Candidate(id=name, source=current)
        if repair:
            (output / f"{name}.py").write_bytes(current.encode())
        result = verify(current, plan, review=True)
        executions.extend(dict(row, version=name) for row in result["executions"])
        findings = review.findings(current, plan, result)
        failed = result.pop("development_failures", {})
        status = result["status"]
        version = dict(id=name, origin=origin, sha256=candidate.sha256,
                       parent=versions[-1]["sha256"] if versions else None,
                       attempt=index + 1, action=first_action if not index else "repair")
        versions.append(dict(version, status=status, findings=findings, failed_cases=list(failed),
                             static=result["static"], public_summary=result["public_summary"],
                             properties=result["properties"], holdout=result["holdout"]))
        if status == "verified":
            stop = "already_correct" if repair and not index and first_action == "review" else "verified"
            break
        if result["holdout"]["status"] != "not_started":
            stop = "holdout_failed" if status in FAILURES else status
            break
        if not repair or status not in FAILURES or not failed:
            stop = status
            break
        if previous_failures is not None:
            regressions = sorted(set(failed) - previous_failures)
            if regressions:
                stop = "regression"
                result["regression_example"] = failed[regressions[0]]
                break
            if set(failed) == previous_failures:
                stop = "no_progress"
                break
        if index == LIMIT:
            stop = "budget_exhausted"
            break

        previous_failures = set(failed)
        seen.add(result["static"]["ast_sha256"])
        try:
            if provider:
                proposal = provider.propose(plan.spec, source=current, failure=findings[0])
                next_origin = provider.origin
            else:
                proposal = _targeted(current, findings[0])
                next_origin = "rule_repair"
        except ProposalError as exc:
            stop = str(exc)
            break
        if _identity(proposal, plan.spec) in seen:
            stop = "duplicate"
            break
        current, origin = proposal, next_origin

    if repair:
        (output / "solution.py").write_bytes(current.encode())
        if len(versions) > 1:
            (output / "changes.diff").write_text(_diff(initial, current, "v0.py", f"{name}.py"),
                                                 encoding="utf-8", newline="\n")
    result.update(candidate=version, attempts=versions, executions=executions, findings=findings,
                  stop=stop, regressions=regressions, repair_rounds=len(versions)-1)
    return result

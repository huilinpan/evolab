"""Only the controller compares results against reference values."""
import json

from evolab.contracts import Case, ExecutionResult, Verdict, digest

ROW_REQUIRED = {"kind", "value", "mutated"}
ROW_ALLOWED = ROW_REQUIRED | {"bad_index", "bad_kind"}
COUNTEREXAMPLE_SCHEMA = "evolab-counterexample-v1"
COUNTEREXAMPLE_REPLAY_SCHEMA = "evolab-counterexample-replay-v1"
COUNTEREXAMPLE_STATUSES = frozenset({"wrong_answer", "input_mutated", "invalid_type", "runtime_error"})


def judge(result: ExecutionResult, cases: list[Case]) -> Verdict:
    if result.status != "ok":
        detail = result.stderr[:240]
        if not detail and result.status == "protocol_error":
            detail = "protocol response exceeded limit"
        return Verdict(status=result.status, detail=detail)
    try:
        response = json.loads(result.stdout)
        if not isinstance(response, dict):
            raise ValueError("response must be an object")
        state = response.get("status")
        if state == "syntax_error":
            return Verdict(status="syntax_error", detail=f"line {response.get('line')}")
        if state == "runtime_error":
            exc_name = response.get("exception")
            if type(exc_name) is not str or not exc_name:
                raise ValueError("invalid exception metadata")
            case_id = None
            if "case_index" in response and response["case_index"] is not None:
                idx = response["case_index"]
                if type(idx) is not int or not (0 <= idx < len(cases)):
                    raise ValueError("invalid runtime_error case_index")
                case_id = cases[idx].id
            return Verdict(status="runtime_error", case_id=case_id, detail=exc_name)
        rows = response.get("rows")
        if state != "ok" or type(rows) is not list or len(rows) != len(cases) or not cases:
            raise ValueError("missing or extra result rows")
        for case, row in zip(cases, rows, strict=True):
            if (type(row) is not dict or not (ROW_REQUIRED <= set(row) <= ROW_ALLOWED)
                    or ("bad_index" in row) != ("bad_kind" in row)):
                raise ValueError("invalid result schema")
            if type(row["mutated"]) is not bool or type(row["kind"]) is not str:
                raise ValueError("invalid result metadata")
            has_bad = "bad_index" in row
            if has_bad:
                bi, bk = row["bad_index"], row["bad_kind"]
                if (row["kind"] != "list" or type(bi) is not int or bi < 0
                        or type(bk) is not str or not bk or bk == "int"):
                    raise ValueError("invalid element type diagnostic")
            value = row["value"]
            if row["mutated"]:
                return Verdict(status="input_mutated", case_id=case.id, actual=value)
            if row["kind"] != "list" or type(value) is not list:
                return Verdict(status="invalid_type", case_id=case.id, actual=value,
                               detail=f"expected list[int], received {row['kind']}")
            for i, item in enumerate(value):
                if has_bad and i == row["bad_index"]:
                    return Verdict(status="invalid_type", case_id=case.id, actual=value,
                                   index=i, detail=f"expected int, received {row['bad_kind']}")
                if type(item) is not int:
                    return Verdict(status="invalid_type", case_id=case.id, actual=value,
                                   index=i, detail=f"expected int, received {type(item).__name__}")
            if has_bad:
                return Verdict(status="invalid_type", case_id=case.id, actual=value,
                               index=row["bad_index"],
                               detail=f"expected int, received {row['bad_kind']}")
            if tuple(value) != case.expected:
                first = next((i for i, (a, b) in enumerate(zip(value, case.expected))
                              if a != b), min(len(value), len(case.expected)))
                return Verdict(status="wrong_answer", case_id=case.id, index=first, actual=value)
    except (ValueError, RecursionError) as exc:
        return Verdict(status="protocol_error", detail=str(exc)[:160])
    return Verdict(status="eligible")


def _clip_actual(actual, expected_len: int):
    if isinstance(actual, list):
        return actual[:expected_len + 1]
    return actual


def counterexample_from_verdict(verdict: Verdict, cases, *, task: str, public_ids) -> dict | None:
    """Build a replayable public counterexample or a strictly redacted hidden marker."""
    if verdict.status not in COUNTEREXAMPLE_STATUSES or verdict.case_id is None:
        return None
    case = next((c for c in cases if c.id == verdict.case_id), None)
    if case is None:
        raise ValueError("verdict case_id not found in cases")
    allowed = set(public_ids)
    if verdict.case_id not in allowed:
        body = {
            "schema": COUNTEREXAMPLE_SCHEMA,
            "task": task,
            "case_scope": "hidden_redacted",
            "replayable": False,
            "case_id": None,
            "inputs": None,
            "expected": None,
            "observed_status": verdict.status,
            "observed_actual": None,
            "first_diff_index": None,
            "detail": "",
        }
        body["sha256"] = digest(body)
        return body

    dumped = case.model_dump(mode="json")
    inputs = {k: v for k, v in dumped.items() if k not in ("id", "expected")}
    body = {
        "schema": COUNTEREXAMPLE_SCHEMA,
        "task": task,
        "case_scope": "public",
        "replayable": True,
        "case_id": case.id,
        "inputs": inputs,
        "expected": list(case.expected),
        "observed_status": verdict.status,
        "observed_actual": _clip_actual(verdict.actual, len(case.expected)),
        "first_diff_index": verdict.index,
        "detail": verdict.detail,
    }
    body["sha256"] = digest(body)
    return body


def to_case(counterexample: dict):
    """Reconstruct and independently verify a single public case from a counterexample dict."""
    if not isinstance(counterexample, dict):
        raise ValueError("counterexample must be a JSON object")
    if counterexample.get("schema") != COUNTEREXAMPLE_SCHEMA:
        raise ValueError("unsupported counterexample schema")
    if counterexample.get("case_scope") != "public" or counterexample.get("replayable") is not True:
        raise ValueError("counterexample is not replayable")
    recorded_sha = counterexample.get("sha256")
    body = {k: v for k, v in counterexample.items() if k != "sha256"}
    if not isinstance(recorded_sha, str) or digest(body) != recorded_sha:
        raise ValueError("counterexample checksum mismatch")

    task = counterexample.get("task")
    case_id = counterexample.get("case_id")
    inputs = counterexample.get("inputs")
    expected = counterexample.get("expected")
    if not isinstance(case_id, str) or not case_id.strip() or not isinstance(inputs, dict) or not isinstance(expected, list):
        raise ValueError("incomplete counterexample case payload")

    from evolab.benchmarks.tasks import load_task
    if task not in ("D01", "D02", "D03") or "id" in inputs or "expected" in inputs:
        raise ValueError("invalid public case identity")
    spec, _, _ = load_task(task)
    published = next((item for item in spec.examples if item.id == case_id), None)
    if published is None or digest(published.model_dump(mode="json")) != digest(
            dict(inputs, id=case_id, expected=expected)):
        raise ValueError("case or expected result differs from published example")
    if task == "D01":
        from evolab.benchmarks.d01 import reference as d01_reference
        case = Case.model_validate({"id": case_id, **inputs, "expected": expected})
        oracle = d01_reference(case.events, case.window)
        if tuple(oracle) != case.expected:
            raise ValueError("counterexample expected disagrees with independent D01 oracle")
        return case
    if task in ("D02", "D03"):
        from evolab.benchmarks.tasks import OrderCase, TextCase, reference as task_reference
        cls = OrderCase if task == "D02" else TextCase
        case = cls.model_validate({"id": case_id, **inputs, "expected": expected})
        if task_reference(case) != case.expected:
            raise ValueError(f"counterexample expected disagrees with independent {task} oracle")
        return case
    raise ValueError(f"unsupported counterexample task: {task!r}")


def replay_counterexample(counterexample: dict, execution: ExecutionResult) -> dict:
    """Re-judge the exact same public counterexample against an isolated execution result."""
    case = to_case(counterexample)
    if execution.status == "runner_unavailable":
        replayed_status = "runner_unavailable"
        verdict = Verdict(status="runner_unavailable", detail=execution.stderr[:160])
    elif not execution.cleanup_verified:
        replayed_status = "cleanup_failed"
        verdict = Verdict(status="runner_unavailable", detail="container cleanup unverified")
    else:
        verdict = judge(execution, [case])
        replayed_status = verdict.status

    resolved = replayed_status == "eligible"
    recorded_status = counterexample["observed_status"]
    recorded_index = counterexample.get("first_diff_index")
    reproduced = (
        replayed_status == recorded_status
        and (recorded_index is None or verdict.index == recorded_index)
        and digest(_clip_actual(verdict.actual, len(case.expected))) == digest(counterexample.get("observed_actual"))
        and (recorded_status != "runtime_error" or verdict.detail == counterexample.get("detail"))
    )
    changed_failure = (
        not resolved
        and not reproduced
        and replayed_status not in ("runner_unavailable", "cleanup_failed")
    )
    return {
        "schema": COUNTEREXAMPLE_REPLAY_SCHEMA,
        "task": counterexample["task"],
        "case_id": case.id,
        "counterexample_sha256": counterexample["sha256"],
        "recorded_status": recorded_status,
        "recorded_index": recorded_index,
        "replayed_status": replayed_status,
        "replayed_index": verdict.index,
        "replayed_actual": _clip_actual(verdict.actual, len(case.expected)),
        "replayed_detail": verdict.detail,
        "reproduced": reproduced,
        "resolved": resolved,
        "changed_failure": changed_failure,
        "cleanup_verified": execution.cleanup_verified,
        "container": execution.container,
    }

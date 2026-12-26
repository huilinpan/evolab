"""Only the controller compares results against reference values."""
import json

from evolab.contracts import Case, ExecutionResult, Verdict

ROW_REQUIRED = {"kind", "value", "mutated"}
ROW_ALLOWED = ROW_REQUIRED | {"bad_index", "bad_kind"}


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

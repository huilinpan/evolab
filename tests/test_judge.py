import json

import pytest

from evolab.benchmarks.d01 import load_cases
from evolab.contracts import ExecutionResult
from evolab.evaluator.judge import judge

CASES = load_cases()[1][:5]


def response(value, **changes):
    row = {"kind": "list", "value": value, "mutated": False, **changes}
    return ExecutionResult(status="ok", stdout=json.dumps({"status": "ok", "rows": [row]}))


@pytest.mark.parametrize("value,status,index", [
    ([1, 1, 2], "eligible", None),
    ([1, 1, 1], "wrong_answer", 2),
    ([1, 1], "wrong_answer", 2),
    ([1, 1, 2, 3], "wrong_answer", 3),
    ([True, True, 2], "invalid_type", 0),
    ([1.0, 1, 2], "invalid_type", 0),
    ("112", "invalid_type", None),
])
def test_first_difference(value, status, index):
    verdict = judge(response(value), CASES[3:4])
    assert (verdict.status, verdict.index) == (status, index)
    if status != "eligible":
        assert verdict.case_id == "repeated_user"


def test_shape_and_mutation():
    assert judge(response([], kind="tuple"), CASES[:1]).status == "invalid_type"
    assert judge(response([], mutated=True), CASES[:1]).status == "input_mutated"
    assert judge(response([], mutated=1), CASES[:1]).status == "protocol_error"


@pytest.mark.parametrize("raw", ["", "{}", "null", "bad", '{"status":"eligible"}',
                                 '{"status":"ok","rows":[]}', '{"status":"ok","rows":[null]}'])
def test_protocol_errors(raw):
    assert judge(ExecutionResult(status="ok", stdout=raw), CASES[:1]).status == "protocol_error"


@pytest.mark.parametrize("status", ["timeout", "memory_limit", "output_limit",
                                    "protocol_error", "runner_unavailable"])
def test_transport_failure_overrides_stdout(status):
    result = response([]).model_copy(update={"status": status})
    verdict = judge(result, CASES[:1])
    assert verdict.status == status
    if status == "protocol_error":
        assert "protocol" in verdict.detail


def test_element_type_diagnostics_and_runtime_case_mapping():
    nan_row = response([1, None], bad_index=1, bad_kind="float")
    v_nan = judge(nan_row, CASES[3:4])
    assert (v_nan.status, v_nan.case_id, v_nan.index) == ("invalid_type", "repeated_user", 1)
    assert "float" in v_nan.detail

    far_set = response([1] * 64, bad_index=80, bad_kind="set")
    v_far = judge(far_set, CASES[3:4])
    assert (v_far.status, v_far.index) == ("invalid_type", 80)
    assert "set" in v_far.detail

    for bad_extra in [{"bad_index": 0}, {"bad_index": 0, "bad_kind": "int"},
                      {"bad_index": True, "bad_kind": "bool"}, {"bad_index": -1, "bad_kind": "set"}]:
        assert judge(response([1], **bad_extra), CASES[:1]).status == "protocol_error"

    legacy_err = ExecutionResult(status="ok", stdout='{"status":"runtime_error","exception":"ValueError"}')
    v_legacy = judge(legacy_err, CASES)
    assert (v_legacy.status, v_legacy.case_id, v_legacy.detail) == ("runtime_error", None, "ValueError")

    indexed_err = ExecutionResult(
        status="ok", stdout='{"status":"runtime_error","exception":"IndexError","case_index":3}')
    v_idx = judge(indexed_err, CASES)
    assert (v_idx.status, v_idx.case_id, v_idx.detail) == ("runtime_error", "repeated_user", "IndexError")

    for bad_err in ['{"status":"runtime_error"}',
                    '{"status":"runtime_error","exception":123}',
                    '{"status":"runtime_error","exception":"IndexError","case_index":true}',
                    '{"status":"runtime_error","exception":"IndexError","case_index":-1}',
                    '{"status":"runtime_error","exception":"IndexError","case_index":99}']:
        assert judge(ExecutionResult(status="ok", stdout=bad_err), CASES).status == "protocol_error"

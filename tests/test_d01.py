import pytest
from hypothesis import given, settings, strategies as st
from pydantic import ValidationError

from evolab.benchmarks.d01 import load_cases, reference
from evolab.contracts import Case, digest


def latest_seen(events, window):
    latest = {}
    result = []
    for now, uid in events:
        latest[uid] = now
        result.append(sum(now - last < window for last in latest.values()))
    return result


def test_public_and_generated():
    task, cases = load_cases()
    assert task.seed == 20261218 and len(cases) == 133
    assert [c.expected for c in cases[:5]] == [(), (1,2,2), (1,1), (1,1,2), (1,2,1)]
    for c in cases:
        assert tuple(latest_seen(c.events, c.window)) == c.expected
    assert digest([c.model_dump() for c in cases]) == digest(
        [c.model_dump() for c in load_cases()[1]])


@settings(max_examples=120, derandomize=True)
@given(st.lists(st.tuples(st.integers(0, 20), st.integers(0, 8)), max_size=40),
       st.integers(1, 21))
def test_properties(events, width):
    ordered = sorted(events, key=lambda e: e[0])
    answer = reference(ordered, width)
    assert answer == latest_seen(ordered, width)
    assert len(answer) == len(events)
    if ordered:
        assert reference(ordered + ordered[-1:], width) == answer + answer[-1:]


@pytest.mark.parametrize("events,window,expected", [
    ([(1, 2), (0, 1)], 5, [1, 2]),
    ([(0, -1)], 5, [1]),
    ([(False, 1)], 5, [1]),
    ([(0, 1)], True, [1]),
    ([(0, 1)], 0, [1]),
    ([(0, 1)], 1, [True]),
    ([(0, 1)], 5, []),
])
def test_contract_rejects_invalid_cases(events, window, expected):
    with pytest.raises(ValidationError):
        Case(id="bad", events=events, window=window, expected=expected)

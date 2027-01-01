"""Acceptance calculations stay separate from the production controller."""
import runpy
from pathlib import Path
import pytest


@pytest.fixture
def audit():
    return runpy.run_path(str(Path("plans/generation/accept_pipeline.py")))


def test_reject_wrong_parent_or_broken_ast_binding(audit):
    with pytest.raises(ValueError):
        audit["validate_tree"]([{"id":"n1","parent_id":"n9"}],{})


@pytest.mark.parametrize("cal,ret,expected",[
    (1.2, [2,2,2], False),
    (1, [1,1,1], False),
    (1, [0.94,2,2], False),
    (1, [1.1,1.3,1.2], True),
])
def test_independent_thresholds(audit,cal,ret,expected):
    assert audit["allow"](calibrations=[[cal]*10]*3,ratios=[[x]*10 for x in ret],lower=1.03) is expected
    assert not audit["allow"](calibrations=[[cal]*10]*3,ratios=[[x]*10 for x in ret],lower=1)


def test_volatile_samples_do_not_win(audit):
    assert not audit["allow"](calibrations=[[1]*10]*3,ratios=[[1,4]*5]*3,lower=1.1)

"""Verification of CLI evidence must be offline, strict and path-bounded."""
import hashlib
import json
import runpy
from pathlib import Path

import pytest


def driver():
    return runpy.run_path(str(Path(__file__).parents[1]/"plans/generation/accept_functions.py"))


def test_invalid_index_does_not_load_any_candidates(tmp_path):
    verify=driver()["verify"]
    path=tmp_path/"index.json"
    path.write_text(json.dumps({"../not-a-report":"x"}))
    with pytest.raises(ValueError):
        verify(tmp_path,hashlib.sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError):
        verify(tmp_path,"0"*64)


@pytest.mark.parametrize("profile,inputs,answer",[
    ("runs", [0,-1,-1,0], [[0,1],[-1,2],[0,1]]),
    ("unique", [""," a","a",""], [""," a","a"]),
    ("intervals", [[2,5],[2,1],[6,7]], [[1,5],[6,7]]),
])
def test_independent_public_validation(profile,inputs,answer):
    check=driver()["check_example"]
    check(profile,inputs,answer)
    with pytest.raises(ValueError):
        check(profile,inputs,[])

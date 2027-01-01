"""Sanity-check the external acceptance driver with locally authored input."""
from pathlib import Path
import runpy

import pytest

from evolab.generation import proposals


def driver():
    return runpy.run_path(str(Path(__file__).parents[1]/"plans/generation/accept_planning.py"))


def test_frozen_planning_replays_are_tied_to_the_actual_request():
    script = driver()
    assert len(script["PLANS"]) == 9
    for name, (text, file) in script["PLANS"].items():
        data = proposals.Planner(replay=file).plan(text, [], None)
        assert data["task"] in {"rank_customers", "collapse_runs", "unknown"}
        assert (data["task"] == "unknown") == name.startswith("U")


def test_independent_driver_rejects_shifted_answers_and_duplicate_labels():
    script = driver()
    validate = script["validate_cases"]
    with pytest.raises(ValueError):
        validate({"version":1, "cases":[{"id":"A01"}]*18, "faults":[]})
    with pytest.raises(ValueError):
        validate({"version":2, "cases":[], "faults":[]})


def test_independent_draft_digest_rejects_mutation():
    script = driver()
    data = {"revision":1, "fields":{"k":2}}
    data["plan_sha256"] = script["digest"](data)
    script["validate_binding"](data)
    data["fields"]["k"] = 3
    with pytest.raises(ValueError):
        script["validate_binding"](data)

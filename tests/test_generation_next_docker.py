"""V1.5b: actual sealed execution of generated and reviewed functions."""
import os

import pytest

from test_generation_next import (EMPTY, EVENTS, GLOBAL, GOOD, NET, RANK, command,
                                  read, replay, save)

pytestmark = [pytest.mark.docker, pytest.mark.skipif(
    os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="requires local Docker")]


@pytest.mark.parametrize("task,text,source", [
    ("collapse_runs", EVENTS, GOOD), ("rank_customers", NET, RANK),
])
def test_replay_both_families(tmp_path, task, text, source):
    path = replay(tmp_path/"replay.json", source, task=task)
    gen = tmp_path/"generated"
    report = command(gen, "generate", "--replay", path, text=text)
    assert report["status"] == "verified" and report["candidate"]["origin"] == "replay"
    assert report["provider"]["requests"] == 0 and report["provider"]["replays"] == 1
    assert report["holdout"]["passed"] == 128
    assert (gen/"solution.py").read_bytes() == source.encode()
    again = command(tmp_path/"again", "generate", "--recheck", str(gen), text=None)
    assert again["status"] == "verified" and again["candidate"]["sha256"] == report["candidate"]["sha256"]


@pytest.mark.parametrize("data", [
    dict(task="collapse_runs", examples=[dict(events=[-4, -4, 3, -4], expected=[-4, 3, -4])]),
    dict(task="rank_customers", k=7, metric="paid", examples=[
        dict(orders=[[4, -30, "refund"], [5, 0, "paid"]], customers=[5, 4], expected=[4, 5])]),
])
def test_custom_examples_are_rechecked(tmp_path, data):
    out = tmp_path/"gen"
    report = command(out, "generate", "--spec", save(tmp_path/"spec.json", data), text=None)
    expected = data["examples"][0]["expected"]
    assert report["public"][-1]["actual"] == expected
    assert report["candidate"]["origin"] == "rule_codegen"
    assert report["properties"]["passed"] == report["properties"]["total"]
    again = command(tmp_path/"recheck", "generate", "--recheck", str(out), text=None)
    assert again["public"] == report["public"]


@pytest.mark.parametrize("text,source,kind", [
    (EVENTS, GLOBAL, "non_adjacent"),
    (NET, RANK.replace("+= amount", "+= abs(amount)"), "refund"),
    (NET, RANK.replace("(-totals[c], c)", "-totals[c]"), "tie_break"),
])
def test_read_only_review_and_targeted_offline_repair(tmp_path, text, source, kind):
    review = tmp_path/"review"
    checked = command(review, "review", source=source, text=text, code=1)
    assert not list(review.rglob("*.py"))
    finding = checked["findings"][0]
    assert finding["basis"] == "observed" and finding["rule"] == kind and finding["line"] > 0
    minimal = finding["example"]
    assert minimal["expected"] != minimal["actual"] and finding["minimal"]
    if text == EVENTS:
        assert len(minimal["events"]) == 3 and minimal["events"][0] == minimal["events"][-1]
    run = tmp_path/"repair"
    fixed = command(run, "repair", source=source, text=text)
    assert fixed["status"] == "verified" and fixed["stop"] == "verified"
    assert len(fixed["attempts"]) == 2 and fixed["provider"]["requests"] == 0
    assert fixed["attempts"][0]["status"] == "wrong_answer"
    assert fixed["attempts"][1]["parent"] == fixed["attempts"][0]["sha256"]
    assert (run/"changes.diff").is_file() and (run/"solution.py").read_bytes() != source.encode()
    assert sum(e["phase"] == "holdout" for e in fixed["executions"]) == 1


@pytest.mark.parametrize("source,proposals,stop,attempts,code", [
    (GOOD, [], "already_correct", 1, 0),
    (GLOBAL, [GOOD], "verified", 2, 0),
    (GLOBAL, [GLOBAL + "\n", GOOD], "duplicate", 1, 1),
    (GLOBAL, [EMPTY, GOOD], "regression", 2, 1),
    (GLOBAL, [GLOBAL.replace("events))", "events.copy()))"), GOOD], "no_progress", 2, 1),
    (GLOBAL, [{"source": GOOD, "tests": []}], "invalid_response", 1, 2),
    (GLOBAL, ["import math\n" + GOOD], "invalid_source", 2, 1),
    (GLOBAL, [], "replay_miss", 1, 2),
    (EMPTY, [GLOBAL, GOOD], "verified", 3, 0),
    (EMPTY, [GLOBAL, GOOD.replace("    return", "    if events == [3, 4, 3]: return []\n    return")
             .replace("[3, 4, 3]", "[4, 4, 1, 4, 4]"), GOOD], "budget_exhausted", 3, 1),
])
def test_repair_limits(tmp_path, source, proposals, stop, attempts, code):
    path = replay(tmp_path/"proposals.json", *proposals)
    result = command(tmp_path/"repair", "repair", "--replay", path, source=source, code=code)
    assert result["stop"] == stop and len(result["attempts"]) == attempts
    assert result["deliverable"] is (code == 0)
    assert result["provider"]["replays"] <= 2
    assert sum(e["phase"] == "holdout" for e in result["executions"]) == int(code == 0)
    if stop == "regression":
        assert result["regressions"] and all(a["findings"] for a in result["attempts"])
    assert result["provider"]["requests"] == 0


def test_real_holdout_failure_stops_feedback(tmp_path):
    trick = GOOD.replace("    return", "    if len(events) > 64: return []\n    return")
    path = replay(tmp_path/"proposals.json", GOOD)
    result = command(tmp_path/"sealed", "repair", "--replay", path, source=trick, code=1)
    assert result["stop"] == "holdout_failed" and result["provider"]["replays"] == 0
    assert not result["findings"] and "counterexample" not in result
    assert result["holdout"]["status"] == "wrong_answer"

"""Validate only public, developer-authored draft examples and allocation."""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import runpy

from evolab.benchmarks.tasks import TASKS

DRAFT = Path(__file__).resolve().parents[1]/"plans/e19"


def test_public_contracts():
    plan = runpy.run_path(str(DRAFT/"plan.py"))["plan"]()
    functions = runpy.run_path(str(DRAFT/"baselines.py"))
    assert not plan["execution_enabled"] and not plan["frozen"]
    assert plan["model"] is plan["total_spend_limit"] is None
    for t in plan["tasks"]:
        assert t["id"] not in TASKS and len(set(t["profiles"])) == 4
        assert len(t["examples"]) >= 2 and t["source"].startswith("def "+t["entry"]+"(")
        for example in t["examples"]:
            args = deepcopy(example["args"])
            # Only trusted hand-written public baselines, never a search response.
            actual = functions[t["entry"]](*args)
            assert actual == example["expected"] and args == example["args"]
            assert type(actual) is list and all(type(x) is int for x in actual)


def test_balanced_draft():
    plan = runpy.run_path(str(DRAFT/"plan.py"))["plan"]()
    rows = plan["schedule"]
    assert plan["planned"] == len(rows) == 54 and plan["completed"] == plan["started"] == 0
    assert all(r["status"] == "not_started" and r["result"] is None for r in rows)
    assert len({(r["task"],r["strategy"],r["repeat"]) for r in rows}) == 54
    assert Counter(r["strategy"] for r in rows) == {"A":18,"B":18,"C":18}
    assert plan["upper"] == dict(requests=378,proposals=234,tokens=2160000,seconds=32400)
    assert plan["strategies"]["B"]["limits"] == plan["strategies"]["C"]["limits"]
    for t in plan["tasks"]:
        turns = [r["strategy"] for r in rows if r["task"] == t["id"]]
        assert all(set(turns[i::3]) == set("ABC") for i in range(3))
    for i in range(0,54,18):
        assert len({tuple(r["strategy"] for r in rows[j:j+3]) for j in range(i,i+18,3)}) == 6

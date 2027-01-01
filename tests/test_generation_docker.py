"""Real, opt-in isolation checks. Handwritten mutants never run on the host."""
import json
import os

import pytest

from evolab import cli
from test_generation import NET, REQUESTS, read

pytestmark = [pytest.mark.docker, pytest.mark.skipif(
    os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="explicit Docker integration run required")]


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    root = tmp_path_factory.mktemp("generation")
    for idx, (text, _, _, _) in enumerate(REQUESTS):
        assert cli.main(["generate", "--requirement", text, "--out", str(root / str(idx))]) == 0
    return root


def test_public_24_differential_and_k_prefix(runs):
    reports = []
    for i, (_, metric, k, expected) in enumerate(REQUESTS):
        folder = runs / str(i)
        report = read(folder)
        reports.append(report)
        spec = read(folder, "spec.json")
        assert (spec["metric"], spec["k"], spec["origin"]) == (metric, k, "rule_codegen")
        assert report["deliverable"] and report["status"] == "verified"
        assert [row["actual"] for row in report["public"]] == expected
        assert [row["expected"] for row in read(folder, "tests.json")] == expected
        assert report["holdout"]["passed"] == 128 and report["properties"]["passed"] == 18
        assert len(report["executions"]) == 2 and all(r["cleanup_verified"] for r in report["executions"])
        assert report["recheck"] in (folder / "report.md").read_text(encoding="utf-8")
    assert reports[0]["spec_sha256"] == reports[3]["spec_sha256"]
    assert len({report["spec_sha256"] for report in reports}) == 3
    for small, big in zip(reports[0]["public"], reports[2]["public"], strict=True):
        assert big["actual"][:2] == small["actual"]


MUTANT = """def rank_customers(orders, customers):
    totals = dict.fromkeys(customers, 0)
    for customer, amount, status in orders:
        if customer in totals and status != 'cancelled':
            totals[customer] += amount
    return sorted(totals, key=lambda c: (-totals[c], c))[:2]
"""


@pytest.mark.parametrize("old,new,status,case_id", [
    (" and status != 'cancelled'", "", "wrong_answer", "A"),
    ("+= amount", "+= abs(amount)", "wrong_answer", "A"),
    ("[c], c)", "[c], -c)", "wrong_answer", "B"),
    ("    totals =", "    customers.sort()\n    totals =", "input_mutated", "A"),
    ("    totals =", "    orders.reverse()\n    totals =", "input_mutated", "A"),
    ("    totals =", "    return [True, 3]\n    totals =", "invalid_type", "A"),
])
def test_reject_mutant(runs, tmp_path, old, new, status, case_id):
    copy = tmp_path / "copy"
    copy.mkdir()
    for name in ("spec.json", "tests.json"):
        (copy / name).write_bytes((runs / "0" / name).read_bytes())
    (copy / "solution.py").write_text(MUTANT.replace(old, new), encoding="utf-8")
    out = tmp_path / "rejected"
    assert cli.main(["generate", "--recheck", str(copy), "--out", str(out)]) == 1
    report = read(out)
    assert report["status"] == status and not report["deliverable"]
    assert report["candidate"]["origin"] == "local_candidate"
    assert report["counterexample"]["id"] == case_id
    assert "actual" in report["counterexample"] and "expected" in report["counterexample"]
    assert report["holdout"]["status"] == "not_started" and len(report["executions"]) == 1


def test_recheck_unchanged_cannot_trust_edited_tests(runs, tmp_path):
    folder = runs / "0"
    out = tmp_path / "rerun"
    assert cli.main(["generate", "--recheck", str(folder), "--out", str(out)]) == 0
    assert read(out)["candidate"]["sha256"] == read(folder)["candidate"]["sha256"]
    data = read(out, "tests.json")
    data[0]["expected"] = [True, 3]
    (out / "tests.json").write_text(json.dumps(data), encoding="utf-8")
    assert cli.main(["generate", "--recheck", str(out), "--out", str(tmp_path / "bad")]) == 2

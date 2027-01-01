"""Black-box acceptance against a separately supplied, hand-labelled JSON file.

Run from the checkout using its installed Python environment. This program
never imports a solution or uses the application's oracle.
"""
import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

# Independent handwritten negative controls. Each edit changes a single rule.
CONTROL = """def rank_customers(orders, customers):
    scores = dict.fromkeys(customers, 0)
    for owner, money, state in orders:
        if state == 'cancelled':
            continue
        if owner in scores:
            scores[owner] += money
    return sorted(scores, key=lambda c: (-scores[c], c))[:2]
"""
MUTANTS = [
    ("cancel", "state == 'cancelled'", "False", "wrong_answer", "A"),
    ("refund", "+= money", "+= abs(money)", "wrong_answer", "A"),
    ("tie", "[c], c)", "[c], -c)", "wrong_answer", "B"),
    ("mutation", "    scores =", "    customers.sort()\n    scores =", "input_mutated", "A"),
]


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def run(out, *args, expected_exit=0, env=None):
    result = subprocess.run([sys.executable, "-m", "evolab", "generate", *args, "--out", out],
                            env=env, timeout=180, check=False)
    assert result.returncode == expected_exit, out
    report = read(out / "report.json")
    assert report["deliverable"] is (expected_exit == 0)
    assert report["status"] in (out / "report.md").read_text(encoding="utf-8")
    return report


def check_execution(report, count):
    assert report["environment"]["status"] == "ready"
    assert report["environment"]["probe_cleanup_verified"] is True
    assert len(report["executions"]) == count
    assert all(row["cleanup_verified"] and row["transport"] == "ok" for row in report["executions"])


def check_public(out, request, examples, report):
    check_execution(report, 2)
    spec = read(out / "spec.json")
    assert report["static"]["passed"] and spec["origin"] == "rule_codegen"
    assert report["candidate"]["parent"] is None and report["candidate"]["attempt"] == 1
    assert report["candidate"]["sha256"] == sha256((out / "solution.py").read_bytes()).hexdigest()
    assert (spec["metric"], spec["k"]) == (request["metric"], request["k"])
    assert report["properties"]["passed"] == 18 and report["holdout"]["passed"] == 128
    rows = []
    for sample, test, result in zip(examples, read(out / "tests.json"), report["public"], strict=True):
        assert all(sample[key] == test[key] for key in ("id", "orders", "customers"))
        assert sample["id"] == result["id"] and result["mutated"] is False
        expected = sample["expected"][request["id"]]
        assert result["status"] == "passed"
        for value in (test["expected"], result["expected"], result["actual"]):
            assert value == expected and all(type(item) is int for item in value)
        rows.append([request["id"], sample["id"], spec["metric"], spec["k"],
                     json.dumps(expected), json.dumps(result["actual"]), result["status"]])
    return rows


def negative_controls(root):
    results = {}
    for label, old, new, status, case in MUTANTS:
        src = root / "controls" / label
        src.mkdir(parents=True)
        for name in ("spec.json", "tests.json"):
            shutil.copyfile(root / "N2" / name, src / name)
        (src / "solution.py").write_text(CONTROL.replace(old, new), encoding="utf-8", newline="\n")
        report = run(root / "rejected" / label, "--recheck", src, expected_exit=1)
        check_execution(report, 1)
        example = report["counterexample"]
        assert report["status"] == status and example["id"] == case
        assert report["holdout"]["status"] == "not_started"
        results[label] = {key: example[key] for key in ("id", "status", "expected", "actual", "mutated")}
    return results


def main():
    if not __debug__:
        raise SystemExit("acceptance requires enabled assertions")
    parser = argparse.ArgumentParser()
    parser.add_argument("samples", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    root = args.out
    samples = read(args.samples)
    requests = {item["id"]: item for item in samples["requests"]}
    assert set(requests) == {"N2", "P2", "N4", "N2b", "Q1", "Q2", "Q3", "Q4", "Q5"}
    assert [c["id"] for c in samples["examples"]] == list("ABCDEF")
    root.mkdir(parents=True)
    statuses, sources, specs, rows = {}, {}, {}, []
    for key, request in requests.items():
        ready = request["status"] == "ready"
        out = root / key
        report = run(out, "--requirement", request["text"], expected_exit=0 if ready else 2)
        statuses[key] = report["status"]
        if ready:
            assert report["status"] == "verified"
            rows.extend(check_public(out, request, samples["examples"], report))
            specs[key] = report["spec_sha256"]
            sources[key] = report["candidate"]["sha256"]
        else:
            assert {p.name for p in out.iterdir()} == {"report.json", "report.md"}
            assert report["status"] == request["status"] and report["questions"]
            for field in ("missing", "conflict", "invalid"):
                assert report[field] == request.get(field, [])
    for hashes in (specs, sources):
        assert hashes["N2"] == hashes["N2b"] and len(set(hashes.values())) == 3
    assert len(rows) == 24
    with (root / "public.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["request", "case", "metric", "k", "expected", "actual", "status"])
        writer.writerows(rows)

    controls = negative_controls(root)
    # Disable only this child's endpoint. The local-only guard must stop before connection.
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP") if k in os.environ}
    env.update(DOCKER_HOST="disabled", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    blocked = run(root / "unavailable", "--requirement", requests["N2"]["text"], expected_exit=2, env=env)
    assert blocked["status"] == "runner_unavailable" and not blocked["executions"]
    assert blocked["static"]["passed"] and blocked["candidate"]["sha256"] == sources["N2"]
    retry = run(root / "recheck", "--recheck", root / "N2")
    check_execution(retry, 2)
    assert retry["candidate"]["sha256"] == sources["N2"]
    summary = dict(requests=statuses, spec_sha256=specs, candidate_sha256=sources,
                   public_passed=len(rows), properties_per_request=18, holdout_per_request=128,
                   controls=controls, disabled_endpoint=blocked["status"], recheck=retry["status"])
    (root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"Passed. See {root / 'summary.json'} and {root / 'public.csv'}")


if __name__ == "__main__":
    main()

"""Offline V1.5b acceptance through installed CLI subprocesses and file evidence only."""
import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVENTS = "我有一串事件编号，连续重复的只保留第一个，其他位置再次出现的要保留"
ORDERS = "排除取消订单，按净消费额取前 2 名，同额按客户编号升序。"
HAND_CHECKED = [[4, 1, 4], [], [-1], [-3, 0, -3, 2], [2], [0, 1, 0, 1],
                [2**40, -(2**40)], [4, 1, 4]]
RANKED = [[1, 3], [2, 5], [3, 2], [4, 7], [], [8, 5]]


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    if not __debug__:
        raise SystemExit("assertions required")
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    root = parser.parse_args().out
    root.mkdir(parents=True)
    summary, containers = {}, set()

    def run(label, mode, *extra, requirement=EVENTS, code=0, source=None):
        out = root / label
        args = [sys.executable, "-m", "evolab", mode, "--out", out, *extra]
        if requirement:
            args.extend(["--requirement", requirement])
        if source:
            original = source.read_bytes()
            args.extend(["--source", source])
        proc = subprocess.run(args, timeout=180, check=False)
        assert proc.returncode == code, label
        if source:
            assert original == source.read_bytes()
        if mode == "review":
            assert not list(out.rglob("*.py"))
        data = read(out / "report.json")
        assert data["status"] in (out / "report.md").read_text(encoding="utf-8")
        assert data["deliverable"] is (mode != "review" and code == 0)
        assert data.get("provider", {}).get("requests", 0) == 0
        for row in data.get("executions", []):
            assert row["container"] not in containers and row["cleanup_verified"]
            containers.add(row["container"])
        if code == 0:
            assert data["holdout"]["passed"] == 128 and data["status"] == "verified"
            assert data["properties"]["total"] == data["properties"]["passed"]
            assert all(row["status"] == "passed" and not row["mutated"] for row in data["public"])
            assert sum(r["phase"] == "holdout" for r in data["executions"]) == 1
            if mode != "review":
                assert data["candidate"]["sha256"] == hashlib.sha256((out / "solution.py").read_bytes()).hexdigest()
        summary[label] = {"status": data["status"], "stop": data.get("stop"),
                          "origin": data.get("candidate", {}).get("origin"),
                          "replays": data.get("provider", {}).get("replays", 0),
                          "repairs": data.get("repair_rounds"), "report": f"{label}/report.md"}
        return data

    for task, requirement, answers in [("collapse_runs", EVENTS, HAND_CHECKED),
                                       ("rank_customers", ORDERS, RANKED)]:
        path = HERE / f"{task}.replay.json"
        for label, flags in [("rule_codegen", []), ("replay", ["--replay", path])]:
            data = run(f"{task}-{label}", "generate", *flags, requirement=requirement)
            assert data["candidate"]["origin"] == label
            assert data["provider"]["replays"] == int(label == "replay")
            assert [row["actual"] for row in data["public"]] == answers
    spec = HERE / "events.json"
    custom = run("imported", "generate", "--spec", spec, requirement=None)
    assert [row["actual"] for row in custom["public"][-2:]] == [[-3, 9, -3], [0, -1, 2, 0]]
    repeat = run("recheck", "generate", "--recheck", root / "imported", requirement=None)
    assert custom["public"] == repeat["public"]
    assert run("ambiguous", "generate", requirement="事件编号去重", code=2)["status"] == "needs_clarification"
    assert run("unsupported", "generate", requirement="相邻去重并排序", code=2)["status"] == "unsupported"
    draft = root / "draft.json"
    draft.write_text(json.dumps(dict(read(spec), example_origin="model")), encoding="utf-8")
    assert run("draft", "generate", "--spec", draft, requirement=None, code=2)["status"] == "draft"
    assert run("no-model", "generate", "--local-model", root/"absent.gguf",
               code=2)["status"] == "model_unavailable"

    rank = read(HERE / "rank_customers.replay.json")["responses"][0]["source"]
    fixtures = {"non_adjacent": (HERE / "global_dedup.txt").read_text(encoding="utf-8"),
                "tie_break": rank.replace("(-totals[owner], owner)", "-totals[owner]"),
                "refund": rank.replace("+= cents", "+= abs(cents)")}
    for kind, text in fixtures.items():
        file = root / f"{kind}.txt"
        file.write_text(text, encoding="utf-8")
        requirement = EVENTS if kind == "non_adjacent" else ORDERS
        review = run(f"review-{kind}", "review", source=file, requirement=requirement, code=1)
        finding, = review["findings"]
        assert finding["rule"] == kind and finding["minimal"] and finding["basis"] == "observed"
        fixed = run(f"repair-{kind}", "repair", source=file, requirement=requirement)
        assert fixed["stop"] == "verified" and fixed["repair_rounds"] == 1
        assert fixed["attempts"][0]["sha256"] == review["candidate"]["sha256"]
        assert fixed["attempts"][1]["origin"] == "rule_repair"
    src = root / "non_adjacent.txt"
    output = root / "repair-non_adjacent"
    after = run("review-after-fix", "review", "--spec", output / "spec.json",
                source=output / "solution.py", requirement=None)
    assert after["findings"] == [] and not after["deliverable"]
    repeated = run("recheck-after-fix", "generate", "--recheck", output, requirement=None)
    assert repeated["properties"] == after["properties"]
    repaired = run("repair-replay", "repair", "--replay", HERE / "collapse_runs.replay.json", source=src)
    assert repaired["provider"]["replays"] == 1
    assert run("correct", "repair", source=root/"repair-replay"/"solution.py")["stop"] == "already_correct"
    for label, candidate, stop in [
        ("duplicate", {"source": fixtures["non_adjacent"]}, "duplicate"),
        ("regression", {"source": "def collapse_runs(events): return []"}, "regression"),
        ("tamper", {"source": fixtures["non_adjacent"], "tests": []}, "invalid_response"),
    ]:
        recorded = root / f"{label}.json"
        recorded.write_text(json.dumps(dict(version=1, task="collapse_runs", responses=[candidate])),
                            encoding="utf-8")
        response = run(label, "repair", "--replay", recorded, source=src, code=2 if label == "tamper" else 1)
        assert response["stop"] == stop and response["holdout"]["status"] == "not_started"

    correct = read(HERE / "collapse_runs.replay.json")["responses"][0]["source"]
    partial = correct.replace("    return", "    if events == [4, 4, 1, 4, 4]: return []\n    return")
    empty = root / "empty.txt"
    empty.write_text("def collapse_runs(events): return []", encoding="utf-8")
    for label, versions, stop, code in [
        ("two-rounds", [fixtures["non_adjacent"], correct], "verified", 0),
        ("exhausted", [fixtures["non_adjacent"], partial, correct], "budget_exhausted", 1),
    ]:
        path = root / f"{label}.json"
        path.write_text(json.dumps(dict(version=1, task="collapse_runs",
                                        responses=[{"source": v} for v in versions])), encoding="utf-8")
        data = run(label, "repair", "--replay", path, source=empty, code=code)
        assert data["stop"] == stop and data["repair_rounds"] == data["provider"]["replays"] == 2
    long_error = root / "long-error.txt"
    long_error.write_text(correct.replace("    return", "    if len(events) > 64: return []\n    return"),
                          encoding="utf-8")
    sealed = run("private-failure", "repair", "--replay", HERE / "collapse_runs.replay.json",
                 source=long_error, code=1)
    assert sealed["stop"] == "holdout_failed" and sealed["provider"]["replays"] == 0
    assert not sealed["findings"] and "counterexample" not in sealed
    report = dict(checks=summary, cleaned_containers=len(containers),
                  model_requests=0, real_inference="pending")
    (root / "summary.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{len(summary)} checks passed, {len(containers)} execution containers cleaned.")


if __name__ == "__main__":
    main()

"""Independent offline acceptance. Invoke the installed CLI, never import candidate code."""
import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVENTS = "请把连续相同的事件只保留一个，非相邻重复要保留。"
RANK = "排除取消订单，按净消费额取前 2 名，同额按客户编号升序。"
ANSWERS = {
    "rank_customers": [[1, 3], [2, 5], [3, 2], [4, 7], [], [8, 5]],
    "collapse_runs": [[4, 1, 4], [], [-1], [-3, 0, -3, 2], [2], [0, 1, 0, 1],
                      [2**40, -(2**40)], [4, 1, 4]],
}


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    path.write_bytes((json.dumps(data, indent=2, ensure_ascii=False)+"\n").encode())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cli(*args, code=0):
    result = subprocess.run([sys.executable, "-m", "evolab", *args], timeout=480, check=False,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert result.returncode == code, (args[0], code, result.returncode, result.stderr.decode()[-240:])
    return result.stdout.decode()


def main():
    if not __debug__:
        raise SystemExit("requires assertions")
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    root = parser.parse_args().out
    root.mkdir(parents=True)
    containers = set()
    checks = {}

    def collect(folder):
        report = read(folder/"report.json")
        assert "holdout-0" not in str(report)
        provider = report["provider"]
        assert provider["requests"] == 0 and provider["model_version"] is None
        assert provider["origin"] in {"replay", "local_candidate", "local_model"}
        for row in report.get("executions", []):
            assert row["container"] and row["container"] not in containers
            assert row["cleanup_verified"] is True and row["transport"] == "ok" and row["returncode"] == 0
            containers.add(row["container"])
        if report["status"] == "verified":
            assert sum(r["phase"] == "holdout" for r in report["executions"]) == 1
            assert report["holdout"] == dict(passed=128, status="passed", total=128)
            assert [r["actual"] for r in report["public"]] == ANSWERS[report["task"]]
            assert all(r["status"] == "passed" and not r["mutated"] for r in report["public"])
            assert report["deliverable"] is (report["command"] != "review")
        else:
            assert not report["deliverable"]
        if report.get("attempts") and report["command"] != "review":
            previous = None
            for i, version in enumerate(report["attempts"]):
                assert version["parent"] == previous
                previous = sha(folder/f"v{i}.py")
                assert version["sha256"] == previous
            assert report["candidate"]["sha256"] == previous == sha(folder/"solution.py")
        checks[folder.relative_to(root).as_posix()] = dict(
            status=report["status"], stop=report.get("stop"), replays=provider["replays"],
            rounds=report.get("repair_rounds"), executions=len(report.get("executions", [])))
        return report

    def cycle(label, requirement, drafts, *, code=0, path=None):
        task = "rank_customers" if requirement == RANK else "collapse_runs"
        if path is None:
            path = root/f"{label}.json"
            save(path, dict(version=1, task=task, responses=[{"source": d} for d in drafts]))
        folder = root/label
        cli("generate", "--requirement", requirement, "--replay", path,
            "--auto-repair", "--out", folder, code=code)
        report = collect(folder)
        assert report["auto_repair"] and report["provider"]["origin"] == "replay"
        assert report["attempts"][0]["action"] == "generate"
        assert all(a["action"] == "repair" for a in report["attempts"][1:])
        assert len(report["attempts"]) <= 3
        for n, v in enumerate(report["attempts"]):
            assert (folder/f"v{n}.py").read_bytes() == drafts[n].encode()
            assert report["provider"]["calls"][n]["source_sha256"] == v["sha256"]
        return report

    good = read(HERE/"collapse_runs.replay.json")["responses"][0]["source"]
    rank = read(HERE/"rank_customers.replay.json")["responses"][0]["source"]
    empty = "def collapse_runs(events): return []\n"
    global_dedup = "def collapse_runs(events): return list(dict.fromkeys(events))\n"
    fixture = HERE/"cycle.replay.json"
    first = cycle("two-rounds", EVENTS, [row["source"] for row in read(fixture)["responses"]], path=fixture)
    assert first["repair_rounds"] == 2 and first["provider"]["replays"] == 3
    assert [a["status"] for a in first["attempts"]] == ["wrong_answer", "wrong_answer", "verified"]
    assert (root/"two-rounds"/"changes.diff").stat().st_size > 0
    orders = cycle("one-round", RANK, [rank.replace("+= cents", "+= abs(cents)"), rank])
    assert orders["repair_rounds"] == 1 and orders["attempts"][0]["findings"][0]["rule"] == "refund"
    cli("generate", "--recheck", root/"two-rounds", "--out", root/"recheck")
    assert collect(root/"recheck")["candidate"]["sha256"] == first["candidate"]["sha256"]
    sealed = good.replace("    return", "    if len(events) > 64: return []\n    return")
    refused = cycle("sealed", EVENTS, [sealed, good], code=1)
    assert refused["stop"] == "holdout_failed" and refused["provider"]["replays"] == 1
    assert not refused["findings"] and "counterexample" not in refused
    regression = cycle("regression", EVENTS, [global_dedup, empty, good], code=1)
    assert regression["stop"] == "regression" and regression["provider"]["replays"] == 2
    assert not any(e["phase"] == "holdout" for e in regression["executions"])
    invalid = cycle("static", EVENTS, ["import os", good], code=1)
    assert invalid["stop"] == "invalid_source" and invalid["executions"] == []
    conflict = root/"conflict.json"
    conflict.write_bytes(b'{"task":"rank_customers","task":"collapse_runs"}')
    cli("generate", "--spec", conflict, "--auto-repair", "--out", root/"ambiguous", code=2)
    assert read(root/"ambiguous"/"report.json")["status"] == "invalid_spec"

    out = root/"study"
    result = cli("generation-study", "--replay-dir", HERE, "--out", out)
    bound = sha(out/"index.json")
    assert bound in result
    summary = read(out/"summary.json")
    assert summary["mode"] == "replay" and summary["requests"] == 0 and summary["replays"] == 6
    assert summary["status"] == "passed" and summary["containers"] == 20
    assert summary["first_pass"] == summary["final_pass"] == {"passed": 2, "total": 2}
    assert summary["generated_repair"] == {"passed": 0, "total": 0}
    assert summary["seeded_repair"] == {"passed": 4, "total": 4}
    assert summary["review"] == dict(incremental=1, detected=4, incorrect=4, correct=2, false_rejects=0)
    jobs = {"generate-rank", "generate-events", "refund", "tie", "repeat-query", "global-dedup",
            "correct-rank", "correct-events"}
    assert {r["name"] for r in summary["cases"]} == jobs
    for job in sorted(jobs):
        report = collect(out/job)
        assert report["status"] == "verified"
        draft = report["attempts"][0]
        if job.startswith("correct-"):
            assert report["command"] == "review" and not list((out/job).glob("*.py"))
        elif job.startswith("generate-"):
            assert draft["status"] == "verified" and report["repair_rounds"] == 0
        else:
            assert draft["status"] == "wrong_answer" and report["repair_rounds"] == 1
            assert draft["holdout"]["status"] == "not_started" and draft["findings"][0]["basis"] == "observed"
            assert all(k.startswith("probe-") for k in draft["failed_cases"]) is (job == "repeat-query")
    index = read(out/"index.json")
    assert all(sha(out/name) == value for name, value in index.items())
    cli("generation-study", "--verify", out, "--expect", bound)
    cli("generation-study", "--verify", out, "--expect", "0"*64, code=2)
    assert bound == sha(out/"index.json")

    # A synthetic partial fix must never raise the first-pass numerator.
    mixed = root/"mixed"
    inputs = root/"mixed-inputs"
    inputs.mkdir()
    partial = good.replace("    return", "    if len(events) == 3: return list(dict.fromkeys(events))\n    return")
    save(inputs/"collapse_runs.replay.json", dict(version=1, task="collapse_runs",
                                                 responses=[{"source": partial}, {"source": good}]))
    save(inputs/"rank_customers.replay.json", read(HERE/"rank_customers.replay.json"))
    cli("generation-study", "--replay-dir", inputs, "--out", mixed)
    changed = read(mixed/"summary.json")
    assert changed["status"] == "passed" and changed["first_pass"] == {"passed": 1, "total": 2}
    assert changed["final_pass"] == {"passed": 2, "total": 2}
    assert changed["generated_repair"] == {"passed": 1, "total": 1}
    assert changed["seeded_repair"] == summary["seeded_repair"] and changed["containers"] == 22
    for job in sorted(jobs):
        record = collect(mixed/job)
        if job == "generate-events":
            assert record["attempts"][0]["status"] == "wrong_answer" and record["repair_rounds"] == 1
    mixed_bound = sha(mixed/"index.json")
    cli("generation-study", "--verify", mixed, "--expect", mixed_bound)

    blocked = root/"missing-model"
    cli("generation-study", "--local-model", root/"absent.gguf", "--out", blocked, code=2)
    data = read(blocked/"summary.json")
    assert data["blocked"] == 1 and data["not_started"] == 7 and not data["requests"]
    assert data["first_pass"]["total"] == data["containers"] == 0
    assert collect(blocked/"generate-rank")["status"] == "model_unavailable"
    cli("generation-study", "--verify", blocked)
    save(root/"summary.json", dict(checks=checks, cleaned_containers=len(containers), requests=0,
                                   study_index_sha256=bound, mixed_index_sha256=mixed_bound,
                                   real_inference="pending", status="passed"))
    print(f"passed: {len(checks)} reports, {len(containers)} cleaned containers, study {bound}")


if __name__ == "__main__":
    main()

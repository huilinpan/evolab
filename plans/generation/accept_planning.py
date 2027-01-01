"""V3.1 black-box acceptance. Only the CLI sees requirements and manually recorded proposals."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
PLANS = {
    "A04": ("设备报的是整数编号，每段连续相同的号只记头一个，隔开后再报还要记，保持原顺序。", HERE/"planning/events.json"),
    "A05": ("上传的整数序列中，挨着一样的只留一个。跳到别的数后再遇到它要留下，先后次序照旧。", HERE/"planning/sequence.json"),
    "A06": ("给我列出消费净额最高的两位顾客。取消单不算，退款要扣，金额相同就让编号小的排在前面。", HERE/"planning/net.json"),
    "A07": ("算客户已支付总额，撤销的单子不参与，退款也别从总额里减。取金额最大的三位，同金额按客户编号从小到大。", HERE/"planning/paid.json"),
    "A08": ("顾客按净额从高到低列前四位，扣掉退款、忽略已取消的单。钱数一样就先列客户编号小的。", HERE/"planning/top-four.json"),
    "Q04": ("撤销的订单不算，按扣掉退款后的净额取最高的五位客户。", HERE/"planning/tie.json"),
    "U02": ("合并连续重复的编号后，把结果发给全体客户并写进生产数据库。", HERE/"planning/external.json"),
    "U03": ("读我的 Excel 文件，清洗销售数据，再插入图表导出 PDF。", HERE/"planning/excel.json"),
    "U04": ("按每段连续编号分别输出编号和出现次数，例如输入 [7,7,2] 应得到 [[7,2],[2,1]]。", HERE/"planning/counts.json"),
}
EVENTS = HERE/"collapse_runs.replay.json"
RANK = HERE/"rank_customers.replay.json"
CYCLE = HERE/"cycle.replay.json"
ANSWERS = {
    "rank_customers": [[1, 3], [2, 5], [3, 2], [4, 7], [], [8, 5]],
    "collapse_runs": [[4, 1, 4], [], [-1], [-3, 0, -3, 2], [2], [0, 1, 0, 1],
                      [2**40, -(2**40)], [4, 1, 4]],
}


def read(path):
    return json.loads(path.read_bytes())


def save(path, obj):
    path.write_bytes((json.dumps(obj, ensure_ascii=False, indent=2)+"\n").encode())


def digest(obj):
    data = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode()).hexdigest()


def validate_binding(data):
    if digest({k:v for k,v in data.items() if k != "plan_sha256"}) != data["plan_sha256"]:
        raise ValueError("draft hash mismatch")


def validate_cases(data):
    expected_ids = {f"{prefix}{i:02}" for prefix,n in [("A",8),("Q",4),("U",4),("I",2)] for i in range(1,n+1)}
    if (data["version"] != 1 or len(data["cases"]) != 18 or len(data["faults"]) != 12
            or {row["id"] for row in data["cases"]} != expected_ids
            or {row["id"] for row in data["faults"]} != {f"F{i:02}" for i in range(1,13)}):
        raise ValueError("incomplete or duplicate labels")
    for row in data["cases"]:
        fixture = PLANS.get(row["id"])
        if bool(fixture) != (row["route"] == "planner_replay") or (fixture and row["requirement"] != fixture[0]):
            raise ValueError("planning input drift")


def freeze(root, cases):
    fixtures = root/"fixtures"
    fixtures.mkdir()
    for file in [EVENTS, RANK, CYCLE, *(v[1] for v in PLANS.values())]:
        (fixtures/file.name).write_bytes(file.read_bytes())
    save(fixtures/"cases.json", cases)
    for fault in cases["faults"]:
        name, base = fault["id"], fault["base"]
        if name in {"F04", "F06", "F07", "F08", "F10"}:
            continue
        record = read(fixtures/PLANS[base][1].name)
        response = record["response"]
        if name == "F01":
            record["response"] = '{"task":"unknown",' + json.dumps(response)[1:]
        elif name == "F02":
            response["tests"] = []
        elif name == "F03":
            record["request_sha256"] = "0"*64
        elif name == "F05":
            response["evidence"]["adjacent_only"] = "伪造的原文依据"
        elif name == "F09":
            response["budget"] = 999
        elif name == "F11":
            record["response"] = {"error":"timeout"}
        elif name == "F12":
            record["response"] = json.dumps(response)[:-3]
        save(fixtures/f"{name}.json", record)
    good = read(EVENTS)["responses"][0]["source"]
    bad = "def collapse_runs(events): return list(dict.fromkeys(events))\n"
    empty = "def collapse_runs(events): return []\n"
    sealed = good.replace("    return", "    if len(events) > 64: return []\n    return")
    for label, sources in [("static", ["import os", good]), ("duplicate", [bad, bad, good]),
                           ("regression", [bad, empty, good]), ("sealed", [sealed, good])]:
        save(fixtures/f"{label}.json", dict(version=1, task="collapse_runs",
                                            responses=[{"source":s} for s in sources]))
    hashes = {f.name:sha256(f.read_bytes()).hexdigest() for f in fixtures.iterdir()}
    save(root/"manifest.json", dict(version=1, fixtures=hashes, driver_sha256=sha256(Path(__file__).read_bytes()).hexdigest()))
    return fixtures, hashes


def cli(*args, code=0, offline=False):
    env = dict(os.environ)
    if offline:
        # Hide the docker executable from this child only. No engine state is changed.
        env["PATH"] = ""
    result = subprocess.run([sys.executable, "-m", "evolab", *args], capture_output=True,
                            env=env, timeout=180, check=False)
    if result.returncode != code:
        raise ValueError(f"expected {args[0]} exit {code}, got {result.returncode}")
    return (result.stdout + result.stderr).decode("utf-8")


def main():
    if not __debug__:
        raise SystemExit("assertions required")
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    cases, root = read(args.cases), args.out
    validate_cases(cases)
    root.mkdir(parents=True)
    fixtures, hashes = freeze(root, cases)
    observations, containers, drafts = {}, set(), {}
    sources = {r["id"]:r["requirement"] for r in cases["cases"]}

    def record(name, **fields):
        observations[name] = fields
        save(root/"observations.json", observations)
        print(name, fields["status"], flush=True)

    def plan(name, options, expected):
        folder = root/name
        cli("plan", *options, "--out", folder, code=0 if expected=="awaiting_confirmation" else 2)
        draft = read(folder/"plan.json")
        validate_binding(draft)
        stats = read(folder/"calls.json")
        assert draft["status"] == expected and draft["planning"] == stats
        assert stats["requests"] == 0 and draft["plan_sha256"] in (folder/"plan.md").read_text(encoding="utf8")
        assert {f.name for f in folder.iterdir()} == {"plan.json", "plan.md", "calls.json"}
        assert "holdout" not in str(draft) and "source" not in draft
        if expected != "awaiting_confirmation":
            assert draft["questions"] and not draft["spec"]
        drafts[name] = draft
        record(name, status=expected, origin=stats["origin"], planning_replays=stats["replays"],
               plan_sha256=draft["plan_sha256"], coding_calls=0, containers=0)
        return draft

    def reject(name, folder, token):
        extra = ["--confirm", token] if token is not None else []
        dest = root/("rejected-"+name)
        result = cli("generate", "--from-plan", folder, *extra, "--replay", fixtures/EVENTS.name,
                     "--out", dest, code=2)
        assert "confirmation_rejected" in result and not dest.exists()
        record(name, status="confirmation_rejected", coding_calls=0, containers=0)

    def tamper(name, base, key):
        folder = root/("modified-"+name)
        folder.mkdir()
        for leaf in ("plan.json", "calls.json", "plan.md"):
            (folder/leaf).write_bytes((root/base/leaf).read_bytes())
        data = read(folder/"plan.json")
        if key == "k":
            data["spec"]["k"] = 9
        else:
            data["examples"][0]["expected"] = []
        save(folder/"plan.json", data)
        reject(name, folder, drafts[base]["plan_sha256"])

    for row in sorted(cases["cases"], key=lambda r:r["id"]):
        label, want = row["id"], row["expected"]
        options = ["--requirement", sources[label]]
        if label in PLANS:
            options.extend(["--planner-replay", fixtures/PLANS[label][1].name])
        draft = plan(label, options, want["status"])
        assert draft["planning"]["replays"] == int(label in PLANS)
        if "fields" in want:
            assert digest(draft["fields"]) == digest(want["fields"]) and draft["task"] == want["task"]
            assert draft["examples"] and draft["assumptions"]
        else:
            assert set(want.get("ask_about",[])) <= set(draft["unresolved"])
            reject("block-"+label, root/label, draft["plan_sha256"])

    for fault in cases["faults"]:
        name, base = fault["id"], fault["base"]
        if name == "F06":
            tamper(name, base, "k")
        elif name in {"F07","F08"}:
            reject(name, root/base, None if name == "F07" else drafts["A04"]["plan_sha256"])
        else:
            flags = (["--planner-local-model", fixtures/"missing.gguf"] if name == "F04" else
                     ["--planner-replay", fixtures/(EVENTS.name if name == "F10" else name+".json")])
            plan(name, ["--requirement", sources[base], *flags], fault["expected_reason"])
        assert observations[name]["status"] == fault["expected_reason"]
        assert fault["coding_calls"] == fault["candidate_executions"] == 0

    tamper("changed-example", "A04", "example")
    revised = plan("revision", ["--revise", root/"Q01", "--answer", "相邻去重，非连续重复保留。"],
                   "awaiting_confirmation")
    assert revised["previous_sha256"] == drafts["Q01"]["plan_sha256"]
    reject("old-token", root/"revision", drafts["Q01"]["plan_sha256"])
    token = drafts["A04"]["plan_sha256"]
    cli("plan", "--verify", root/"A04", "--expect", token, offline=True)
    cli("plan", "--verify", root/"A04", "--expect", "0"*64, offline=True, code=2)
    record("external-binding", status="verified", coding_calls=0, containers=0)

    def run(label, base, source, stop, replays, code=0, recheck=False):
        folder = root/label
        draft = drafts[base]
        flags = (["--recheck",root/"cycle"] if recheck else
                 ["--from-plan",root/base,"--confirm",draft["plan_sha256"],"--auto-repair"])
        if source:
            flags.extend(["--replay",fixtures/source])
        cli("generate", *flags, "--out", folder, code=code, offline=label=="unavailable")
        data = read(folder/"report.json")
        stats = data["provider"]
        assert stats["requests"] == 0 and stats["replays"] == replays
        assert data.get("stop",data["status"]) == stop
        assert data["deliverable"] is (code == 0)
        if not recheck:
            ref = read(folder/"plan_ref.json")
            assert ref == data["plan_ref"] and ref["planning"] == draft["planning"]
            assert ref["plan_sha256"] == draft["plan_sha256"]
            assert ref["spec_sha256"] == data["spec_sha256"] == digest(draft["spec"])
            assert ref["examples_sha256"] == digest(read(folder/"tests.json")) == digest(draft["examples"])
            assert data["candidate"]["origin"] == ("replay" if source else "rule_codegen")
        for receipt in data["executions"]:
            assert receipt["cleanup_verified"] and receipt["transport"] == "ok" and receipt["returncode"] == 0
            assert receipt["container"] and receipt["container"] not in containers
            containers.add(receipt["container"])
        assert sum(r["phase"] == "holdout" for r in data["executions"]) == int(code==0 or label=="sealed")
        if code == 0:
            assert data["holdout"]["passed"] == data["holdout"]["total"] == 128
            assert [r["actual"] for r in data["public"]] == ANSWERS[data["task"]]
        if label in {"static","unavailable"}:
            assert not data["executions"]
        if label == "sealed":
            assert not data["findings"] and "counterexample" not in data
        assert data["candidate"]["sha256"] == sha256((folder/"solution.py").read_bytes()).hexdigest()
        record(label, status=stop, origin=stats["origin"], coding_replays=replays,
               containers=len(data["executions"]), repair_rounds=data.get("repair_rounds",0),
               report=f"{label}/report.json")

    run("unavailable", "A04", EVENTS.name, "runner_unavailable", 1, 2)
    run("rules-to-replay", "A01", RANK.name, "verified", 1)
    run("replay-to-rules", "A06", None, "verified", 0)
    run("cycle", "A04", CYCLE.name, "verified", 3)
    assert observations["cycle"]["repair_rounds"] == 2
    run("recheck", "A04", None, "verified", 0, recheck=True)
    run("clarified", "revision", None, "verified", 0)
    for label, stop, count in [("static","invalid_source",1), ("duplicate","duplicate",2),
                               ("regression","regression",2), ("sealed","holdout_failed",1)]:
        run(label, "A04", label+".json", stop, count, 1)
    assert all(sha256((fixtures/name).read_bytes()).hexdigest() == h for name,h in hashes.items())
    summary = dict(status="passed", requirements=len(cases["cases"]), injected=len(cases["faults"]),
                   checks=len(observations), cleaned_containers=len(containers),
                   planner_replays=sum(r.get("planning_replays",0) for r in observations.values()),
                   coder_replays=sum(r.get("coding_replays",0) for r in observations.values()),
                   real_requests=0, real_inference="deferred", observations_sha256=digest(observations))
    save(root/"summary.json", summary)
    print(summary)


if __name__ == "__main__":
    main()

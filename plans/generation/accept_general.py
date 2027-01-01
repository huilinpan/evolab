"""EV-P11 offline study. Freeze tasks and references, drive the installed CLI, replay receipts read-only."""
import argparse
from collections import Counter
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import subprocess
import sys

if __name__ == "__main__" and not __package__:
    from accept_functions import digest, files, read, require, save, sha
else:
    from plans.generation.accept_functions import digest, files, read, require, save, sha

HERE = Path(__file__).resolve().parent
DEVELOPMENT = ("runs", "unique", "intervals")
FAMILIES = ("aggregate", "sequence", "predicate", "text", "words")


def source_hash(source):
    return hashlib.sha256(source.encode()).hexdigest()


def recording(spec, responses, initial=None):
    rows = []
    for source in responses:
        rows.append(dict(operation="generate" if initial is None else "repair",
                         parent_sha256=None if initial is None else source_hash(initial),
                         response={"source":source}))
        initial = source
    return dict(version=3, spec_sha256=digest(spec), steps=rows)


def task(spec, family, variants, responses, *, initial=None, label="evaluation", name=None, stop="verified"):
    from evolab.generation.oracle_policy import freeze
    public, private, policy = freeze(spec)
    canonical = spec.model_dump()
    return dict(id=name or spec.entry, family=family, split="evaluation" if initial is None else "development",
                group=spec.reference, spec=canonical, variants=variants, label=label, initial=initial, stop=stop,
                replay=recording(canonical, responses, initial),
                policy_sha256=digest(policy), tests_sha256=digest([r.model_dump() for r in public]),
                private_sha256=digest([r.model_dump() for r in private]))


@lru_cache(maxsize=1)
def _catalog():
    from evolab.generation import general_profiles as profiles, function_spec
    rows = []
    for entry in read(HERE/"general.replays.json"):
        name = entry["id"]
        kind, result, requirement, assumptions = profiles.profile(name)
        family, _, _, expected, *_ = profiles.TASKS[name]
        spec = function_spec.parse(dict(version="python-function-v1", entry=name,
            parameters=[dict(name="x",type=kind)], result=result, requirement=requirement,
            assumptions=assumptions, reference=name, mutate_inputs=False,
            examples=[dict(inputs=dict(x=profiles.BASE[kind]),expected=expected)]))
        rows.append(task(spec, family, entry["variants"], entry["responses"]))
    return rows


def catalog():
    return deepcopy(_catalog())


def validate(tasks):
    require(len(tasks)==30 and Counter(t["family"] for t in tasks)=={k:6 for k in FAMILIES})
    claims, groups = set(), set()
    for t in tasks:
        name = t["id"]
        require(name.isidentifier() and name.isascii() and name not in DEVELOPMENT)
        require(name == t["spec"]["entry"] == t["group"] == t["spec"]["reference"])
        require(t["split"]=="evaluation" and t["group"] not in groups)
        groups.add(t["group"])
        require(t["variants"] and t["initial"] is None)
        for text in [t["spec"]["requirement"], *t["variants"]]:
            key = "".join(text.split()).casefold().strip("。？")
            require(key and key not in claims)
            claims.add(key)
    require(digest(tasks)==digest(_catalog()))


def controls():
    from evolab.generation.function_spec import load_spec
    rows = []
    for name in DEVELOPMENT:
        spec = load_spec(HERE/"functions"/(name+".json"))
        good = read(HERE/"functions"/(name+".replay.json"))["response"]["source"]
        if name == "runs":
            faults = [good.replace("+= 1","+= 2"),good.replace("in events:","in sorted(events):")]
        elif name == "unique":
            faults = [good.replace("list(","sorted("),good.replace("fromkeys(words)","fromkeys(w.lower() for w in words)")]
        else:
            faults = [good.replace("lo <=","lo <"),good.replace("sorted(pair)","pair")]

        def add(suffix, initial, label, stop, patch=good):
            rows.append(task(spec,name,[],[patch],initial=initial,label=label,name=name+"-"+suffix,stop=stop))

        require(len(set([good,*faults])) == 3)
        for i, bad in enumerate(faults,1):
            add("bug"+str(i),bad,"seeded","verified")
        add("control",good,"correct","already_correct")
        if name == "runs":
            add("sealed",good.replace("    groups = []","    if len(events)>10: return []\n    groups = []"),
                "gate","holdout_failed")
            add("parent",faults[0],"gate","replay_miss")
            rows[-1]["replay"]["steps"][0]["parent_sha256"]="0"*64
            add("regression","def count_runs(events): return []","gate","regression",
                "def count_runs(events): return [[0,0]]")
    return rows


def rates(rows):
    started = [r for r in rows if r["started"]]
    repaired = [r for r in started if r["rounds"]]
    def count(items, field):
        return dict(passed=sum(r[field]=="verified" for r in items), total=len(items))
    return dict(first_pass=count(started,"first"), generated_repair=count(repaired,"final"),
                final=count(started,"final"), not_started=len(rows)-len(started))


def run_cli(root, t):
    name = t["id"]
    folder = root/"inputs"/name
    args = ["--spec",folder/"spec.json","--replay",folder/"replay.json","--out",root/name]
    if t["split"]=="development":
        args = ["repair","--source",folder/"initial.py",*args]
    else:
        args = ["generate","--auto-repair",*args]
    process = subprocess.run([sys.executable,"-m","evolab",*args],capture_output=True,timeout=180)
    if process.returncode not in (0,1,2) or b"Traceback" in process.stderr or not (root/name/"report.json").is_file():
        raise ValueError(f"missing CLI report for {name}")
    result = read(root/name/"report.json")
    require((process.returncode==0)==(result["status"]=="verified"))
    print(name, result["status"], result.get("stop"), flush=True)


def inspect_task(root,t,containers):
    name = t["id"]
    require(name and all(c.isascii() and (c.isalnum() or c in "_-") for c in name))
    folder = root/name
    frozen = root/"inputs"/name
    report = read(folder/"report.json")
    manifest = read(folder/"function_manifest.json")
    tests = read(folder/"tests.json")
    spec_sha = digest(t["spec"])
    require(digest(read(frozen/"spec.json"))==digest(read(folder/"spec.json"))==spec_sha)
    require(report["spec_sha256"]==manifest["spec_sha256"]==spec_sha)
    require(report["acceptance_sha256"]==digest(manifest))
    require(digest(tests)==manifest["tests_sha256"]==t["tests_sha256"])
    require(manifest["private_sha256"]==t["private_sha256"] and manifest["private_count"]==128)
    require(digest(manifest["policy"])==t["policy_sha256"] and len(tests)>2)
    record = read(frozen/"replay.json")
    require(digest(record)==digest(t["replay"]) and record["spec_sha256"]==spec_sha)
    stats = report["provider"]
    require(stats["origin"]=="replay" and stats["requests"]==0)
    require(report["status"]=="verified" if t["label"]!="gate" else not report["deliverable"])
    require(report["stop"]==t["stop"] and report["deliverable"] is (report["status"]=="verified"))
    attempts = report["attempts"]
    require(1 <= len(attempts) <= 3 and report["repair_rounds"]==len(attempts)-1)
    generated = t["initial"] is None
    require(report["command"]==("generate" if generated else "repair"))
    if not generated:
        require(sha(frozen/"initial.py")==source_hash(t["initial"])==attempts[0]["sha256"])
    receipts = report["executions"]
    for event in receipts:
        require(event["container"] and event["container"] not in containers and event["cleanup_verified"] is True)
        require(event["transport"]=="ok" and event["returncode"]==0)
        containers.add(event["container"])
    parent = None
    phases = []
    for i,version in enumerate(attempts):
        vid = f"v{i}"
        require(version["id"]==vid and version["parent"]==parent and version["static"]["passed"])
        require(version["sha256"]==sha(folder/(vid+".py")))
        if generated or i:
            k = i if generated else i-1
            step = record["steps"][k]
            call = stats["calls"][k]
            require(step["operation"]==version["action"]==call["operation"])
            require(call["status"]=="proposed" and call["parent_sha256"]==parent==step["parent_sha256"])
            require(source_hash(step["response"]["source"])==call["source_sha256"]==version["sha256"])
        parent = version["sha256"]
        phases.append((vid,"development"))
        dev = version["development"]
        require(dev["total"]==len(tests) and dev["passed"]==len(tests)-len(version["failed_cases"]))
        if version["findings"]:
            finding, = version["findings"]
            case = finding["case"]
            require(finding["reproduced"] and finding["line_hint"]>=1 and case["id"] in version["failed_cases"])
            require(digest({k:case[k] for k in ("inputs","expected")})==digest(tests[case["id"]-1]))
            phases.append((vid,"reproduce"))
        if version["holdout"]["status"]!="not_started":
            require(i==len(attempts)-1 and dev["status"]=="passed" and dev["passed"]==len(tests))
            phases.append((vid,"holdout"))
    require(phases==[(e["version"],e["phase"]) for e in receipts])
    require(parent==sha(folder/"solution.py")==report["candidate"]["sha256"])
    require(report["status"]==attempts[-1]["status"] and report["environment"]["probe_cleanup_verified"])
    if report["deliverable"]:
        require(report["holdout"]==attempts[-1]["holdout"]==dict(total=128,passed=128,status="passed"))
    if t["label"]=="seeded" or report["repair_rounds"]:
        require(attempts[0]["findings"] and report["repair_rounds"]>0)
    if t["label"]=="correct":
        require(not stats["calls"] and not report["findings"])
    if t["stop"]=="holdout_failed":
        require(not stats["calls"] and not report["findings"] and "counterexample" not in report)
        require(report["holdout"]["status"]=="wrong_answer")
    if t["stop"]=="regression":
        require(report["regressions"] and len(attempts)==2)
    if t["stop"]=="replay_miss":
        require(len(attempts)==1 and stats["calls"][-1]["status"]=="replay_miss")
    require(stats["replays"]==len(attempts)-int(not generated))
    if stats["replays"]:
        require(stats["recording_sha256"]==digest(record))
    return dict(id=name, group=t["group"], family=t["family"], label=t["label"], split=t["split"],
                started=True, first=attempts[0]["status"], final=report["status"], stop=report["stop"],
                rounds=report["repair_rounds"], detected=bool(attempts[0]["findings"]),
                elapsed_ms=report["elapsed_ms"], replays=stats["replays"], report=name+"/report.json")


def summarize(root):
    frozen = read(root/"manifest.json")
    require(frozen["inputs"]==files(root/"inputs"))
    tasks = frozen["tasks"]
    require(len(tasks)==42 and len({t["id"] for t in tasks})==42)
    containers = set()
    rows = [inspect_task(root,t,containers) for t in tasks]
    evaluation = [r for r in rows if r["split"]=="evaluation"]
    require(len(evaluation)==len({r["group"] for r in evaluation})==30)
    require({r["family"] for r in evaluation}==set(FAMILIES))
    require(not {r["group"] for r in evaluation} & {r["group"] for r in rows if r["split"]=="development"})
    development = {}
    for name in DEVELOPMENT:
        faults = [r for r in rows if r["family"]==name and r["label"]=="seeded"]
        correct, = [r for r in rows if r["family"]==name and r["label"]=="correct"]
        require(len(faults)==2)
        development[name] = dict(injected=2, detected=sum(r["detected"] for r in faults),
            repaired=sum(r["final"]=="verified" for r in faults),controls=1,false_rejected=int(correct["final"]!="verified"))
    return dict(status="passed", scope="offline_engineering", real_inference="deferred",real_requests=0,
                development=development, gates=[r["stop"] for r in rows if r["label"]=="gate"],
                evaluation=dict(replay=rates(evaluation),real=rates([]),tasks=30,families=5),
                cleaned_containers=len(containers), generation_replays=sum(r["split"]=="evaluation" for r in rows),
                repair_replays=sum(r["rounds"] for r in rows), tokens=None, rows=rows)


def verify(root,expect):
    try:
        index = root/"index.json"
        require(not root.is_symlink() and not root.is_junction() and index.is_file() and not index.is_symlink())
        require(expect and sha(index)==expect and read(index)==files(root))
        require(digest(read(root/"summary.json"))==digest(summarize(root)))
    except (KeyError,TypeError,ValueError,IndexError,OSError,RecursionError) as exc:
        raise ValueError("evaluation archive or external digest mismatch") from exc


def run(root):
    tasks = catalog()
    validate(tasks)
    tasks += controls()
    root.mkdir(parents=True)
    for t in tasks:
        folder = root/"inputs"/t["id"]
        folder.mkdir(parents=True)
        save(folder/"spec.json",t["spec"])
        save(folder/"replay.json",t["replay"])
        if t["initial"] is not None:
            (folder/"initial.py").write_bytes(t["initial"].encode())
    save(root/"manifest.json",dict(version="general-v1",driver_sha256=sha(Path(__file__)),
        tasks=tasks,inputs=files(root/"inputs"),screening="one group per behavior, aliases within group, development excluded",
        acceptance="all replay finals verified, every injected defect reproduced and repaired, zero false rejections",
        max_repairs=2, private_per_task=128,real_inference="deferred"))
    binding = sha(root/"manifest.json")
    for t in tasks:
        run_cli(root,t)
    require(sha(root/"manifest.json")==binding)
    summary = summarize(root)
    save(root/"summary.json",summary)
    save(root/"index.json",files(root))
    fingerprint = sha(root/"index.json")
    verify(root,fingerprint)
    print("verified",len(summary["rows"]),"reports",summary["cleaned_containers"],"containers, index SHA-256",fingerprint)


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out",type=Path)
    mode.add_argument("--verify",type=Path)
    parser.add_argument("--expect")
    args = parser.parse_args()
    if args.out and args.expect is None:
        run(args.out)
    elif args.verify and args.expect:
        verify(args.verify,args.expect)
        print("verified",args.expect)
    else:
        parser.error("use --out NEW_DIR or --verify DIR --expect SHA256")

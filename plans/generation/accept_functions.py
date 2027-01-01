"""Black-box V3.2 verification. No application or candidate imports."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent / "functions"
FAMILIES = ("runs","unique","intervals")
EXPECTED = {
    **{name:"verified" for name in FAMILIES},
    **{name+"-retest":"verified" for name in FAMILIES},
    "manual":"examples_passed", "empty":"draft", "model-only":"draft",
    "wrong":"wrong_answer", "bad-type":"invalid_type", "mutation":"input_mutated",
    "oversized":"output_limit", "signature":"invalid_source", "hidden":"wrong_answer",
    "mismatch":"replay_miss", "missing":"model_unavailable", "offline":"runner_unavailable",
    "tamper":"invalid_response",
}


def require(ok):
    if not ok:
        raise ValueError("acceptance evidence mismatch")


def digest(data):
    return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False,allow_nan=False,
                                     separators=(",",":")).encode()).hexdigest()


def read(path):
    def unique(items):
        require(len(items)==len(dict(items)))
        return dict(items)
    require(path.is_file() and not path.is_symlink() and path.stat().st_size<=4194304)
    return json.loads(path.read_bytes(),object_pairs_hook=unique)


def save(path,data):
    with path.open("xb") as f:
        f.write((json.dumps(data,indent=2,ensure_ascii=False)+"\n").encode())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_example(profile, inputs, answer):
    """Check published outputs via independent invariants, not the runtime oracles."""
    if profile=="runs":
        require(all(type(v) is int and type(n) is int and 1<=n<=len(inputs) for v,n in answer))
        require([v for v,n in answer for _ in range(n)]==inputs)
        require(all(a[0]!=b[0] for a,b in zip(answer,answer[1:])))
    elif profile=="unique":
        require(answer==sorted(set(inputs),key=inputs.index))
    else:
        require(profile=="intervals")
        def cover(rows):
            require(all(type(k) is int and abs(k)<10000 for pair in rows for k in pair))
            return {i for a,b in rows for i in range(2*min(a,b),2*max(a,b)+1)}
        require(cover(inputs)==cover(answer) and all(a<=b for a,b in answer))
        require(all(a[1]<b[0] for a,b in zip(answer,answer[1:])))


def files(root):
    result={}
    def scan(folder):
        for path in folder.iterdir():
            if path==root/"index.json":
                continue
            require(not path.is_symlink() and not path.is_junction())
            if path.is_dir():
                scan(path)
            else:
                require(path.is_file() and path.stat().st_size<=4194304)
                result[path.relative_to(root).as_posix()]=sha(path)
    scan(root)
    return dict(sorted(result.items()))


def summarize(root):
    containers=set()
    results={}
    replays=0
    for family in FAMILIES:
        folder=root/(family+"-draft")
        draft=read(folder/"plan.json")
        require(draft["status"]=="awaiting_confirmation" and draft["planning"]["requests"]==0)
        require(draft["plan_sha256"]==digest({k:v for k,v in draft.items() if k!="plan_sha256"}))
        require(read(root/family/"plan_ref.json")["plan_sha256"]==draft["plan_sha256"])
    for name,status in EXPECTED.items():
        folder=root/name
        r=read(folder/"report.json")
        manifest=read(folder/"function_manifest.json")
        tests=read(folder/"tests.json")
        require(r["acceptance_sha256"]==digest(manifest))
        require(manifest["spec_sha256"]==digest(read(folder/"spec.json"))==r["spec_sha256"])
        require(manifest["tests_sha256"]==digest(tests))
        require(r["status"]==status and r["deliverable"] is (status=="verified") and not r["optimization_eligible"])
        provider=r["provider"]
        require(provider["requests"]==0)
        replays+=provider["replays"]
        receipts=r["executions"]
        for event in receipts:
            require(event["container"] and event["container"] not in containers)
            require(event["cleanup_verified"] is True and event["transport"]=="ok" and event["returncode"]==0)
            containers.add(event["container"])
        if "candidate" in r:
            require(r["candidate"]["sha256"]==sha(folder/"solution.py"))
        if status=="verified":
            family=name.split("-")[0]
            require([row["phase"] for row in receipts]==["development","holdout"])
            require(r["static"]["passed"] and r["environment"]["probe_cleanup_verified"])
            require(r["holdout"]==dict(status="passed",passed=128,total=128))
            require(r["development"]==dict(status="passed",passed=len(tests),total=len(tests)))
            require(manifest["private_count"]==128 and len(manifest["private_sha256"])==64)
            require(len(tests)>2 and all(x["status"]=="passed" for x in r["public"]))
            for case in tests:
                values,=case["inputs"].values()
                check_example(family,values,case["expected"])
            require(sha(root/family/"solution.py")==sha(folder/"solution.py"))
            if name==family:
                require(provider["origin"]=="replay" and provider["replays"]==1)
                require(provider["calls"][0]["source_sha256"]==r["candidate"]["sha256"])
                require(r["plan_ref"]==read(folder/"plan_ref.json"))
            else:
                require(provider["origin"]=="local_candidate" and not provider["calls"])
        elif name=="hidden":
            require(len(receipts)==2 and r["holdout"]["status"]=="wrong_answer")
            require("counterexample" not in r and r["development"]["status"]=="passed")
        elif name in {"wrong","bad-type","mutation","oversized","manual"}:
            require(len(receipts)==1 and r["holdout"]["status"]=="not_started")
        else:
            require(not receipts)
        results[name]=dict(status=status,report=name+"/report.json",containers=len(receipts))
    return dict(status="passed",families=list(FAMILIES),results=results,cleaned_containers=len(containers),
                requests=0,replays=replays,real_inference="deferred")


def verify(root, expect):
    try:
        index=root/"index.json"
        require(not index.is_symlink() and index.is_file() and sha(index)==expect)
        require(read(index)==files(root))
        require(digest(read(root/"summary.json"))==digest(summarize(root)))
    except (OSError,KeyError,ValueError,TypeError,IndexError,RecursionError) as exc:
        raise ValueError("archive or external digest mismatch") from exc


def cli(*args, code=0, offline=False):
    env=dict(os.environ)
    if offline:
        env["PATH"]=""
    result=subprocess.run([sys.executable,"-m","evolab",*args], capture_output=True, env=env, timeout=180)
    if result.returncode!=code or b"Traceback" in result.stderr:
        raise ValueError(f"unexpected CLI result {args[0]} {result.returncode}, expected {code}")


def run(root):
    root.mkdir(parents=True)
    frozen=root/"inputs"
    frozen.mkdir()
    for kind in FAMILIES:
        for filename in [kind+".json",kind+".replay.json"]:
            (frozen/filename).write_bytes((HERE/filename).read_bytes())
    sample=read(frozen/"runs.replay.json")
    good=sample["response"]["source"]
    faults={
        "signature":"def count_runs(wrong): return []",
        "wrong":"def count_runs(events): return []",
        "bad-type":"def count_runs(events): return [[True, 1]]",
        "mutation":"def count_runs(events): events.append(9); return []",
        "oversized":"def count_runs(events): return [[0,1]]*257",
        "hidden":good.replace("    groups = []","    if len(events)>10: return []\n    groups = []"),
    }
    for key,source in faults.items():
        save(frozen/(key+".json"),sample|{"response":{"source":source}})
    save(frozen/"tamper.json",sample|{"response":{"source":good,"tests":[]}})
    manual=dict(version="python-function-v1",entry="label_for",
                parameters=[dict(name="labels",type="dict[str,str]"),dict(name="key",type="str")],
                result="str",requirement="从映射取标签，缺失返回空串。",assumptions=["区分大小写。"],
                example_origin="user",reference=None,unresolved=[],mutate_inputs=False,
                limits=dict(max_items=256,max_string_bytes=1024,max_bytes=16384),
                examples=[dict(inputs={"labels":{"a":"沪"},"key":"a"},expected="沪"),
                          dict(inputs={"labels":{},"key":"b"},expected="")])
    save(frozen/"manual.json",manual)
    save(frozen/"manual.replay.json",dict(version=2,operation="generate",spec_sha256=digest(manual),
         response={"source":"def label_for(labels, key): return labels.get(key, '')"}))
    save(frozen/"empty.json",manual|{"examples":[]})
    save(frozen/"model-only.json",manual|{"example_origin":"model"})
    save(root/"manifest.json",dict(driver_sha256=sha(Path(__file__)),inputs=files(frozen),expected=EXPECTED))
    for kind in FAMILIES:
        plan=root/(kind+"-draft")
        typed=root/(kind+"-typed")
        cli("plan","--function-spec",frozen/(kind+".json"),"--out",typed)
        cli("plan","--requirement",read(frozen/(kind+".json"))["requirement"],"--out",plan)
        require(read(plan/"plan.json")["planning"]["origin"]=="rules")
        require(read(plan/"plan.json")["spec"]==read(typed/"plan.json")["spec"])
        token=read(plan/"plan.json")["plan_sha256"]
        cli("plan","--verify",plan,"--expect",token,offline=True)
        cli("generate","--from-plan",plan,"--confirm","0"*64,"--out",root/"rejected",code=2)
        require(not (root/"rejected").exists())
        cli("generate","--from-plan",plan,"--confirm",token,"--replay",frozen/(kind+".replay.json"),"--out",root/kind)
        cli("generate","--recheck",root/kind,"--out",root/(kind+"-retest"))
        print(kind,"confirmed, generated and retested",flush=True)
    for name in faults:
        cli("generate","--spec",frozen/"runs.json","--replay",frozen/(name+".json"),"--out",root/name,code=1)
    for name in ["empty","manual","model-only"]:
        cli("generate","--spec",frozen/(name+".json"),"--replay",frozen/"manual.replay.json","--out",root/name,code=2)
    for name,flags in [
        ("mismatch",["--replay",frozen/"unique.replay.json"]),("missing",["--local-model",frozen/"absent.gguf"]),
        ("tamper",["--replay",frozen/"tamper.json"]),("offline",["--replay",frozen/"runs.replay.json"]),
    ]:
        cli("generate","--spec",frozen/"runs.json",*flags,"--out",root/name,code=2,offline=name=="offline")
    require(read(root/"manifest.json")["inputs"]==files(frozen))
    summary=summarize(root)
    save(root/"summary.json",summary)
    save(root/"index.json",files(root))
    fingerprint=sha(root/"index.json")
    verify(root,fingerprint)
    print(f"passed {len(EXPECTED)} reports, {summary['cleaned_containers']} containers, index SHA-256 {fingerprint}")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out",type=Path)
    mode.add_argument("--verify",type=Path)
    parser.add_argument("--expect")
    args=parser.parse_args()
    if args.out and args.expect is None:
        run(args.out)
    elif args.verify and args.expect:
        verify(args.verify,args.expect)
        print("verified",args.expect)
    else:
        parser.error("use --out NEW_DIR or --verify DIR --expect SHA256")

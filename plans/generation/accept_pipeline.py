"""V3.4 installed CLI acceptance. Recount raw observations without importing the evaluator."""
import argparse
import ast
import hashlib
import json
import math
from pathlib import Path
from statistics import median, quantiles
import subprocess
import sys

if __name__=="__main__" and not __package__:
    from accept_functions import read, save, sha, digest, require
else:
    from plans.generation.accept_functions import read, save, sha, digest, require

HERE = Path(__file__).resolve().parent
NEGATIVE = {"wrong":"no_challenger","screen":"screen_rejected","hidden":"holdout_failed","budget":"budget_exhausted",
            "mismatch":"replay_miss","no-load":"no_workload","plain":"verified"}


def cli(*args, code=0):
    r = subprocess.run([sys.executable,"-m","evolab",*args],capture_output=True,timeout=240)
    if r.returncode != code or b"Traceback" in r.stderr:
        raise ValueError(f"unexpected {args[0]} return code {r.returncode}, expected {code}")
    return r.stdout.decode("utf-8")


def validate_tree(nodes,sources):
    seen = {}
    for i,n in enumerate(nodes):
        key = f"n{i}"
        require(n["id"]==key and key in sources)
        src = sources[key]
        require(hashlib.sha256(src.encode()).hexdigest()==n["sha256"])
        parent = n["parent_id"]
        if n["action"]=="generate":
            require(parent is None and n["parent_sha256"] is None)
        else:
            require(parent in [x["id"] for x in nodes[:i]] and n["action"] in ("repair","search"))
            require(n["parent_sha256"]==hashlib.sha256(sources[parent].encode()).hexdigest())
        ast_id = digest(ast.dump(ast.parse(src),include_attributes=False))
        require(n["ast_sha256"]==ast_id)
        if ast_id in seen:
            require(n["status"]=="duplicate" and n["reused"]==seen[ast_id] and "development" not in n)
        else:
            require("development" in n)
            seen[ast_id] = key


def stable(values,limit):
    q1,mid,q3 = quantiles(values,n=4,method="inclusive")
    return (q3-q1)/mid <= limit


def allow(calibrations,ratios,lower):
    medians = list(map(median,ratios))
    return (all(0.9 <= median(g) <= 1.1 and stable(g,0.25) for g in calibrations)
            and all(stable(g,0.35) for g in ratios) and math.prod(medians)**(1/len(medians)) >= 1.05
            and min(medians) >= 0.95 and lower>1)


def check_pair(record,containers):
    require(set(record["loads"])=={"small_guard","repeated","distinct"})
    samples = {}
    for phase in ("calibration","retest"):
        block = record[phase]
        require(block["state"]=="complete" and block["cleanup_verified"]==[True,True])
        for cid in block["sessions"]:
            require(cid not in containers)
            containers.add(cid)
        require(len(block["raw"])==30)
        groups = []
        for load in record["loads"]:
            rows = [x for x in block["raw"] if x["load"]==load]
            require(len(rows)==10)
            for i,row in enumerate(rows):
                order = ["incumbent","challenger"]
                require(row["pair"]==i and row["order"]==(order if i%2==0 else order[::-1]))
                require(all(type(row[s+"_ns"]) is int and row[s+"_ns"]>0 for s in order))
            groups.append([r["incumbent_ns"]/r["challenger_ns"] for r in rows])
        samples[phase] = groups
    s = record["summary"]
    stats = s["statistics"]["retest"]
    require(abs(math.prod(map(median,samples["retest"]))**(1/3)-stats["G"])<1e-9)
    require(min(map(median,samples["retest"]))==stats["worst"])
    win = allow(samples["calibration"],samples["retest"],stats["interval"][0])
    require(win==(s["winner"]=="challenger"))
    return dict(reason=s["reason"],winner=s["winner"],G=stats["G"],worst=stats["worst"],
                interval=stats["interval"],calibration_pairs=30,retest_pairs=30)


def summarize(root):
    containers = set()
    summary = {}
    def check(receipts):
        for row in receipts:
            require(row["cleanup_verified"] is True and row["container"] not in containers)
            require(row["transport"]=="ok" and row["returncode"]==0)
            containers.add(row["container"])
    for name in ["full",*NEGATIVE]:
        path = root/name
        r = read(path/"report.json")
        require(r["requests"]==0 and r["deliverable"] and r["status"]=="verified")
        nodes = r["nodes"]
        validate_tree(nodes,{f"n{i}":(path/f"versions/n{i}.py").read_bytes().decode() for i in range(len(nodes))})
        ledger = r["ledger"]
        require(ledger["spent"]<=ledger["budget"] and ledger["spent"]==sum(x["units"] for x in ledger["attempts"]))
        require(all(x["status"]=="done" for x in ledger["attempts"]))
        require(len({x["slot"] for x in ledger["attempts"]})==len(ledger["attempts"]))
        for n in nodes:
            for stage in ("review","development","acceptance"):
                check(n.get(stage,{}).get("executions",[]))
            if "screen" in n:
                screen=n["screen"]
                require(screen["cleanup_verified"] and screen["session"] not in containers)
                containers.add(screen["session"])
        require(sha(path/"baseline.py")==sha(path/f"versions/{r['baseline']}.py"))
        require(sha(path/"solution.py")==sha(path/f"versions/{r['recommended']}.py"))
        if name=="full":
            require(r["baseline"]=="n1" and r["challenger"]=="n3" and ledger["spent"]==5)
            require([n["parent_id"] for n in nodes]==[None,"n0",None,"n1"])
            require(nodes[0]["review"]["finding"]["reproduced"] and nodes[2]["status"]=="duplicate")
            require(nodes[2]["reused"]=="n1" and r["replays"]==4)
            require(sum(x["kind"]=="pause" for x in read(path/"events.json"))==1)
            require(r["timing"]["loads"]!=nodes[3]["screen"]["inputs"])
            for gate in r["timing"]["gates"]:
                require(gate["status"]=="verified")
                check(gate["executions"])
            comparison = check_pair(r["timing"],containers)
            require(r["recommended"]==("n3" if comparison["winner"]=="challenger" else "n1"))
        else:
            require(r["baseline"]==r["recommended"] and r["stop"]==NEGATIVE[name] and r["timing"] is None)
            require("×" not in (path/"report.md").read_text(encoding="utf8"))
        summary[name] = dict(baseline=r["baseline"],recommended=r["recommended"],stop=r["stop"],
                             spent=ledger["spent"],replays=r["replays"],index_sha256=sha(path/"index.json"))
    gate = read(root/"recheck/report.json")
    require(gate["status"]=="verified" and gate["provider"]["requests"]==0)
    require(sha(root/"recheck/solution.py")==sha(root/"full/solution.py"))
    check(gate["executions"])
    return dict(status="passed",comparison=comparison,runs=summary,cleaned_containers=len(containers),
                requests=0,real_inference="deferred")


def verify(root,expect):
    require(expect and sha(root/"summary.json")==expect)
    archived = read(root/"summary.json")
    for name in ("full",*NEGATIVE):
        cli("pipeline","--verify",root/name,"--expect",archived["runs"][name]["index_sha256"])
    require(digest(archived)==digest(summarize(root)))


def run(root):
    root.mkdir(parents=True)
    spec = HERE/"functions/unique.json"
    replay = HERE/"pipeline/unique.replay.json"
    template = read(replay)
    _,first,_,fast = template["steps"]
    def generated(src):
        return dict(operation="generate",parent_sha256=None,response=dict(source=src))
    original = first["response"]["source"]
    bad = "def unique_strings(words): return []"
    hidden = "def unique_strings(words):\n    if 10<len(words)<100: return []\n    return list(dict.fromkeys(words))"
    for name,step in {"wrong":fast|dict(response=dict(source=bad)),
                      "screen":fast|dict(response=dict(source=hidden.replace("<100","<300"))),
                      "hidden":fast|dict(response=dict(source=hidden)),
                      "mismatch":fast|dict(parent_sha256="0"*64),"budget":fast,"plain":fast}.items():
        save(root/(name+".json"),template|dict(steps=[generated(original),step]))
    energy = dict(version="python-function-v1",entry="energy",parameters=[dict(name="x",type="list[int]")],
        result="int",requirement="返回各整数平方之和。",assumptions=["最多 32 个整数，取值从 -99 至 99。"],
        reference="energy",mutate_inputs=False,example_origin="user",unresolved=[],
        limits=dict(max_items=256,max_string_bytes=1024,max_bytes=16384),
        examples=[dict(inputs=dict(x=[2,-2,2,0]),expected=12)])
    save(root/"energy.json",energy)
    save(root/"no-load.json",dict(version=4,spec_sha256=digest(energy),
                                  steps=[generated("def energy(x): return sum(v*v for v in x)")]))
    save(root/"manifest.json",dict(driver=sha(Path(__file__)),spec=sha(spec),replay=sha(replay),
        inputs={f.name:sha(f) for f in root.glob("*.json")},negative=NEGATIVE))
    full = root/"full"
    cli("pipeline","--requirement",read(spec)["requirement"],"--out",full,"--samples","2",
        "--search","1","--auto-repair","--optimize","--budget","5","--replay",replay)
    token=read(full/"plan/plan.json")["plan_sha256"]
    cli("pipeline","--resume",full,"--confirm","0"*64,code=2)
    require(not (full/"versions").exists())
    cli("pipeline","--resume",full,"--confirm",token,"--pause-after","2")
    saved=sha(full/"versions/n1.py")
    cli("pipeline","--resume",full)
    require(saved==sha(full/"baseline.py"))
    index=sha(full/"index.json")
    cli("pipeline","--resume",full)
    require(index==sha(full/"index.json"))
    cli("pipeline","--verify",full,"--expect","0"*64,code=2)
    cli("generate","--recheck",full,"--out",root/"recheck")
    print("confirmation, pause/resume, search, comparison and recheck complete",flush=True)
    for name in NEGATIVE:
        extra = [] if name=="plain" else ["--optimize"]
        if name!="no-load":
            extra+=["--search","1"]
        if name=="budget":
            extra+=["--budget","2"]
        cli("pipeline","--spec",spec if name!="no-load" else root/"energy.json",
            "--replay",root/(name+".json"),"--out",root/name,*extra)
        print(name,read(root/name/"report.json")["stop"],flush=True)
    cancelled=root/"cancelled"
    cli("pipeline","--spec",spec,"--out",cancelled,"--replay",replay,"--pause-after","1")
    cli("pipeline","--cancel",cancelled)
    cli("pipeline","--resume",cancelled,code=2)
    require(not (cancelled/"versions").exists())
    summary=summarize(root)
    save(root/"summary.json",summary)
    expected=sha(root/"summary.json")
    verify(root,expected)
    print("passed",len(summary["runs"]),"pipelines,",summary["cleaned_containers"],"containers, summary SHA-256",expected)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out",type=Path)
    mode.add_argument("--verify",type=Path)
    parser.add_argument("--expect")
    args=parser.parse_args()
    if args.out and not args.expect:
        run(args.out)
    elif args.verify and args.expect:
        verify(args.verify,args.expect)
        print("verified",args.expect)
    else:
        parser.error("use --out NEW_DIR or --verify DIR --expect SHA256")

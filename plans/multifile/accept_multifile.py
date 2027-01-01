"""Black-box V4.2 acceptance. The fixture trees are data, never imported here."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
PROJECTS = HERE.parent/"projects"
SCENARIOS = ("stock","regression","dispatch","wrong")
PATCH = {"bundle.json","forward.diff","reverse.diff"}


def ensure(ok, message="acceptance condition failed"):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def save(path,obj):
    with path.open("xb") as f:
        f.write((json.dumps(obj,sort_keys=True,indent=2)+"\n").encode())


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def tree(path):
    return {p.relative_to(path).as_posix():sha(p) for p in path.rglob("*") if p.is_file()}


def seal(path,result):
    save(path/"summary.json",dict(result,files=tree(path)))
    return sha(path/"summary.json")


def open_archive(path,token):
    ensure(sha(path/"summary.json")==token,"untrusted summary")
    result = read(path/"summary.json")
    actual = tree(path)
    del actual["summary.json"]
    ensure(actual==result["files"],"changed archive")
    return result


def workload():
    loads = {}
    for name,n,m in (("function",9000,235),("report",9500,320),
                     ("sparse_queries",11000,92),("repeated_queries",8500,267)):
        items = [i%137 for i in range(n)]
        queries = [3]*m if name=="repeated_queries" else [i%151 for i in range(m)]
        expected = [n//137+int(k<n%137) if k<137 else 0 for k in queries]
        loads[name] = dict(args=[items,queries],expected=expected)
    return dict(target="tally:counts",loads=loads)


def cli(*args,codes=(0,)):
    result = subprocess.run([sys.executable,"-m","evolab","repo",*map(str,args)],
                            capture_output=True,text=True,encoding="utf8",timeout=360)
    ensure(result.returncode in codes,f"{args[0]} failed: {result.stderr[-450:]}")
    return result.returncode


def fixture(name):
    if name=="dispatch":
        return (PROJECTS/"dispatch","freight.shipping:shipment",PROJECTS/"dispatch.json",
                ["--edit","src/freight/shipping.py","--add","src/freight/pooling.py"])
    return (HERE/"stock","catalog:inventory",HERE/"cases.json",
            ["--edit","catalog.py","--edit","tally.py","--add","summary.py"])


def changes(name):
    obj = read(HERE/("dispatch.json" if name=="dispatch" else "stock.json"))
    if name=="regression":
        # A helper optimized in isolation, called once per query on the large entry workload.
        row = obj["catalog.py"][1]
        row["after"] = row["after"].replace("values = counts(items, queries)",
            "values = [counts(items, [q])[0] for q in queries] if len(queries) > 300 else counts(items, queries)")
    elif name=="wrong":
        obj["summary.py"] = obj["summary.py"].replace("total if","0 if")
    return obj


def common(path):
    return [path/"stage","--expect",sha(path/"stage/inventory.json"),
            "--patch",path/"patch","--patch-expect",sha(path/"patch/bundle.json")]


def run_case(path,name,live):
    source,entry,cases,paths = fixture(name)
    stage,patch,run = path/"stage",path/"patch",path/"run"
    if live:
        path.mkdir()
        save(path/"changes.json",changes(name))
        save(path/"cases.json",read(cases))
        if name!="dispatch":
            save(path/"loads.json",workload())
        cli("import",source,"--entry",entry,"--out",stage)
        cli("propose-patch",stage,"--expect",sha(stage/"inventory.json"),"--changes",path/"changes.json",
            *paths,"--out",patch)
    ensure(read(path/"changes.json")==changes(name) and read(path/"cases.json")==read(cases))
    ensure(tree(source)==tree(stage/"snapshot") and set(tree(patch))==PATCH)
    cli("check-patch",*common(path))
    args = [*common(path),"--cases",path/"cases.json"]
    if name!="dispatch":
        ensure(read(path/"loads.json")==workload())
        args.extend(["--loads",path/"loads.json"])
    if live:
        rc = cli("test-patch",*args,"--out",run,codes=(0,2))
    key = sha(run/"index.json")
    cli("review-patch",*args,"--run",run,"--run-expect",key)
    ensure(all(sha(patch/f)==sha(run/f) for f in PATCH))
    report = read(run/"report.json")
    checks,timing = report["checks"],report["timing"]
    decision = report["decision"]
    print(name,decision,report["reason"],flush=True)
    ensure(report["cleanup_verified"] and not report["requests"] and not report["auto_apply"])
    ensure([s["status"] for s in checks[:4]]==["passed","passed","expected_failure","expected_failure"])
    ensure(checks[2]["actual_sha256"]==checks[3]["actual_sha256"])
    ensure(checks[0]["tests"]==checks[4]["tests"]>0)
    ensure(all(s["removed"] for s in checks))
    if live:
        ensure((rc==0)==(decision in ("recommend_review","functional_only")))
    ratios = {}
    if name=="wrong":
        ensure(not report["functional"] and decision=="rejected" and report["reason"]=="trial_issue_mismatch")
        ensure(len(checks)==7 and not timing and not read(run/"receipts.json")["sessions"])
    else:
        ensure(report["functional"] and len(checks)==(7 if name=="dispatch" else 9))
        ensure(all(s["status"]=="passed" for s in checks[4:]))
        if name=="dispatch":
            ensure(not timing and decision=="functional_only")
        else:
            ensure(timing and report["containers"]==len(checks)+4,"paired measurements incomplete")
            for phase in ("calibration","retest"):
                ensure(timing[phase]["order_audit"]["total_pairs"]==40)
            ratios = {k:v["median"] for k,v in timing["retest"]["loads"].items()}
            if name=="regression":
                ensure(ratios["function"]>1 and ratios["report"]<1)
                ensure(decision in ("keep_original","inconclusive"))
    ensure(tree(source)==tree(stage/"snapshot"))
    return dict(index_sha256=key,decision=decision,reason=report["reason"],ratios=ratios,
                original_tests=checks[0]["tests"],checks=len(checks),containers=report["containers"])


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out",type=Path)
    mode.add_argument("--verify",type=Path)
    parser.add_argument("--expect")
    args = parser.parse_args()
    path = args.out or args.verify
    if args.out:
        path.mkdir(parents=True)
    else:
        saved = open_archive(path,args.expect)
    cases = {name:run_case(path/name,name,bool(args.out)) for name in SCENARIOS}
    result = dict(schema="multifile-acceptance-v1",cases=cases)
    if args.out:
        token = seal(path,result)
    else:
        ensure(result=={k:v for k,v in saved.items() if k!="files"})
        open_archive(path,args.expect)
        token = args.expect
    print("accepted",token)


if __name__=="__main__":
    main()

"""V4.1 black-box CLI transfer tests plus separate legacy baseline controls."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from time import perf_counter_ns

from evolab import benchmark, project_import as imp, repo_adapters, repo_execution, repo_workflow
from evolab.contracts import digest
from evolab.evidence import decode_json,write_once
from evolab.runner import docker, supervisor

HERE = Path(__file__).resolve().parent
ORDERS = HERE.parent/"repo-sample"
FIXED = ("orders","roman-5.1")
SAMPLES = {
    "alerts":dict(entry="alerts:active_alerts",actual=[["eu:api","slow"]],
        source="a2c4630370874b21a1422d36d7724b24022cfa18ee051c9f92b290adf1ce8dea",
        cases="b8d0fc214500df82397ca95e38f7df78119301d43ff2ad221d5e5c56ccfdbe4d"),
    "dispatch":dict(entry="freight.shipping:shipment",actual=3,
        source="112ffd866e7267a28b0442eb1f13471f6f522423a793bb9ace37ac22eff07456",
        cases="a1a87c5565976e9596972a508e348ac005b0d2ed4e0aef54ebd47ea44d750d66"),
}


def check(value):
    if not value:
        raise ValueError("project portability check failed")


def file_hash(path):
    return sha256(imp.read(path,24*1024**2)).hexdigest()


def read(path):
    return decode_json(imp.read(path,24*1024**2))


def members(root):
    imp.checked(root)
    found = {}
    stack = [root]
    while stack:
        for p in stack.pop().iterdir():
            imp.plain(p)
            if p.is_dir():
                stack.append(p)
            else:
                found[p.relative_to(root).as_posix()] = file_hash(p)
    return found


def pinned(label):
    check(label in SAMPLES)
    files = members(HERE/label)
    source = sha256(json.dumps(files,sort_keys=True).encode()).hexdigest()
    cases = file_hash(HERE/(label+".json"))
    check(source==SAMPLES[label]["source"] and cases==SAMPLES[label]["cases"])
    return dict(source_sha256=source,cases_sha256=cases,
                test_files=sum(Path(p).name.startswith("test_") for p in files))


def cli(*args,code=0):
    start = perf_counter_ns()
    proc = subprocess.run([sys.executable,"-m","evolab","repo",*map(str,args)],
                          capture_output=True,timeout=180)
    if proc.returncode!=code:
        raise ValueError(f"{args[0]} exited {proc.returncode}, expected {code}")
    return perf_counter_ns()-start


def generic(root,label,source,entry,cases,*,live,negative=False):
    stage,run = root/"stage",root/"run"
    before = members(source)
    if live:
        cli("import",source,"--entry",entry,"--out",stage)
    token = file_hash(stage/"inventory.json")
    common = [stage,"--expect",token]
    cli("check-import",*common)
    inv = read(stage/"inventory.json")
    check(inv["files"]==before==members(stage/"snapshot") and inv["entry"]==entry)
    check(len(inv["tests"])==3 and len(inv["scope"])==2 and
          all(entry in ids for ids in inv["test_reach"].values()))
    check(all(path in inv["protected"] for path in before if "test_" in path or not path.endswith(".py")))
    if live:
        cli("baseline",*common,"--cases",cases,"--out",run,code=2 if negative else 0)
    index = file_hash(run/"index.json")
    cli("check-baseline",*common,"--cases",cases,"--run",run,"--run-expect",index)
    report = read(run/"report.json")
    check(members(source)==before and report["requests"]==0 and not report["auto_apply"])
    receipts = read(run/"receipts.json")
    check(all(step["removed"] for step in report["steps"]))
    check(report["steps"] and receipts["probe"]["probe_cleanup_verified"])
    if negative:
        check(report["reason"]=="original_tests_failed" and len(report["steps"])==1 and
              report["not_started"]==["control","issue","repeat"] and not report["counterexample"])
    else:
        check(report["status"]=="reproduced" and len(report["hotspots"])==2)
        check([s["phase"] for s in report["steps"]]==["tests","control","issue","repeat"])
        check(report["steps"][0]["passed"]==3 and report["steps"][1]["matches"] is True)
        check(report["counterexample"]==dict(read(cases)["issue"],actual=SAMPLES[label]["actual"]))
        check(report["scope"]==inv["scope"] and report["protected"]==inv["protected"])
    return dict(entry=entry,inventory_sha256=token,index_sha256=index,original_unchanged=True,
                status=report["status"],reason=report["reason"],tests=len(inv["tests"]),
                containers=len(report["steps"]),elapsed_ns=report["elapsed_ns"],
                manual=dict(entry_selectors=1,control_cases=1,issue_cases=1,
                            project_config_edits=0,adapter_lines=0),scope=inv["scope"])


def fixed_baselines(root,roman,live):
    """Run the pinned, unchanged tests, contract and workload only. No performance claim."""
    check(set(repo_adapters.ADAPTERS)==set(FIXED))
    before = members(ORDERS),file_hash(roman)
    output = {}
    for name,source in zip(FIXED,(ORDERS,roman),strict=True):
        project = repo_adapters.ADAPTERS[name](source,None,"2026-12-30")
        path = root/(name+".json")
        if live:
            with benchmark.exclusive():
                probe = supervisor.ready()
                jobs = []
                for i in (0,2,5):
                    raw = repo_workflow.wire(project,i)
                    event = supervisor.run(raw,probe["image_id"])
                    jobs.append(dict(ordinal=i,stdin_sha256=sha256(raw).hexdigest(),event=event))
                    check(event["removed"] is True and event["cleanup_instance"]==event["instance"])
                write_once(path,dict(probe=probe,jobs=jobs),compact=True)
        doc = read(path)
        probe = doc["probe"]
        docker.validate_probe(probe)
        check(probe["status"]=="ready")
        seen, prior = set(),{}
        for job,i,action in zip(doc["jobs"],(0,2,5),("tests","contract","workload"),strict=True):
            event = job["event"]
            check(job["ordinal"]==i and job["stdin_sha256"]==sha256(repo_workflow.wire(project,i)).hexdigest())
            check(event["instance"] not in seen)
            seen.add(event["instance"])
            reason,body = repo_execution._envelope(event,probe["image_id"])
            check(not reason)
            repo_execution._resources(body["before"],body["after"],probe["limits"])
            check(repo_workflow.check(project,dict(side="baseline",action=action),body["response"],prior) is None)
        output[name] = dict(tests=len(project.metadata["test_ids"]),contract="passed",workload="passed",
                            containers=len(seen),input_sha256=project.metadata["source_sha256"])
    check(before==(members(ORDERS),file_hash(roman)))
    return output


def assess(root,roman,live):
    results = {}
    for name,spec in SAMPLES.items():
        identity = pinned(name)
        results[name] = dict(**identity,**generic(root/name,name,HERE/name,spec["entry"],
                             HERE/(name+".json"),live=live))
        check(pinned(name)==identity)
    # Faults are injected into disposable copies only. Original tests remain unchanged.
    bad = root/"failing-source"
    missing = root/"missing-dependency"
    if live:
        shutil.copytree(HERE/"alerts",bad)
        with (bad/"policy.py").open("w",encoding="utf8",newline="\n") as stream:
            stream.write('def incident_key(source, code):\n    return "same"\n')
        shutil.copytree(HERE/"dispatch",missing)
        with (missing/"src/freight/packing.py").open("a",encoding="utf8",newline="\n") as stream:
            stream.write("\nimport unavailable_dependency\n")
    check(file_hash(bad/"test_alerts.py")==file_hash(HERE/"alerts/test_alerts.py"))
    failure = generic(root/"broken","alerts",bad,SAMPLES["alerts"]["entry"],HERE/"alerts.json",
                      live=live,negative=True)
    if live:
        elapsed = cli("import",missing,"--entry",SAMPLES["dispatch"]["entry"],
                      "--out",root/"refused",code=2)
        check(not (root/"refused").exists())
        write_once(root/"refusal.json",dict(containers=0,elapsed_ns=elapsed,exit_code=2))
    else:
        try:
            imp.scan(missing,SAMPLES["dispatch"]["entry"])
        except ValueError as exc:
            check("dependency" in str(exc))
        else:
            raise ValueError("dependency no longer refused")
    fixed = fixed_baselines(root,roman,live)
    return dict(status="passed",new_projects=results,fixed_controls=fixed,
                negative=dict(failed_baseline=failure,missing_dependency=read(root/"refusal.json")),
                requests=0,automatic_retries=0,receipts=members_except_summary(root))


def members_except_summary(root):
    return {k:v for k,v in members(root).items() if k!="summary.json"}


def verify(root,token,roman):
    root = imp.checked(root)
    check(file_hash(root/"summary.json")==token)
    evidence = read(root/"summary.json")
    check(evidence["receipts"]==members_except_summary(root))
    check(digest(assess(root,roman,False))==digest(evidence))


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--out",type=Path)
    group.add_argument("--verify",type=Path)
    parser.add_argument("--expect")
    parser.add_argument("--roman",required=True,type=Path)
    args = parser.parse_args()
    roman = imp.checked(args.roman)
    check(file_hash(roman)==repo_adapters.ROMAN_SHA)
    if args.verify:
        verify(args.verify,args.expect,roman)
        print("verified",args.expect)
        return
    check(not args.expect)
    out = imp.separate(args.out,HERE,ORDERS,roman)
    out.mkdir(parents=True)
    evidence = assess(out,roman,True)
    write_once(out/"summary.json",evidence)
    print("passed 2 generic projects, 2 fixed controls, 2 negatives | summary SHA-256",
          file_hash(out/"summary.json"))


if __name__=="__main__":
    main()

"""A fixed ABBA same-source diagnostic. Never a public-control admission path."""
from hashlib import sha256
import json
from pathlib import Path
from statistics import median, quantiles

from evolab import benchmark, environment, repo_execution as execution, repo_isolation as iso
from evolab import repo_patch, repository
from evolab.contracts import digest
from evolab.evaluator.paired import PROTOCOL, order, repeats
from evolab.evidence import write_once
from evolab.runner import docker, supervisor

MODES = ("default","single","single","default")


def configure(commands):
    p=commands.add_parser("affinity",allow_abbrev=False,help="repository sample CPU diagnostic, never for scoring")
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run",type=Path,help="new local Docker diagnostic directory")
    mode.add_argument("--review",type=Path,help="offline diagnostic directory")
    p.add_argument("--expect")
    p.add_argument("--snapshot",type=Path,required=True)


def _design(root):
    inventory,members=repository._snapshot(root)
    if inventory["manifest_sha256"]!=iso.MANIFEST_SHA256:
        raise ValueError("unexpected sample for affinity diagnostic")
    project=repo_patch._modules(inventory,members)
    jobs=[json.dumps(dict(action="affinity_control",mode=m,project=project),
                     separators=(",",":")).encode() for m in MODES]
    plan=dict(schema="sample-affinity-v1",scope="diagnostic_only",modes=list(MODES),
              sample=iso.MANIFEST_SHA256,worker_sha256=sha256(supervisor.WORKER.encode()).hexdigest(),
              options=supervisor.OPTIONS,image=docker.IMAGE,jobs=[sha256(j).hexdigest() for j in jobs],
              target_ns=55000000,maximum_repeats=8,warmup=2,pairs=10,retries=0,admission="blocked")
    return plan,jobs


def _sample(row,n):
    if (set(row)!={"ns","values"} or type(row["ns"]) is not int or row["ns"]<=0
            or digest(row["values"])!=digest([4124]*n)):
        raise ValueError("invalid sample duration or result")
    return row["ns"]


def _block(value,mode,outer,limits):
    if set(value)!={"start","end","pilot","repeats","pairs"}:
        raise ValueError("invalid affinity observation")
    start,end=value["start"],value["end"]
    diag=execution._resources(start,end,limits)
    original=outer["before"]["affinity"]
    wanted=original if mode=="default" else [min(original)]
    if (len(original)<2 or start["affinity"]!=wanted
            or any(start[k]!=outer["before"][k] for k in ("cgroup_inode","cpuset"))
            or not outer["before"]["monotonic_ns"]<=start["monotonic_ns"]<end["monotonic_ns"]<=outer["after"]["monotonic_ns"]
            or any(not outer["before"][k]<=start[k]<=end[k]<=outer["after"][k] for k in execution.COUNTERS)):
        raise ValueError("invalid affinity or counter bounds")
    pilot=_sample(value["pilot"],1)
    n=repeats(pilot)
    if type(value["repeats"]) is not int or value["repeats"]!=n or len(value["pairs"])!=12:
        raise ValueError("invalid diagnostic workload")
    ratios, durations=[],[]
    total=pilot
    for i,pair in enumerate(value["pairs"]):
        if set(pair)!={"order","base","test"} or pair["order"]!=order(i):
            raise ValueError("invalid pair order")
        base,test=_sample(pair["base"],n),_sample(pair["test"],n)
        total+=base+test
        if i>=2:
            ratios.append(base/test)
            durations.extend([base/n,test/n])
    if total>end["monotonic_ns"]-start["monotonic_ns"]:
        raise ValueError("timing span shorter than observations")
    q1,med,q3=quantiles(ratios,n=4,method="inclusive")
    spread=(q3-q1)/med
    lo,hi=PROTOCOL["noise_range"]
    return dict(mode=mode,affinity=wanted,repeats=n,ratios=ratios,median_ratio=med,relative_iqr=spread,
                median_ns=median(durations),max_ns=max(durations),resources=diag,
                within_reference_band=lo<=med<=hi and spread<=PROTOCOL["max_relative_iqr"])


def _audit(root,folder,expected=None):
    plan,_=_design(root)
    binding=execution._read(folder,"binding.json")
    if digest(binding["plan"])!=digest(plan) or set(binding)!={"plan","host","probe"}:
        raise ValueError("diagnostic plan mismatch")
    docker.validate_probe(binding["probe"])
    if binding["probe"]["status"]!="ready":
        raise ValueError("missing successful diagnostic probe")
    head=digest(binding)
    instances,names=set(),set()
    blocks=[]
    reason=None
    identity=None
    for i,mode in enumerate(MODES):
        row=execution._read(folder,f"{i}.json")
        event=row["event"]
        if digest(row)!=digest(dict(previous=head,ordinal=i,request=plan["jobs"][i],event=event)):
            raise ValueError("invalid diagnostic binding")
        head=digest(row)
        if event["instance"] in instances or event["name"] in names:
            raise ValueError("repeated diagnostic container")
        instances.add(event["instance"])
        names.add(event["name"])
        reason,body=execution._envelope(event,binding["probe"]["image_id"])
        if reason:
            break
        limits=binding["probe"]["limits"]
        execution._resources(body["before"],body["after"],limits)
        current={k:body["before"][k] for k in ("affinity","cpuset","cpu_max","memory_max","pids_max")}
        if identity is not None and current!=identity:
            raise ValueError("resource configuration drift")
        identity=current
        if body["response"].get("status")!="ok":
            reason="worker_error"
            break
        blocks.append(_block(body["response"]["value"],mode,body,limits))
    result=dict(schema="sample-affinity-result-v1",evidence_sha256=head,blocks=blocks,reason=reason,
                status="diagnostic_stopped" if reason else "diagnostic_complete",admission="blocked",
                pooled=False,formal_search_enabled=False)
    if expected is not None:
        repository._exact_tree(folder,["binding.json","result.json",*(f"{i}.json" for i in range(len(instances)))])
        if expected!=head or digest(execution._read(folder,"result.json"))!=digest(result):
            raise ValueError("diagnostic result mismatch")
    return result


def execute(args):
    folder=(args.run or args.review).absolute()
    for part in (*folder.parents,folder):
        repository._check_path(part)
    if bool(args.review)!=(args.expect is not None) or folder.resolve().is_relative_to(args.snapshot.resolve()):
        raise ValueError("separate diagnostic folder and retained review digest required")
    try:
        if args.run:
            plan,jobs=_design(args.snapshot)
            host=environment.snapshot()
            with benchmark.exclusive():
                folder.mkdir(parents=True,exist_ok=False)
                probe=supervisor.ready()
                binding=dict(plan=plan,host=host,probe=probe)
                write_once(folder/"binding.json",binding)
                head=digest(binding)
                for i,job in enumerate(jobs):
                    event=supervisor.run(job,probe["image_id"])
                    row=dict(previous=head,ordinal=i,request=plan["jobs"][i],event=event)
                    write_once(folder/f"{i}.json",row)
                    head=digest(row)
                    reason,body=execution._envelope(event,probe["image_id"])
                    if reason or body["response"].get("status")!="ok":
                        break
                    execution._resources(body["before"],body["after"],probe["limits"])
                    _block(body["response"]["value"],MODES[i],body,probe["limits"])
                result=_audit(args.snapshot,folder)
                write_once(folder/"result.json",result)
                expected=head
        else:
            expected=args.expect
        result=_audit(args.snapshot,folder,expected)
    except (KeyError,TypeError,AttributeError,IndexError,ArithmeticError) as exc:
        raise ValueError("invalid diagnostic data") from exc
    print(json.dumps(result,indent=2))
    return 2 if result["reason"] else 0

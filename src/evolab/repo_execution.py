"""Explicit local Docker execution and engine-free replay for the pinned sample."""
from base64 import b64decode
from hashlib import sha256
import json
from pathlib import Path
import re

from evolab import benchmark, repository, repo_isolation as iso, repo_patch, repo_validation as rv
from evolab.contracts import digest
from evolab.evidence import decode_json, write_once
from evolab.runner import docker, supervisor

TESTS = ["test_counts.Counts."+name for name in (
    "test_empty","test_missing_repeated_and_unchanged","test_pipeline")]
COUNTERS = ("nr_periods","nr_throttled","throttled_usec","usage_usec")


def configure(actions):
    for action in ("execute-isolation","audit-isolation"):
        p = actions.add_parser(action,allow_abbrev=False)
        p.add_argument("snapshot",type=Path)
        p.add_argument("--stage",type=Path,required=True)
        p.add_argument("--record",type=Path,required=True,help="prepared isolation plan")
        p.add_argument("--expect",required=True)
        p.add_argument("--wheel",type=Path,required=True)
        if action=="execute-isolation":
            p.add_argument("--out",type=Path,required=True)
        else:
            p.add_argument("--run",type=Path,required=True)
            p.add_argument("--run-expect",required=True)


def _binding(plan,probe):
    docker.validate_probe(probe)
    if probe["status"]!="ready":
        raise ValueError("no successful isolation probe")
    if digest(iso._oracle(plan["contract_cases"]))!=plan["oracle_sha256"]:
        raise ValueError("repository oracle drift")
    return dict(schema="repo-docker-run-v1",origin="local_docker",plan_sha256=digest(plan),
                doctor=probe,worker_sha256=sha256(supervisor.WORKER.encode()).hexdigest(),
                options=supervisor.OPTIONS, tests=TESTS, timing_enabled=False, adoption_enabled=False)


def _allowed(cpuset,affinity):
    """Check the sorted affinity against Linux ranges without expanding them."""
    if not isinstance(cpuset,str) or not cpuset:
        return False
    previous,index=-1,0
    for part in cpuset.split(","):
        if not re.fullmatch(r"[0-9]{1,10}(?:-[0-9]{1,10})?",part):
            return False
        ends=part.split("-")
        lo,hi=int(ends[0]),int(ends[-1])
        if lo>hi or lo<=previous:
            return False
        previous=hi
        while index<len(affinity) and affinity[index]<=hi:
            if affinity[index]<lo:
                return False
            index+=1
    return index==len(affinity)


def _resources(before,after,limits):
    fixed = ("cgroup_inode","affinity","cpuset","memory_max","pids_max","cpu_max")
    for point in (before,after):
        if (type(point) is not dict or set(point)!=set(fixed+COUNTERS+("monotonic_ns",))
                or any(type(point[k]) is not int or point[k]<0 for k in COUNTERS+("monotonic_ns","cgroup_inode"))
                or point["nr_throttled"]>point["nr_periods"] or point["cgroup_inode"]==0
                or any(point[k]!=limits[k] for k in ("memory_max","pids_max","cpu_max"))
                or type(point["affinity"]) is not list or not point["affinity"]
                or any(type(i) is not int or i<0 for i in point["affinity"])
                or point["affinity"]!=sorted(set(point["affinity"]))
                or not _allowed(point["cpuset"],point["affinity"])):
            raise ValueError("invalid container observations")
    if any(before[k]!=after[k] for k in fixed) or after["monotonic_ns"]<=before["monotonic_ns"]:
        raise ValueError("container resources changed")
    delta={k:after[k]-before[k] for k in COUNTERS}
    if min(delta.values())<0 or delta["nr_throttled"]>delta["nr_periods"]:
        raise ValueError("inconsistent container counters")
    return dict(affinity_width=len(before["affinity"]),cpu_max=before["cpu_max"],delta=delta)


def _envelope(event,image_id):
    if set(event)!={"name","instance","image_id","state","exchange","cleanup_instance","removed","failure"}:
        raise ValueError("unexpected supervisor fields")
    cid=event["instance"]
    if (not re.fullmatch("evolab-repo-[a-f0-9]{32}",event["name"])
            or (cid is not None and not supervisor.ID.fullmatch(cid))):
        raise ValueError("invalid repository instance")
    if not cid or event["removed"] is not True or event["cleanup_instance"]!=cid:
        return "cleanup_unverified",None
    if event["failure"] is not None or event["image_id"]!=image_id:
        return "runner_unavailable",None
    state,io=event["state"],event["exchange"]
    if (type(state) is not dict or set(state)!={"status","oom","exit_code","error"}
            or state["error"] is not False or type(state["oom"]) is not bool
            or type(state["exit_code"]) is not int or not 0<=state["exit_code"]<=255):
        return "state_unavailable",None
    if (type(io) is not dict or set(io)!={"timed_out","attach_code","io_error","log_bytes","log_sha256","protocol_b64"}
            or type(io["timed_out"]) is not bool or type(io["attach_code"]) is not int
            or type(io["log_bytes"]) is not int or not 0<=io["log_bytes"]<=docker.OUTPUT_BYTES+1
            or not re.fullmatch("[a-f0-9]{64}",io["log_sha256"])):
        raise ValueError("invalid channel evidence")
    if io["timed_out"]:
        return "timeout",None
    # A bounded reader may cancel the attachment while the container is
    # still running. Never let truncation hide an observed OOM or failure.
    if state["status"] not in ("running","exited") or state["oom"] and not state["exit_code"]:
        return "inconsistent_exit",None
    if state["oom"]:
        return "memory_limit",None
    if state["exit_code"]:
        return "runtime_error",None
    if io["log_bytes"]>docker.OUTPUT_BYTES:
        return "output_limit",None
    raw=b64decode(io["protocol_b64"],validate=True)
    if len(raw)>docker.PROTOCOL_BYTES:
        return "protocol_limit",None
    if state["status"]!="exited":
        return "inconsistent_exit",None
    if io["io_error"] is not False or io["attach_code"]!=0:
        return "runner_unavailable",None
    try:
        body=decode_json(raw)
        if type(body) is not dict or set(body)!={"before","after","response"}:
            return "protocol_error",None
    except (ValueError, RecursionError):
        return "protocol_error",None
    return None,body


def _wire(plan,projects,i):
    step=plan["steps"][i]
    job=rv.packet(plan,projects,i)
    payload=json.dumps(job,ensure_ascii=True,separators=(",",":"),allow_nan=False).encode()
    if (sha256(payload).hexdigest()!=step["stdin_sha256"] or len(payload)!=step["stdin_bytes"]
            or (step["side"],step["action"])!=rv.PHASES[i] or step["ordinal"]!=i):
        raise ValueError("phase input drift")
    return payload


def _inspect(plan,step,event,probe,seen):
    reason,body=_envelope(event,probe["image_id"])
    if reason:
        return reason,None,None
    try:
        resources=_resources(body["before"],body["after"],probe["limits"])
    except (TypeError,ValueError,KeyError):
        return "invalid_resources",None,None
    reply=body["response"]
    if step["action"]=="tests" and isinstance(reply,dict) and reply.get("status")=="ok":
        values=reply.get("value")
        if (type(values) is not list or len(values)!=1 or type(values[0]) is not dict
                or values[0].pop("succeeded",None)!=TESTS):
            return step["side"]+"_test_ids_failed",None,resources
    reason,index=iso._correctness(plan,step,json.dumps(reply),seen,iso._oracle(plan["contract_cases"]))
    return reason,index,resources


def assess(plan,projects,binding,*,out=None,recorded=None):
    live=recorded is None
    if live!=(out is not None):
        raise ValueError("invalid replay mode")
    if not live and (not isinstance(recorded,list) or not 1<=len(recorded)<=len(rv.PHASES)):
        raise ValueError("invalid phase count")
    probe=binding["doctor"]
    if digest(_binding(plan,probe))!=digest(binding):
        raise ValueError("changed execution contract")
    seen,instances,names={},set(),set()
    records,diagnostics=[],[]
    head=digest(binding)
    for i,step in enumerate(plan["steps"]):
        payload=_wire(plan,projects,i)
        if live:
            event=supervisor.run(payload,probe["image_id"])
            row=dict(previous=head,ordinal=i,request_sha256=step["request_sha256"],event=event)
            write_once(out/f"{i}.json",row)
        else:
            if i>=len(recorded):
                raise ValueError("truncated repository execution")
            row=recorded[i]
            event=row["event"]
            if digest(row)!=digest(dict(previous=head,ordinal=i,request_sha256=step["request_sha256"],event=event)):
                raise ValueError("repository event binding mismatch")
        if event["instance"] in instances or event["name"] in names:
            raise ValueError("reused instance")
        instances.add(event["instance"])
        names.add(event["name"])
        head=digest(row)
        records.append(row)
        reason,case,resources=_inspect(plan,step,event,probe,seen)
        diagnostics.append(resources)
        if reason:
            break
    if not live and len(recorded)!=len(records):
        raise ValueError("execution after terminal failure")
    return dict(schema="repo-docker-result-v1",origin="local_docker",plan_sha256=digest(plan),
                evidence_sha256=head,phases=len(records),reason=reason,case_index=case,
                status="stopped" if reason else "sample_correctness_passed",
                cleanup_verified=all(r["event"]["removed"] is True and r["event"]["instance"]
                    and r["event"]["instance"]==r["event"]["cleanup_instance"] for r in records),
                diagnostics=diagnostics,score=None,timing_enabled=False,adoption_enabled=False)


def _read(root,name):
    file=root/name
    repository._check_path(file)
    if not file.is_file() or file.stat().st_nlink!=1:
        raise ValueError("invalid execution member")
    with file.open("rb") as f:
        data=f.read(6*1024**2+1)
    if len(data)>6*1024**2:
        raise ValueError("execution member too large")
    return decode_json(data)


def replay(plan,projects,folder,expected):
    folder=folder.absolute()
    for part in (*folder.parents,folder):
        repository._check_path(part)
    result=_read(folder,"result.json")
    count=result["phases"]
    if type(count) is not int or not 1<=count<=len(rv.PHASES):
        raise ValueError("invalid execution phases")
    files=[f"{i}.json" for i in range(count)]
    repository._exact_tree(folder,["result.json","binding.json",*files])
    report=assess(plan,projects,_read(folder,"binding.json"),recorded=[_read(folder,k) for k in files])
    if digest(report)!=digest(result) or expected!=report["evidence_sha256"]:
        raise ValueError("repository run evidence mismatch")
    return report


def _prepare(args):
    data=iso.check(args.snapshot,args.stage,args.record,args.wheel,args.expect)
    plan=data["plan.json"]
    meta,_,projects=repo_patch.build(args.snapshot,args.stage,iso.TARGET,data["replacement.txt"])
    if any(digest(plan[k])!=digest(v) for k,v in meta.items()):
        raise ValueError("repository execution inputs changed")
    return plan,projects


def execute(args):
    try:
        plan,projects=_prepare(args)
        if args.operation=="execute-isolation":
            out=args.out.absolute()
            for part in (*out.parents,out):
                repository._check_path(part)
            for folder in (args.snapshot,args.stage,args.record):
                if out.resolve().is_relative_to(folder.resolve()):
                    raise ValueError("separate output directory required")
            with benchmark.exclusive():
                out.mkdir(parents=True,exist_ok=False)
                binding=_binding(plan,supervisor.ready())
                write_once(out/"binding.json",binding)
                result=assess(plan,projects,binding,out=out)
                write_once(out/"result.json",result)
                plan,projects=_prepare(args)
                report=replay(plan,projects,out,result["evidence_sha256"])
        else:
            report=replay(plan,projects,args.run,args.run_expect)
    except (KeyError,TypeError,AttributeError,IndexError,ArithmeticError) as exc:
        raise ValueError("invalid repository execution evidence") from exc
    print(json.dumps(report,indent=2))
    return 0 if report["status"]=="sample_correctness_passed" else 2

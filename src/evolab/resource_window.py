"""Collect real cgroup observations for a draft. Do not invent a reservation."""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

from evolab import benchmark, environment, preparation, repo_execution, repository, runtime_inventory
from evolab.contracts import digest
from evolab.evidence import read_json, write_once
from evolab.runner import docker, supervisor


def configure(commands):
    p=commands.add_parser("resource-window",allow_abbrev=False,help="isolated idle preflight, never for scoring")
    modes=p.add_mutually_exclusive_group(required=True)
    modes.add_argument("--capture",type=Path)
    modes.add_argument("--review",type=Path)
    p.add_argument("--evidence")
    p.add_argument("--plan",type=Path,required=True)
    p.add_argument("--wheel",type=Path,required=True)
    p.add_argument("--draft",type=Path,required=True)
    p.add_argument("--expect",required=True)


def _utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _engine():
    info=docker._docker("info","--format","{{.OSType}} {{.ServerVersion}} {{.NCPU}} {{.MemTotal}}")
    platform,version,cpus,ram=info.split()
    return dict(os=platform,version=version,cpus=int(cpus),memory_bytes=int(ram),
                running=len(docker._docker("ps","-q").splitlines()),
                residual=len(docker._docker("ps","-aq","--filter","label=evolab.scope").splitlines()))


def _point(raw,stamp,instance,model):
    cpus=[]
    for field in raw["cpuset"].split(","):
        edges=field.split("-")
        a,b=int(edges[0]),int(edges[-1])
        if b-a+1>4096-len(cpus):
            raise ValueError("unsupported CPU width")
        cpus.extend(range(a,b+1))
    return dict(at_utc=stamp,cgroup_sha256=digest([instance,raw["cgroup_inode"]]),cpu_model=model,
                cpu_max=list(map(int,raw["cpu_max"])),cpuset_effective=cpus,affinity=raw["affinity"],
                **{k:raw[k] for k in (*repo_execution.COUNTERS,"memory_max","pids_max")})


def assess(raw,checked):
    probe=raw["doctor"]
    limits=runtime_inventory._limits(probe)
    engine=raw["engine_before"]
    if (raw["draft_sha256"]!=checked["draft_sha256"] or raw["options"]!=docker.OPTIONS
            or raw["worker"]!=sha256(supervisor.OBSERVE.encode()).hexdigest()
            or engine["os"]+" "+engine["version"]!=probe["server"]
            or any(type(engine[k]) is not int or engine[k]<=0 for k in ("cpus","memory_bytes"))):
        raise ValueError("invalid observation binding")
    event=raw["event"]
    reason,body=repo_execution._envelope(event,probe["image_id"])
    if reason:
        raise ValueError("resource window stopped: "+reason)
    diag=repo_execution._resources(body["before"],body["after"],limits)
    info=body["response"]
    times=[runtime_inventory._time(t) for t in (raw["start"],info["start"],info["end"],raw["end"])]
    duration=body["after"]["monotonic_ns"]-body["before"]["monotonic_ns"]
    if (not times[0]<=times[1]<times[2]<=times[3] or duration<1_000_000_000 or
            duration>((times[3]-times[0]).total_seconds()+1)*1e9):
        raise ValueError("unbounded or too short observation")
    choice=checked["environment_choice"]
    template=runtime_inventory.template(choice,checked["draft_sha256"])
    template.update(doctor=probe,session_id=event["name"])
    for key,when in (("before","start"),("after","end")):
        template[key]=_point(body[key],info[when],event["instance"],info["model"])
        runtime_inventory.Resources.model_validate(template[key],strict=True)
    blockers=list(checked["blockers"])
    if digest(raw["engine_after"])!=digest(engine):
        blockers.append("engine_drift")
    if any(i[k] for i in (engine,raw["engine_after"]) for k in ("running","residual")):
        blockers.append("competing_or_unclean_containers")
    if digest(preparation._fixed(raw["after"]))!=digest(preparation._fixed(raw["before"])):
        blockers.append("host_drift")
    if max(template["before"]["cpuset_effective"])>=engine["cpus"]:
        blockers.append("cpu_mapping_unverified")
    return dict(schema="resource-window-v1",scope="idle_probe_only",admission="blocked",
                formal_search_enabled=False,source_authenticated=False,evidence_sha256=digest(raw),
                blockers=blockers,engine=engine,delta=diag["delta"],affinity_width=diag["affinity_width"],
                observed_ns=duration,inventory_template=template)


def execute(args):
    folder=(args.capture or args.review).absolute()
    if bool(args.review)!=bool(args.evidence) or folder.resolve().is_relative_to(args.draft.resolve()):
        raise ValueError("use a separate folder and retain the capture digest")
    for p in (*folder.parents,folder):
        repository._check_path(p)
    spec=preparation.design(read_json(args.plan))
    if args.capture:
        host=environment.snapshot()
        check=preparation.check_draft(args.draft,args.expect,spec,args.wheel,host)
        if check["changed"]:
            raise ValueError("fixed host changed before observation")
        with benchmark.exclusive():
            folder.mkdir(parents=True,exist_ok=False)
            probe=supervisor.ready()
            engine=_engine()
            start=_utc()
            event=supervisor.run(b"{}",probe["image_id"],observe=True)
            raw=dict(before=host,engine_before=engine,doctor=probe,start=start,event=event,end=_utc(),
                     engine_after=_engine(),draft_sha256=args.expect,options=docker.OPTIONS,
                     worker=sha256(supervisor.OBSERVE.encode()).hexdigest())
        raw["after"]=environment.snapshot()
        write_once(folder/"raw.json",raw)
        report=assess(raw,check)
        write_once(folder/"report.json",report)
        expected=report["evidence_sha256"]
    else:
        expected=args.evidence
    repository._exact_tree(folder,["raw.json","report.json"])
    raw=repo_execution._read(folder,"raw.json")
    if digest(raw)!=expected:
        raise ValueError("unexpected registration observation")
    report=assess(raw,preparation.check_draft(args.draft,args.expect,spec,args.wheel,raw["before"]))
    if digest(report)!=digest(repo_execution._read(folder,"report.json")):
        raise ValueError("changed observation report")
    print(json.dumps({k:v for k,v in report.items() if k!="inventory_template"},indent=2))
    return 2

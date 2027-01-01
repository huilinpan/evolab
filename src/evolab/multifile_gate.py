"""V4.2. Recompute every gate and paired decision from the same controller-owned plan."""
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter_ns
from types import SimpleNamespace

from evolab import benchmark, project_baseline as baseline, project_import as imp
from evolab import multifile_patch as patch, repo_optimization as opt, repo_review
from evolab.contracts import digest
from evolab.evaluator import paired
from evolab.evidence import decode_json
from evolab.project_scope import require
from evolab.runner import docker, supervisor

LOADS = opt.LOADS
TIMER = Path(__file__).with_name("runner")/"multifile_timing.txt"
PROTOCOL = repo_review.ENTRY_REVIEW_PROTOCOL


def external(path):
    data = imp.read(imp.checked(path),1024*1024)
    require(not imp.MATERIAL.search(data.decode("utf-8-sig")),"sensitive acceptance data")
    obj = decode_json(data)
    require(type(obj) is dict,"expected a JSON object")
    json.dumps(obj,allow_nan=False)
    return obj


def case(row,arity):
    require(type(row) is dict and set(row)=={"args","expected"} and type(row["args"]) is list
            and arity[0]<=len(row["args"])<=arity[1],"invalid case or entry arity")


def inputs(args,inv,info):
    cases = external(args.cases)
    require({"control","issue"}<=cases.keys()<={"control","issue","extra"})
    extra = cases.get("extra",[])
    require(type(extra) is list and len(extra)<=12,"at most 12 extra cases")
    rows = [cases["control"],cases["issue"],*extra]
    for row in rows:
        case(row,inv["arity"])
    require(len({digest(row["args"]) for row in rows})==len(rows),"duplicate correctness input")
    design = None
    if args.loads:
        design = external(args.loads)
        require(set(design)=={"target","loads"} and type(design["target"]) is str
                and design["target"]!=inv["entry"] and design["target"] in inv["reachable"]
                and design["target"] in info["reachable"],"select a shared reachable helper")
        loads = design["loads"]
        require(type(loads) is dict and set(loads)==set(LOADS),"missing performance protection")
        for name,row in loads.items():
            case(row,(0,64) if name=="function" else inv["arity"])
        require(len({digest(row["args"]) for row in loads.values()})==len(LOADS),"duplicate workloads")
    return cases,design


def jobs(inv,files,info,trial,cases):
    for side,meta,tree in (("baseline",inv,files),("trial",info,trial)):
        suite = [("tests",None),("control",cases["control"]),("issue",cases["issue"])]
        if side=="baseline":
            suite.append(("repeat",cases["issue"]))
        else:
            suite.extend((f"extra-{i}",row) for i,row in enumerate(cases.get("extra",[]),1))
        for name,row in suite:
            raw = baseline.packet(meta,tree,{"issue":row},"tests" if row is None else "issue")
            request = dict(side=side,action=name,stdin_sha256=sha256(raw).hexdigest())
            yield request,raw,meta,row


def project(meta,files):
    return dict(schema="project-timing-v1",entry=meta["entry"],
                files={path:files[path].decode("utf-8-sig") for key,path in meta["modules"].items()
                       if key not in meta["test_modules"]})


def plan_for(args,inv,bundle,steps,cases,design):
    return dict(schema="multifile-test-v1",entry=inv["entry"],tests=inv["tests"],protected=inv["protected"],
                inventory_sha256=args.expect,bundle_sha256=args.patch_expect,approved=bundle["edit"]+bundle["add"],
                cases_sha256=digest(cases),loads_sha256=digest(design),steps=[s[0] for s in steps],
                target=design["target"] if design else None,
                limits=dict(options=supervisor.OPTIONS,timing_options=docker.OPTIONS,wall_seconds=docker.WALL_SECONDS,
                            log_bytes=docker.OUTPUT_BYTES,protocol_bytes=docker.PROTOCOL_BYTES,image=docker.IMAGE),
                worker_sha256=sha256(supervisor.PROJECT_WORKER.encode()).hexdigest(),
                timer_sha256=sha256(TIMER.read_text("utf8").encode()).hexdigest(),
                protocol=PROTOCOL,collection=paired.PROTOCOL,clock="controller_roundtrip_ns",
                auto_apply=False,requests=0)


def paired_gate(plan,projects,design,probe,record,seen,live):
    workload = SimpleNamespace(timer=design["target"],
                               inputs={k:row["args"] for k,row in design["loads"].items()},
                               expected={k:row["expected"] for k,row in design["loads"].items()})
    args = (plan,projects,plan,probe["image_id"])
    for source in projects.values():
        job = opt._job(source,plan,workload)
        require(len(json.dumps(dict(source=job)).encode())<=docker.PROTOCOL_BYTES,"oversized timing request")
    counts,stats = {},{}
    for index,phase in enumerate(("calibration","retest")):
        if live:
            record.append(opt._run_series(phase,counts.copy(),*args,workload=workload))
        require(index<len(record),"missing paired stage")
        row = record[index]
        failed = row["failure"] is not None
        if failed or any(s.get("removed") is not True or s.get("clean_exit") is not True
                         for s in row["sides"].values()):
            require(row["phase"]==phase and len(record)==index+1 and
                    (not failed or type(row["failure"]) is str))
            return "inconclusive","measurement_failure",None
        opt._verify_series(row,phase,counts,*args,seen,workload=workload)
        samples = [s for s in row["samples"] if s["kind"]=="measure"]
        raw = []
        for first,second in zip(samples[::2],samples[1::2],strict=True):
            values = {s["side"]:s["ns"] for s in (first,second)}
            raw.append(dict(load=first["load"],pair=first["pair"],order=paired.head_to_head_order(first["pair"]),
                            incumbent_ns=values["base"],challenger_ns=values["test"]))
        stats[phase] = paired.head_to_head_statistics(raw,phase,loads=LOADS,protocol=PROTOCOL)
    require(len(record)==2,"unexpected measurement")
    intervals = repo_review._per_load_intervals(stats["retest"],PROTOCOL)
    choice = repo_review.decide_entry_review(stats["calibration"],stats["retest"],intervals)
    return choice["decision"],choice["reason"],dict(**stats,intervals=intervals,counts=counts,
                                                    failed=choice["failed_loads"])


def assess(plan,steps,projects,design,receipt,*,live=False):
    require(set(receipt)=={"probe","checks","sessions"})
    probe,checks,sessions = receipt["probe"],receipt["checks"],receipt["sessions"]
    seen,results = set(),[]
    require(type(checks) is list and type(sessions) is list,"invalid evidence envelope")
    timing,issue = None,None
    decision,reason = "inconclusive","runner_unavailable"
    correct = False
    if probe is not None:
        docker.validate_probe(probe)
        require(probe["status"]=="ready")
        for index,(request,raw,meta,expected) in enumerate(steps):
            if live:
                start = perf_counter_ns()
                event = supervisor.run(raw,probe["image_id"],project=True)
                checks.append(dict(request=request,event=event,elapsed_ns=perf_counter_ns()-start))
            require(index<len(checks),"truncated gate")
            record = checks[index]
            require(set(record)=={"request","event","elapsed_ns"} and record["request"]==request and
                    type(record["elapsed_ns"]) is int and record["elapsed_ns"]>0,"changed gate")
            event = record["event"]
            error,value,resource = baseline.observation(event,probe,seen)
            side,name = request["side"],request["action"]
            step = dict(side=side,action=name,elapsed_ns=record["elapsed_ns"],resource=resource,
                        removed=bool(event.get("instance")) and event.get("removed") is True and
                        event.get("cleanup_instance")==event.get("instance"),status="failed")
            results.append(step)
            if error:
                reason = error
                break
            if name=="tests":
                if digest(value)!=digest(dict(passed=True,ids=meta["tests"])):
                    decision,reason = "rejected",side+"_tests_failed"
                    break
                step["tests"] = len(meta["tests"])
            else:
                if not baseline.profile(meta,value):
                    reason = "invalid_profile"
                    break
                observed = digest(value["output"])
                match = observed==digest(expected["expected"])
                step.update(actual_sha256=observed,matched=match)
                if side=="baseline" and name in ("issue","repeat"):
                    if match or (issue and observed!=issue):
                        decision,reason = "rejected","no_stable_failure"
                        break
                    issue = observed
                    step["status"] = "expected_failure"
                    continue
                if not match:
                    decision,reason = "rejected",side+"_"+name+"_mismatch"
                    break
            step["status"] = "passed"
        else:
            correct = True
            if design:
                decision,reason,timing = paired_gate(plan,projects,design,probe,sessions,seen,live)
            else:
                decision,reason = "functional_only","not_measured"
    require(len(checks)==len(results) and (correct and design or not sessions),"unapproved extra phases")
    timers = [side for row in sessions for side in row["sides"].values()]
    clean = bool(probe and probe["probe_cleanup_verified"]) and all(s["removed"] for s in results)
    clean = clean and all(s.get("removed") is True and s.get("instance") for s in timers)
    return dict(schema="multifile-review-v1",plan_sha256=digest(plan),decision=decision,reason=reason,
                checks=results,functional=correct,timing=timing,requests=0,auto_apply=False,
                cleanup_verified=clean,containers=len(checks)+len(timers),
                unstarted=len(steps)-len(results))


def execute(args,inv,files,bundle,info,trial):
    from evolab.web import patch_review
    cases,design = inputs(args,inv,info)
    steps = list(jobs(inv,files,info,trial,cases))
    plan = plan_for(args,inv,bundle,steps,cases,design)
    projects = dict(baseline=project(inv,files),trial=project(info,trial))
    if args.operation=="review-patch":
        try:
            archive = patch_review.load(args.run,args.run_expect)
            receipt = decode_json(archive["receipts.json"])
            report = assess(plan,steps,projects,design,receipt)
            require(archive==patch_review.export(plan,report,receipt,bundle,files,trial),"review mismatch")
        except (TypeError,KeyError,AttributeError,IndexError,OverflowError) as exc:
            raise ValueError("invalid patch evidence") from exc
        print("verified",report["decision"],args.run_expect)
        return 0
    roots = [args.stage,args.patch,args.cases]+([args.loads] if args.loads else [])
    out = patch.outside(args.out,inv,*roots)
    out.mkdir(parents=True)
    patch.write(out/"plan.json",patch.encode(plan))
    with benchmark.exclusive():
        try:
            probe = supervisor.ready()
        except (docker.Unavailable,OSError,ValueError):
            probe = None
        receipt = dict(probe=probe,checks=[],sessions=[])
        report = assess(plan,steps,projects,design,receipt,live=True)
    imp.verify(args.stage,args.expect)
    patch.verify(args.patch,args.patch_expect,inv,files,args.expect)
    require(digest(inputs(args,inv,info))==digest((cases,design)),"changed acceptance")
    data = patch_review.export(plan,report,receipt,bundle,files,trial)
    for name,value in data.items():
        if name!="plan.json":
            patch.write(out/name,value)
    index = patch.encode(patch.hashes(data))
    patch.write(out/"index.json",index)
    print(report["decision"],report["reason"],"| index SHA-256",sha256(index).hexdigest())
    return 0 if report["decision"] in ("recommend_review","functional_only") else 2

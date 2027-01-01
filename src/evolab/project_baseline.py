"""Baseline and independent issue reproduction for generic, read-only snapshots."""
from hashlib import sha256
import json
from time import perf_counter_ns

from evolab import benchmark, project_import as imp, repo_execution
from evolab.contracts import digest
from evolab.evidence import decode_json, write_once
from evolab.project_scope import require
from evolab.runner import docker, supervisor

PHASES = ("tests","control","issue","repeat")
FILES = ("plan.json","receipts.json","report.json","report.md")


def cases_for(path,stage,inventory):
    path = imp.checked(path)
    require(not path.is_relative_to(imp.checked(stage)),"keep acceptance outside the snapshot")
    data = imp.read(path,65536)
    require(not imp.MATERIAL.search(data.decode("utf-8-sig")),"sensitive acceptance material")
    values = decode_json(data)
    require(type(values) is dict and set(values)=={"control","issue"},"expected control and issue")
    low,high = inventory["arity"]
    for row in values.values():
        require(type(row) is dict and set(row)=={"args","expected"} and type(row["args"]) is list
                and low<=len(row["args"])<=high, "invalid case or entry arity")
    require(digest(values["control"]["args"])!=digest(values["issue"]["args"]),"use distinct inputs")
    json.dumps(values,allow_nan=False)
    return values


def packet(inv,files,cases,phase):
    tests = phase=="tests"
    selected = {path:files[path].decode("utf-8-sig") for key,path in sorted(inv["modules"].items())
                if tests or key not in inv["test_modules"]}
    job = dict(files=selected)
    if tests:
        job.update(action="tests",tests=sorted({k.rsplit(".",2)[0] for k in inv["tests"]}))
    else:
        case = cases["control" if phase=="control" else "issue"]
        job.update(action="profile",entry=inv["entry"],args=case["args"],targets=inv["reachable"])
    raw = json.dumps(job,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()
    require(len(raw)<=docker.PROTOCOL_BYTES)
    return raw


def plan_for(inv,token,cases,packets):
    return dict(schema="project-baseline-v1",inventory_sha256=token,cases_sha256=digest(cases),
                entry=inv["entry"],tests=inv["tests"],calls=inv["calls"],test_links=inv["test_links"],
                test_reach=inv["test_reach"],protected=inv["protected"],scope=inv["scope"],
                image=docker.IMAGE,options=supervisor.OPTIONS,
                worker_sha256=sha256(supervisor.PROJECT_WORKER.encode()).hexdigest(),
                steps=[dict(phase=key,request_sha256=sha256(raw).hexdigest()) for key,raw in packets.items()],
                auto_apply=False,requests=0)


def observation(event,probe,seen):
    try:
        reason,body = repo_execution._envelope(event,probe["image_id"])
        if reason:
            return reason,None,None
        if event["instance"] in seen or event["name"] in seen:
            return "reused_instance",None,None
        seen.update((event["instance"],event["name"]))
        resources = repo_execution._resources(body["before"],body["after"],probe["limits"])
        reply = body["response"]
        if type(reply) is not dict or reply.get("status")!="ok" or set(reply)!={"status","value"}:
            return "worker_error",None,resources
        return None,reply["value"],resources
    except (KeyError,TypeError,ValueError,AttributeError,OverflowError,RecursionError):
        return "invalid_evidence",None,None


def profile(inv,value):
    if (type(value) is not dict or set(value)!={"output","rows"} or type(value["rows"]) is not list
            or len(value["rows"])!=len(inv["reachable"])):
        return False
    for name,row in zip(inv["reachable"],value["rows"]):
        if (type(row) is not dict or set(row)!={"target","calls","own_ns","total_ns"}
                or row["target"]!=name or any(type(row[k]) is not int or row[k]<0
                                             for k in ("calls","own_ns","total_ns"))
                or row["own_ns"]>row["total_ns"] or not row["calls"] and row["total_ns"]
                or name==inv["entry"] and (not row["calls"] or not row["total_ns"])):
            return False
    return True


def assess(inv,cases,plan,packets,receipt,*,live=False):
    probe = receipt["probe"]
    records = receipt["events"]
    steps, seen, failures, rows = [],set(),[],[]
    status,reason = "blocked","runner_unavailable"
    if probe:
        docker.validate_probe(probe)
        require(probe["status"]=="ready")
        for i,phase in enumerate(PHASES):
            if live:
                start = perf_counter_ns()
                event = supervisor.run(packets[phase],probe["image_id"],project=True)
                records.append(dict(**plan["steps"][i],event=event,elapsed_ns=perf_counter_ns()-start))
            require(i<len(records),"missing phase")
            record = records[i]
            event = record["event"]
            require(type(record["elapsed_ns"]) is int and record["elapsed_ns"]>0 and
                    record==dict(**plan["steps"][i],event=event,elapsed_ns=record["elapsed_ns"]),
                    "phase mismatch")
            reason,value,resources = observation(event,probe,seen)
            step = dict(phase=phase,elapsed_ns=record["elapsed_ns"],resources=resources,
                        removed=event.get("removed") is True and bool(event.get("instance"))
                                and event.get("instance")==event.get("cleanup_instance"))
            steps.append(step)
            if reason:
                break
            if phase=="tests":
                if value!=dict(passed=True,ids=inv["tests"]) or value["passed"] is not True:
                    reason = "original_tests_failed"
                    break
                step["passed"] = len(inv["tests"])
                continue
            if not profile(inv,value):
                reason = "invalid_profile"
                break
            expected = cases["control" if phase=="control" else "issue"]["expected"]
            actual = value["output"]
            match = digest(actual)==digest(expected)
            step.update(matches=match,actual_sha256=digest(actual))
            if phase=="control" and not match:
                reason = "control_mismatch"
                break
            if phase=="issue" and match:
                status,reason = "not_reproduced","issue_passed"
                break
            if phase!="control":
                failures.append(actual)
                if len(failures)==2 and digest(actual)!=digest(failures[0]):
                    reason = "unstable_issue"
                    break
                rows = value["rows"]
        else:
            status,reason = "reproduced","repeatable_output_mismatch"
    require(len(steps)==len(records) and set(receipt)=={"probe","events"},"unexpected extra evidence")
    confirmed = status=="reproduced"
    hotspots = sorted((dict(row,path=inv["modules"][row["target"].split(":")[0]],
                            lines=inv["lines"][row["target"]]) for row in rows if row["calls"]),
                      key=lambda row:(-row["own_ns"],row["target"])) if confirmed else []
    return dict(schema="project-result-v1",status=status,reason=reason,entry=inv["entry"],
                plan_sha256=digest(plan),tests=inv["tests"],steps=steps,
                elapsed_ns=sum(s["elapsed_ns"] for s in steps),not_started=list(PHASES[len(steps):]),
                scope=inv["scope"] if confirmed else [],protected=inv["protected"],hotspots=hotspots,
                counterexample=dict(cases["issue"],actual=failures[0]) if confirmed else None,
                validation=["复跑全部原测试并核对成功 ID","核对入口对照输出","独立问题输入应连续两次符合预期",
                            "核对受保护文件摘要与原件一致"] if confirmed else [],
                auto_apply=False,requests=0)


def render(report):
    lines = ["# 项目基线复查","",f"入口 `{report['entry']}`",
             f"结论 `{report['status']}` · `{report['reason']}`",
             "","## 验证阶段",""]
    for row in report["steps"]:
        lines.append(f"- {row['phase']}　{row['elapsed_ns']/1e6:.2f} ms　清理确认 {row['removed']}")
    lines.extend(["","## 原测试","",*["- "+k for k in report["tests"]],
                  "","## 受保护文件","",*["- "+p for p in report["protected"]]])
    if report["counterexample"]:
        lines.extend(["","## 已复现的输出偏差",""])
        for key,value in report["counterexample"].items():
            lines.append("    "+key+" = "+json.dumps(value,ensure_ascii=False))
        lines.extend(["","## 入口可达范围及问题复测热点",""," / ".join(report["scope"]),
                      "","按最后一次复现的自身耗时排序，仅供定位，不代表性能改进。",""])
        for row in report["hotspots"]:
            lines.append(f"- {row['target']}　{row['path']} 第 {row['lines'][0]} 行　"
                         f"{row['calls']} 次　自身 {row['own_ns']} ns　累计 {row['total_ns']} ns")
        lines.extend(["","## 后续验证计划","",*["- "+x for x in report["validation"]]])
    lines.extend(["","没有生成补丁或改写原件。调用链与原测试关联见 plan.json。",""])
    return "\n".join(lines).encode()


def inventory(folder):
    return {name:sha256(imp.read(folder/name,24*1024*1024)).hexdigest() for name in FILES}


def execute(args):
    inv,files = imp.verify(args.stage,args.expect)
    cases = cases_for(args.cases,args.stage,inv)
    packets = {phase:packet(inv,files,cases,phase) for phase in PHASES}
    plan = plan_for(inv,args.expect,cases,packets)
    if args.operation=="check-baseline":
        out = imp.checked(args.run)
        require({p.name for p in out.iterdir()}=={*FILES,"index.json"})
        data = imp.read(out/"index.json")
        require(sha256(data).hexdigest()==args.run_expect and decode_json(data)==inventory(out),
                "modified run or wrong external digest")
        def saved(name):
            return decode_json(imp.read(out/name,24*1024*1024))
        try:
            require(digest(saved("plan.json"))==digest(plan),"baseline input changed")
            report = assess(inv,cases,plan,packets,saved("receipts.json"))
            require(digest(saved("report.json"))==digest(report) and
                    imp.read(out/"report.md",24*1024*1024)==render(report),"result changed")
        except (TypeError,KeyError,IndexError,AttributeError,OverflowError) as exc:
            raise ValueError("invalid baseline evidence") from exc
        print("verified",report["status"],args.run_expect)
        return 0
    out = imp.separate(args.out,args.stage,args.cases)
    require(all(imp.location(path)!=inv["source_guard"] for path in (out,*out.parents)),
            "output inside source snapshot")
    out.mkdir(parents=True)
    write_once(out/"plan.json",plan)
    with benchmark.exclusive():
        try:
            probe = supervisor.ready()
        except (docker.Unavailable,OSError,ValueError):
            probe = None
        receipt = dict(probe=probe,events=[])
        report = assess(inv,cases,plan,packets,receipt,live=True)
    imp.verify(args.stage,args.expect)
    require(digest(cases_for(args.cases,args.stage,inv))==digest(cases),"changed acceptance")
    write_once(out/"receipts.json",receipt,compact=True)
    write_once(out/"report.json",report)
    with (out/"report.md").open("xb") as stream:
        stream.write(render(report))
    write_once(out/"index.json",inventory(out))
    token = sha256(imp.read(out/"index.json")).hexdigest()
    print(report["status"],report["reason"],"| index SHA-256",token)
    return {"reproduced":0,"not_reproduced":1,"blocked":2}[report["status"]]

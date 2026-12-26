"""Pinned order-report optimization with isolated correctness, control and retest."""
import argparse
import ast
from html import escape
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import random
import re
from statistics import median, quantiles, geometric_mean
from tempfile import TemporaryDirectory
from uuid import uuid4

from evolab import benchmark, repo_execution as execution, repo_isolation as iso, repo_patch
from evolab import repo_validation as validation, repository
from evolab.contracts import digest
from evolab.evaluator.paired import PROTOCOL, order, repeats
from evolab.evidence import write_once
from evolab.runner import docker, session, supervisor

LOADS=("function","report","sparse_queries","repeated_queries")
PHASES=("calibration","screen","retest")
TIMER=Path(__file__).with_name("runner")/"repo_timing.txt"


def configure(actions):
    for op in ("plan-optimization","run-optimization","review-optimization"):
        p=actions.add_parser(op,allow_abbrev=False)
        p.add_argument("snapshot",type=Path)
        p.add_argument("--stage",required=True,type=Path)
        p.add_argument("--wheel",required=True,type=Path)
        if op=="plan-optimization":
            p.add_argument("--candidate",type=Path,help="optional manual replacement for the sample")
        else:
            p.add_argument("--record",type=Path,required=True)
            p.add_argument("--expect",required=True)
        if op=="review-optimization":
            p.add_argument("--run",type=Path,required=True)
            p.add_argument("--run-expect",required=True)
            p.add_argument("--report",type=Path)
        else:
            p.add_argument("--out",type=Path,required=True)


def propose(root):
    """Recognize an exact pure counting comprehension in the pinned inventory."""
    inv,members=repository._snapshot(root)
    if inv["manifest_sha256"]!=iso.MANIFEST_SHA256:
        raise ValueError("unsupported project for counting rewrite")
    path,name=iso.TARGET.split(":")
    source=members[path].decode("utf8")
    fn=repo_patch._function(ast.parse(source),name)
    items,queries=[arg.arg for arg in fn.args.args]
    pattern=ast.parse(f"return [sum(item == target for item in {items}) for target in {queries}]")
    if len(fn.body)!=1 or ast.dump(fn.body[0])!=ast.dump(pattern.body[0]):
        raise ValueError("counting rule does not match")
    header=source.splitlines()[fn.lineno-1]
    return (header+"\n"
            "    frequencies = {}\n"
            f"    for key in {items}:\n"
            "        frequencies[key] = frequencies[key] + 1 if key in frequencies else 1\n"
            f"    return [frequencies[q] if q in frequencies else 0 for q in {queries}]\n").encode()


def inputs():
    orders=[i%300 for i in range(4096)]
    return dict(function=[orders,list(range(320))+[0,0]],report=None,
                sparse_queries=[orders,list(range(-2,30))],
                repeated_queries=[orders,[0,1,299,300]*64])


def _oracle(load):
    pair=inputs()[load]
    if pair is None:
        return 4096+2*14
    xs,queries=pair
    return [xs.count(q) for q in queries]


def _design(plan,method):
    return dict(schema="order-optimization-v1",origin=method,scope="sample_only",
                correctness_plan=digest(plan),target=plan["target"],load_names=list(LOADS),
                input_sha256=digest(inputs()),oracle_sha256=digest([_oracle(k) for k in LOADS]),
                protocol=PROTOCOL,primary=["function","report"],control="same_source",
                timer_sha256=sha256(TIMER.read_text("utf8").encode()).hexdigest(),
                options=docker.OPTIONS,clock="controller_roundtrip_ns",adopt_automatically=False)


def _outside(out,*roots):
    out=out.absolute()
    for parent in (*out.parents,out):
        repository._check_path(parent)
    if any(out.resolve().is_relative_to(root.resolve()) for root in roots):
        raise ValueError("separate output required")
    out.mkdir(parents=True,exist_ok=False)


def _prepare(args):
    candidate=iso._file(args.candidate) if args.candidate else propose(args.snapshot)
    data=iso.prepare(args.snapshot,args.stage,candidate,args.wheel)
    method="manual" if args.candidate else "counting_rule_v1"
    design=_design(data["plan.json"],method)
    _outside(args.out,args.snapshot,args.stage)
    validation.save(args.out/"correctness",data,args.snapshot,args.stage)
    write_once(args.out/"design.json",design)
    print(digest(design))


def _load(args):
    folder=args.record.absolute()
    for path in (*folder.parents,folder):
        repository._check_path(path)
    repository._exact_tree(folder,["design.json",*("correctness/"+n for n in iso.FILES)])
    design=execution._read(folder,"design.json")
    if digest(design)!=args.expect or design["origin"] not in ("manual","counting_rule_v1"):
        raise ValueError("unexpected optimization registration")
    sub=argparse.Namespace(snapshot=args.snapshot,stage=args.stage,record=folder/"correctness",
                           wheel=args.wheel,expect=design["correctness_plan"])
    plan,projects=execution._prepare(sub)
    if (digest(_design(plan,design["origin"]))!=args.expect or
            design["origin"]=="counting_rule_v1" and
            sha256(propose(args.snapshot)).hexdigest()!=plan["replacement_sha256"]):
        raise ValueError("changed optimization design")
    return design,plan,projects


def _rollback(plan,projects):
    """Physically patch and undo in a private copy. Never import these files."""
    change=plan["change"]
    module=plan["target"][0]
    before=projects["baseline"]["modules"][module].encode()
    after=projects["trial"]["modules"][module].encode()
    a,b,c=(change[k] for k in ("start","old_end","new_end"))
    with TemporaryDirectory() as td:
        base=Path(td)
        for key,text in projects["baseline"]["modules"].items():
            (base/(key+".py")).write_bytes(text.encode())
        path=base/change["path"]
        hashes=[]
        for old,lo,hi,insert,expected in [(before,a,b,after[a:c],after),(after,a,c,before[a:b],before)]:
            observed=path.read_bytes()
            if observed!=old:
                raise ValueError("patch preimage mismatch")
            path.write_bytes(observed[:lo]+insert+observed[hi:])
            if path.read_bytes()!=expected:
                raise ValueError("patch application mismatch")
            hashes.append(sha256(expected).hexdigest())
        if hashes!=[change["after"],change["restored"]] or change["restored"]!=change["before"]:
            raise ValueError("rollback digest mismatch")
        return dict(before=change["before"],applied=hashes[0],restored=hashes[1])


def _summarize(loads,phase):
    stats={}
    for name in LOADS:
        ratios=loads[name]
        if len(ratios)!=PROTOCOL["pairs"][phase]:
            raise ValueError("missing timing pairs")
        q1,m,q3=quantiles(ratios,n=4,method="inclusive")
        stats[name]=dict(median=m,relative_iqr=(q3-q1)/m,ratios=ratios)
    out=dict(loads=stats,G=geometric_mean(row["median"] for row in stats.values()),
             worst=min(row["median"] for row in stats.values()))
    if phase=="retest":
        rng=random.Random(PROTOCOL["seed"])
        draws={name:[] for name in LOADS}
        aggregate=[]
        for _ in range(PROTOCOL["resamples"]):
            for name in LOADS:
                draws[name].append(median(rng.choices(loads[name],k=len(loads[name]))))
            aggregate.append(geometric_mean(samples[-1] for samples in draws.values()))
        def bounds(samples):
            cuts=quantiles(samples,n=1000,method="inclusive")
            return [cuts[24],cuts[974]]
        out["interval"]=bounds(aggregate)
        for name in LOADS:
            stats[name]["interval"]=bounds(draws[name])
    return out


def _stable(series):
    lo,hi=PROTOCOL["noise_range"]
    return all(lo<=s["median"]<=hi and s["relative_iqr"]<=PROTOCOL["max_relative_iqr"]
               for s in series["loads"].values())


def _decision(series):
    for name in ("function","report"):
        s=series["loads"][name]
        if s["median"]<PROTOCOL["min_geomean"] or s["interval"][0]<=1:
            return "keep_original",name+"_insufficient"
    if series["worst"]<PROTOCOL["min_per_load"]:
        return "keep_original","guard_regression"
    if series["G"]<PROTOCOL["min_geomean"] or series["interval"][0]<=1:
        return "keep_original","overall_insufficient"
    return "recommend_review",None


def _job(project,plan,workload=None):
    if workload is None:
        return dict(project=project,target=plan["target"],inputs=inputs())
    return dict(project=project,target=workload.timer,inputs=workload.inputs)


def _series(phase,counts,trace,clients=None,*,workload=None):
    """The same state machine emits and checks the exact sequence of calls."""
    cursor=0
    ratios={}
    for name in LOADS:
        expected=_oracle(name) if workload is None else workload.expected[name]
        def one(side,kind,pair,n):
            nonlocal cursor
            key=dict(load=name,side=side,kind=kind,pair=pair,repeats=n)
            if clients is not None:
                values,ns=clients[side].request(dict(load=name,repeats=n))
                trace.append(dict(**key,ns=ns,output=digest(values)))
            if cursor>=len(trace):
                raise ValueError("truncated repository timing")
            row=trace[cursor]
            cursor+=1
            ns=row["ns"]
            if (type(ns) is not int or not 0<ns<=docker.WALL_SECONDS*10**9 or
                    digest(row)!=digest(dict(**key,ns=ns,output=digest([expected]*n)))):
                raise ValueError("invalid timed output, duration or step")
            return ns
        if phase=="calibration":
            counts[name]=repeats(one("base","pilot",-1,1))
        ratios[name]=[]
        warmups=PROTOCOL["warmups"]
        for i in range(warmups+PROTOCOL["pairs"][phase]):
            kind="warmup" if i<warmups else "measure"
            j=i if i<warmups else i-warmups
            times={s:one(s,kind,j,counts[name]) for s in order(j)}
            if kind=="measure":
                ratios[name].append(times["base"]/times["test"])
    if cursor!=len(trace):
        raise ValueError("extra timing steps")
    return _summarize(ratios,phase)


def _run_series(phase,counts,plan,projects,design,image,*,workload=None):
    row=dict(phase=phase,sides={},samples=[],failure=None)
    try:
        with ExitStack() as stack:
            clients={}
            for side in ("base","test"):
                key="baseline" if phase=="calibration" or side=="base" else "trial"
                job=_job(projects[key],plan,workload)
                name="evolab-repotime-"+uuid4().hex
                receipt=dict(name=name,image=image,worker=design["timer_sha256"],job=digest(job),
                             instance=None,clean_exit=False,removed=False)
                row["sides"][side]=receipt
                clients[side]=stack.enter_context(session._attached(job,name,[],None,repository_receipt=receipt))
            _series(phase,counts,row["samples"],clients,workload=workload)
    except (docker.Unavailable,session.Rejected,OSError,ValueError) as exc:
        row["failure"]=type(exc).__name__
        if workload is not None and isinstance(exc,session.Rejected):
            row["failure"]=exc.code
    return row


def _verify_series(row,phase,counts,plan,projects,design,image,seen,*,workload=None):
    if (set(row)!={"phase","sides","samples","failure"} or row["phase"]!=phase
            or set(row["sides"])!={"base","test"} or row["failure"] is not None):
        raise ValueError("incomplete measurement")
    for side,item in row["sides"].items():
        key="baseline" if phase=="calibration" or side=="base" else "trial"
        name,cid=item["name"],item["instance"]
        expected=dict(name=name,image=image,worker=design["timer_sha256"],job=digest(_job(projects[key],plan,workload)),
                      instance=cid,clean_exit=True,removed=True)
        if (not re.fullmatch("evolab-repotime-[0-9a-f]{32}",name) or not supervisor.ID.fullmatch(cid)
                or name in seen or cid in seen or digest(item)!=digest(expected)):
            raise ValueError("timing session identity or cleanup mismatch")
        seen.update([name,cid])
    return _series(phase,counts,row["samples"],workload=workload)


def _assess(folder,design,plan,projects,gate,live):
    status,reason="rejected",gate["reason"]
    evidence=dict(design=digest(design),correctness=gate["evidence_sha256"])
    phases={}
    counts={}
    seen=set()
    clean=gate["cleanup_verified"]
    if gate["status"]=="sample_correctness_passed":
        image=execution._read(folder/"gate","binding.json")["doctor"]["image_id"]
        for phase in PHASES:
            if live:
                row=_run_series(phase,counts,plan,projects,design,image)
                write_once(folder/(phase+".json"),row)
            row=execution._read(folder,phase+".json")
            evidence[phase]=digest(row)
            if row["failure"] is not None:
                status,reason="inconclusive","measurement_failure"
                clean=False
                break
            series=_verify_series(row,phase,counts,plan,projects,design,image,seen)
            phases[phase]=series
            if phase=="calibration" and not _stable(series):
                status,reason="inconclusive","noise_stop"
                break
            if phase=="retest":
                status,reason=_decision(series)
    rollback=_rollback(plan,projects)
    evidence["rollback"]=digest(rollback)
    return dict(schema="order-optimization-result-v1",scope="pinned_sample",origin=design["origin"],
                status=status,reason=reason,case_index=gate["case_index"],correctness=gate["status"],
                evidence=evidence,evidence_sha256=digest(evidence),repeats=counts,phases=phases,
                rollback=rollback,cleanup_verified=clean,source_modified=False,adopted=False)


def _run(args,design,plan,projects):
    folder=args.out.absolute()
    with benchmark.exclusive():
        _outside(folder,args.snapshot,args.stage,args.record)
        target=folder/"gate"
        target.mkdir()
        binding=execution._binding(plan,supervisor.ready())
        write_once(target/"binding.json",binding)
        gate=execution.assess(plan,projects,binding,out=target)
        write_once(target/"result.json",gate)
        verified=execution.replay(plan,projects,target,gate["evidence_sha256"])
        report=_assess(folder,design,plan,projects,verified,True)
        write_once(folder/"result.json",report)
        return report["evidence_sha256"]


def _review(folder,expected,design,plan,projects):
    folder=folder.absolute()
    for p in (*folder.parents,folder):
        repository._check_path(p)
    result=execution._read(folder,"result.json")
    gate=execution.replay(plan,projects,folder/"gate",result["evidence"]["correctness"])
    rebuilt=_assess(folder,design,plan,projects,gate,False)
    names=["result.json","gate/binding.json","gate/result.json"]
    names.extend("gate/"+str(i)+".json" for i in range(gate["phases"]))
    names.extend(p+".json" for p in PHASES if p in rebuilt["evidence"])
    repository._exact_tree(folder,names)
    if digest(result)!=digest(rebuilt) or rebuilt["evidence_sha256"]!=expected:
        raise ValueError("optimization evidence mismatch")
    return rebuilt


def _page(report,args,plan):
    output=args.report
    if output.suffix.lower()!=".html" or any(output.resolve().is_relative_to(root.resolve())
            for root in (args.run,args.snapshot,args.record,args.stage)):
        raise ValueError("new HTML report outside the evidence required")
    patch=repository._read(args.record/"correctness","patch.diff")
    if sha256(patch).hexdigest()!=plan["change"]["unified_sha256"]:
        raise ValueError("patch changed during export")
    status={"recommend_review":"建议人工复核","rejected":"正确性拒绝",
            "keep_original":"保留原版","inconclusive":"证据不足，保留原版"}[report["status"]]
    labels=dict(function="纯函数",report="端到端报表",sparse_queries="少量查询",repeated_queries="重复查询")
    sections=[]
    for key,phase in report["phases"].items():
        name={"calibration":"同版控制","screen":"初筛","retest":"复测"}[key]
        rows=[]
        for load,s in phase["loads"].items():
            bounds=" – ".join(f"{v:.3f}×" for v in s.get("interval",[])) or "—"
            raw=" · ".join(f"{r:.3f}" for r in s["ratios"])
            rows.append(f'<details><summary>{labels[load]}　<b>{s["median"]:.3f}×</b>　'
                        f'相对 IQR {s["relative_iqr"]:.1%}　区间 {bounds}</summary>{raw}</details>')
        sections.append(f'<section><h2>{name} · G {phase["G"]:.3f}×</h2>'+''.join(rows)+'</section>')
    method="计数规则生成" if report["origin"]=="counting_rule_v1" else "手写输入"
    reason=escape(str(report["reason"] or "正确性与复测均通过"))
    point=report["case_index"]
    if point is not None:
        reason+=f"　首个差异在第 {point+1} 个用例"
    rows="".join(sections) or "<section>未产生有效计时结果。</section>"
    doc=f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
    <title>EvoLab · 订单统计样例</title><style>
    body{{background:#f4f5ee;color:#173d32;margin:4% auto;padding:0 5%;max-width:920px;font:16px/1.7 system-ui}}
    header,section{{padding:20px 25px;background:white;border-radius:14px;margin:15px 0}}
    header,pre{{background:#133e31;color:#eaf5e6}}h1,h2{{margin:5px 0;font-size:24px}}h1{{color:#d3f89b;font-size:32px}}
    details{{padding:9px 0;border-top:1px solid #e4ebdf;font-size:14px}}summary{{cursor:pointer}}
    pre{{padding:18px;border-radius:10px;overflow:auto;font-size:14px}}small{{overflow-wrap:anywhere}}
    </style><b>EvoLab　 /　仓库优化　 /　订单统计样例</b>
    <header>{method}　·　inventory_counts.py → count_orders<h1>{status}</h1>{reason}</header>
    <p>样例限定 · 人工复核后才能考虑应用。已在临时副本验证应用与撤销，原项目未写回。</p>
    {rows}<section><h2>函数体差异</h2><pre>{escape(patch.decode("utf8"))}</pre>
    <small>原件与撤销后摘要　{report["rollback"]["before"]}<br>证据摘要　{report["evidence_sha256"]}</small></section>
    <small>展开负载查看逐对耗时比。计时包含容器往返与编解码。初筛不足以判定采用。复测区间按各组配对比重采样。</small></html>"""
    with output.open("x",encoding="utf8",newline="\n") as file:
        file.write(doc)


def execute(args):
    try:
        if args.operation=="plan-optimization":
            _prepare(args)
            return 0
        design,plan,projects=_load(args)
        if args.operation=="run-optimization":
            folder=args.out
            head=_run(args,design,plan,projects)
            design,plan,projects=_load(args)
        else:
            folder=args.run
            head=args.run_expect
        report=_review(folder,head,design,plan,projects)
        if getattr(args,"report",None):
            _page(report,args,plan)
    except (TypeError,KeyError,IndexError,AttributeError,ArithmeticError) as exc:
        raise ValueError("invalid optimization evidence") from exc
    print(json.dumps(report,indent=2))
    return 0 if report["status"]=="recommend_review" else 2

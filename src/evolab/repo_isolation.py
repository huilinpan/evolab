"""Offline correctness plan and synthetic supervisor receipts. No process launcher."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from evolab import preparation, repo_patch, repo_validation as rv, repository
from evolab.contracts import Contract, Natural, digest
from evolab.evidence import decode_json

# This oracle describes one reviewed public workload. It must never be inferred
# from a function name or applied to another repository with a similar signature.
MANIFEST_SHA256 = "47df375dd621be7a33e7401626350da372b233c8f037f76396bdfd09274d2042"
TARGET = "inventory_counts.py:count_orders"
FILES = {"plan.json","replacement.txt","patch.diff","example-trace.json"}
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Instance = Annotated[str, Field(pattern=r"^sim-[a-zA-Z0-9-]{1,64}$")]


class Receipt(Contract):
    ordinal: Natural
    request_sha256: Hash
    instance: Instance
    cleanup_instance: Instance
    removed: bool
    state_read: bool
    timed_out: bool
    oom_killed: bool
    exit_code: Annotated[int, Field(ge=0, le=255)] | None
    log_bytes: Natural
    protocol: str


class Trace(Contract):
    version: Literal["repo-supervisor-simulation-v1"]
    origin: Literal["synthetic"]
    plan_sha256: Hash
    receipts: Annotated[list[Receipt], Field(min_length=1, max_length=len(rv.PHASES))]


def configure(actions):
    for name in ("prepare-isolation", "check-isolation"):
        parser = actions.add_parser(name, allow_abbrev=False, help="offline correctness plan for repo-sample")
        parser.add_argument("snapshot", type=Path)
        parser.add_argument("--stage", type=Path, required=True)
        parser.add_argument("--wheel", type=Path, required=True)
        if name == "prepare-isolation":
            parser.add_argument("--candidate", type=Path, required=True)
            parser.add_argument("--out", type=Path, required=True)
        else:
            parser.add_argument("--record", type=Path, required=True)
            parser.add_argument("--expect", required=True, help="independently retained plan digest")
            parser.add_argument("--trace", type=Path, help="additional synthetic supervisor trace only")
            parser.add_argument("--trace-expect", help="independently retained trace digest")


def cases():
    # Include repeated and absent queries, signed values, empty inputs, and
    # reversed order. The reference uses a histogram, independent of the patch.
    extra = []
    for n in (0,1,2,7,31,128,257,1024):
        values = [(i*i + 3*i + n) % 19 - 9 for i in range(n)]
        queries = [-10,0,-7,9,10,0,-9,9]
        extra.extend([[values,queries],[values[::-1],queries[::-1]]])
    return rv.CASES + extra + [[[2**50,-2**50,2**50],[-2**50,0,2**50]], [list(range(64)),[]]]


def _oracle(inputs):
    outputs = []
    for values, queries in inputs:
        counts = Counter(values)
        outputs.append([counts[q] for q in queries])
    # render_report queries every product once plus two extra lookups of zero.
    orders = Counter(i % 300 for i in range(4096))
    return dict(outputs=outputs, workload=sum(orders.values())+2*orders[0],
                tests=[dict(module="test_counts",tests=3,passed=True)])


def prepare(root, stage, replacement, wheel):
    staged = repository.stage(root,stage,verify=True)
    if staged["inventory"]["manifest_sha256"] != MANIFEST_SHA256:
        raise ValueError("no approved correctness oracle for this snapshot")
    meta, patch, projects = repo_patch.build(root,stage,TARGET,replacement)
    if meta["stage_sha256"] != digest(staged):
        raise ValueError("stage changed during isolation planning")
    inputs = cases()
    oracle = _oracle(inputs)
    plan = dict(version="repo-isolation-plan-v1", scope="sample_correctness_only",
                package=preparation.package(wheel), isolation=rv.isolation(), **meta,
                contract_cases=inputs, oracle_sha256=digest(oracle), tests=projects["baseline"]["tests"],
                executed=False, timing_enabled=False, adoption_enabled=False, dispatch_enabled=False)
    # Commit to exact wire bytes and ordered actions. Do not send the oracle,
    # host wheel, paths, both versions, or expected values to a worker.
    binding = digest(plan)
    steps = []
    for i,(side,action) in enumerate(rv.PHASES):
        job = rv.packet(plan,projects,i)
        payload = json.dumps(job,ensure_ascii=True,separators=(",",":"),allow_nan=False).encode()
        request = digest([binding,i,side,action,sha256(payload).hexdigest()])
        steps.append(dict(ordinal=i,side=side,action=action,request_sha256=request,
                          stdin_bytes=len(payload),stdin_sha256=sha256(payload).hexdigest()))
    plan["steps"] = steps
    return {"plan.json":plan,"patch.diff":patch.encode(),"replacement.txt":replacement,
            "example-trace.json":example(plan)}


def example(plan):
    """Construct a positive, explicitly simulated receipt stream with no source evaluation."""
    rows = []
    for step in plan["steps"]:
        i, action = step["ordinal"], step["action"]
        instance = f"sim-phase-{i}"
        if action=="tests":
            value = [dict(module="test_counts",tests=3,passed=True)]
        elif action=="contract":
            value = [[a.count(q) for q in b] for a,b in plan["contract_cases"]]
        else:
            value = sum(1 + 2*(i % 300 == 0) for i in range(4096))
            if action=="profile":
                value = dict(output=value,rows=[dict(target=plan["target"],calls=1,own_ns=1,cumulative_ns=1)])
        rows.append(dict(ordinal=i,request_sha256=step["request_sha256"],instance=instance,
                         cleanup_instance=instance,removed=True,state_read=True,timed_out=False,
                         oom_killed=False,exit_code=0,log_bytes=0,
                         protocol=json.dumps(dict(status="ok",value=value),separators=(",",":"))))
    return dict(version="repo-supervisor-simulation-v1",origin="synthetic",plan_sha256=digest(plan),
                receipts=rows)


def _process(row, limits):
    # Supervisor evidence has precedence over any purported successful result.
    if not row.removed or row.cleanup_instance != row.instance:
        return "cleanup_unverified"
    if not row.state_read:
        return "state_unavailable"
    if row.timed_out:
        return "timeout"
    if row.exit_code is None or (row.oom_killed and row.exit_code == 0):
        return "inconsistent_exit"
    if row.oom_killed:
        return "memory_limit"
    if row.exit_code:
        return "runtime_error"
    if row.log_bytes > limits["log_bytes"]:
        return "output_limit"
    if len(row.protocol.encode()) > limits["protocol_bytes"]:
        return "protocol_limit"
    return None


def _correctness(plan, step, protocol, seen, oracle):
    side, action = step["side"],step["action"]
    job = dict(action=action,project=dict(tests=plan["tests"]),cases=plan["contract_cases"])
    try:
        reply = decode_json(protocol.encode())
        reason = rv._decide(plan,job,side,reply,seen)
    except (ValueError, RecursionError):
        return "protocol_error", None
    if reason and reason != "behavior_changed":
        return reason, None
    value = reply["value"]
    if action=="tests" and value != oracle["tests"]:
        return "test_inventory_changed", None
    if action=="contract":
        for i,(got,expected) in enumerate(zip(value,oracle["outputs"],strict=True)):
            if got != expected:
                return side+"_oracle_mismatch", i
    if action in ("profile","workload"):
        output = value["output"] if action=="profile" else value
        if output != oracle["workload"]:
            return "workload_oracle_mismatch", None
    return reason, None


def assess(plan, trace):
    """Only called with a freshly rebuilt plan. Never promote a trace to a measurement."""
    try:
        stream = Trace.model_validate(trace, strict=True)
    except ValidationError as exc:
        raise ValueError("invalid synthetic supervisor receipt") from exc
    if stream.plan_sha256 != digest(plan):
        raise ValueError("supervisor trace belongs to another plan")
    oracle = _oracle(plan["contract_cases"])
    if digest(oracle) != plan["oracle_sha256"]:
        raise ValueError("correctness oracle drift")
    seen, instances = {}, set()
    reason = case = None
    for i,row in enumerate(stream.receipts):
        step = plan["steps"][i]
        if reason:
            raise ValueError("receipt after terminal failure")
        if (i != row.ordinal or row.instance in instances
                or row.request_sha256 != step["request_sha256"]):
            raise ValueError("out-of-order, repeated or unrelated receipt")
        instances.add(row.instance)
        reason = _process(row,plan["isolation"])
        if not reason:
            reason,case = _correctness(plan,step,row.protocol,seen,oracle)
    if not reason and len(instances) != len(plan["steps"]):
        raise ValueError("premature end of supervisor trace")
    return dict(origin="synthetic", state="blocked", plan_sha256=digest(plan),
                trace_sha256=digest(trace), phases=len(instances), cases=len(plan["contract_cases"]),
                simulation="stopped" if reason else "complete", reason=reason, case_index=case,
                stopped_at=row.ordinal if reason else None, executed=False, score=None, measurements=[],
                dispatch_enabled=False, timing_enabled=False, adoption_enabled=False,
                blockers=["synthetic_evidence","transport_disabled","real_correctness_unverified"])


def _file(path):
    path=path.absolute()
    for parent in path.parents:
        repository._check_path(parent)
    return repository._read(path.parent,path.name)


def check(root,stage,folder,wheel,expected):
    folder=folder.absolute()
    for parent in (*folder.parents,folder):
        repository._check_path(parent)
    repository._exact_tree(folder,FILES)
    raw={name:repository._read(folder,name) for name in FILES}
    data=prepare(root,stage,raw["replacement.txt"],wheel)
    if digest(data["plan.json"]) != expected:
        raise ValueError("unexpected isolation plan digest")
    for name,value in data.items():
        if isinstance(value,bytes):
            if value != raw[name]:
                raise ValueError("isolation patch mismatch")
        elif digest(value) != digest(decode_json(raw[name])):
            raise ValueError("isolation record mismatch")
    return data


def execute(args):
    if args.operation=="prepare-isolation":
        data=prepare(args.snapshot,args.stage,_file(args.candidate),args.wheel)
        result=assess(data["plan.json"],data["example-trace.json"])
        if result["reason"]:
            raise ValueError("isolation positive control failed")
        rv.save(args.out,data,args.snapshot,args.stage)
        check(args.snapshot,args.stage,args.out,args.wheel,result["plan_sha256"])
    else:
        if bool(args.trace) != (args.trace_expect is not None):
            raise ValueError("supply both --trace and --trace-expect")
        data=check(args.snapshot,args.stage,args.record,args.wheel,args.expect)
        trace=data["example-trace.json"]
        if args.trace:
            trace=decode_json(_file(args.trace))
            if digest(trace) != args.trace_expect:
                raise ValueError("unexpected supervisor trace digest")
        result=assess(data["plan.json"],trace)
    print(json.dumps(result,indent=2))
    return 2  # No real execution or adoption can be approved here.

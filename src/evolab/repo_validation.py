"""Offline rehearsal of the isolated repository contract. No process launcher."""
from hashlib import sha256
import json
from pathlib import Path

from evolab import repo_patch, repository
from evolab.contracts import digest
from evolab.evidence import decode_json, write_once
from evolab.runner.docker import IMAGE, OPTIONS, WALL_SECONDS, OUTPUT_BYTES, PROTOCOL_BYTES

WORKER = Path(__file__).parent/"runner"/"repo_worker.txt"
PHASES = (("baseline","tests"), ("baseline","profile"), ("baseline","contract"),
          ("trial","contract"), ("trial","tests"), ("baseline","workload"), ("trial","workload"))
CASES = [[[],[]], [[],[1]], [[2,1,2,0],[0,3,2,2]], [[0,-1,-1,1],[-1,0,2]],
         [[1]*128,[1,2,1]], [list(range(256)),[255,256,0]]]
SCENARIOS = ("matched","baseline_failed","baseline_exception","no_hotspot","wrong_result",
             "wrong_type","regression","unstable_baseline","workload_changed","timeout","cleanup_failed")
FILES = {"replacement.txt","patch.diff","plan.json","observations.json","verdict.json"}


def configure(actions):
    for action in ("rehearse", "replay"):
        cmd = actions.add_parser(action,allow_abbrev=False)
        cmd.add_argument("snapshot",type=Path)
        cmd.add_argument("--stage",type=Path,required=True)
        if action=="rehearse":
            cmd.add_argument("--target",required=True,help="module.py:function")
            cmd.add_argument("--candidate",type=Path,required=True)
            cmd.add_argument("--simulate",choices=SCENARIOS,required=True)
            cmd.add_argument("--out",type=Path,required=True)
        else:
            cmd.add_argument("--record",type=Path,required=True)
            cmd.add_argument("--expect",help="external record digest")


def isolation():
    options = [v for v in OPTIONS if not v.startswith("--label=")]
    options.append("--label=evolab.scope=repo")
    return dict(image=IMAGE, options=options, worker_sha256=sha256(WORKER.read_bytes()).hexdigest(),
                interpreter=["python","-I","-S","-B","-c"], wall_seconds=WALL_SECONDS,
                log_bytes=OUTPUT_BYTES, protocol_bytes=PROTOCOL_BYTES, mounts=[], network=False,
                fresh_container_per_phase=True, transport_enabled=False)


def packet(plan, projects, ordinal):
    side, action = PHASES[ordinal]
    job = dict(project=projects[side],action=action)
    if action=="contract":
        job.update(target=plan["target"],cases=plan.get("contract_cases", CASES))
    if action=="profile":
        job.update(candidates=plan["candidates"])
    if len(json.dumps(job).encode())>PROTOCOL_BYTES:
        raise ValueError("repository request too large")
    return job


def _matches(value, tests):
    return (type(value) is list and len(value)==len(tests)
            and all(type(row) is dict and set(row)=={"module","passed","tests"}
                    and row["module"]==module and type(row["tests"]) is int
                    and row["tests"]>0 and row["passed"] is True
                    for row,module in zip(value,tests)))


def _valid_rows(value, count):
    return (type(value) is list and len(value)==count
            and all(type(row) is list and len(row)<=4096 and all(type(n) is int for n in row)
                    for row in value))


def _hotspot(plan, value):
    if type(value) is not dict or set(value)!={"rows","output"} or type(value["output"]) is not int:
        raise ValueError("invalid profile")
    ranked = rank_profile(plan, value["rows"])
    return ranked[0]["target"] if ranked and ranked[0]["cumulative_ns"] else None


def rank_profile(plan, rows):
    if type(rows) is not list or len(rows)!=len(plan["candidates"]):
        raise ValueError("invalid profile")
    for target, row in zip(plan["candidates"],rows):
        if (type(row) is not dict or set(row)!={"target","calls","own_ns","cumulative_ns"}
                or row["target"]!=target
                or any(type(row[k]) is not int or row[k]<0 for k in ("calls","own_ns","cumulative_ns"))
                or row["own_ns"]>row["cumulative_ns"] or (not row["calls"] and row["cumulative_ns"])):
            raise ValueError("invalid profile row")
    return sorted(rows, key=lambda r:(-r["cumulative_ns"],-r["own_ns"],r["target"]))


def _decide(plan, job, side, reply, seen):
    if type(reply) is not dict:
        raise ValueError("invalid phase reply")
    if reply.get("status")=="error" and set(reply)=={"status","error"} and type(reply["error"]) is str:
        return side+"_exception"
    if set(reply)!={"status","value"} or reply["status"]!="ok":
        raise ValueError("invalid phase status")
    value,action = reply["value"],job["action"]
    if action=="tests":
        if not _matches(value,job["project"]["tests"]):
            return side+"_tests_failed"
        if side=="trial" and value!=seen["baseline","tests"]:
            return "test_inventory_changed"
    elif action=="profile":
        if _hotspot(plan,value)!=plan["target"]:
            return "no_matching_hotspot"
    elif action=="contract":
        if not _valid_rows(value,len(job["cases"])):
            return side+"_invalid_type"
        if side=="trial" and value!=seen["baseline","contract"]:
            return "behavior_changed"
    else:
        if type(value) is not int:
            return "invalid_workload_type"
        if value!=seen["baseline","profile"]["output"]:
            return "unstable_baseline" if side=="baseline" else "workload_changed"
    seen[side,action]=value
    return None


def _simulate(plan, job, side):
    """Synthetic messages only. Numbers have no relation to submitted source."""
    mode = plan["scenario"]
    action = job["action"]
    if action=="tests":
        if side=="baseline" and mode=="baseline_exception":
            return dict(status="error",error="TypeError")
        fail = (side=="baseline" and mode=="baseline_failed") or (side=="trial" and mode=="regression")
        value = [dict(module=name,tests=1,passed=not fail) for name in job["project"]["tests"]]
    elif action=="profile":
        rows = []
        for pair in job["candidates"]:
            active = int(pair==plan["target"] and mode!="no_hotspot")
            rows.append(dict(target=pair,calls=active,own_ns=active,cumulative_ns=active))
        value = dict(rows=rows,output=0)
    elif action=="contract":
        value = [[0] for _ in CASES]
        if side=="trial" and mode in ("wrong_result","wrong_type"):
            value[-1]=[1] if mode=="wrong_result" else [False]
    else:
        value = int(mode==("unstable_baseline" if side=="baseline" else "workload_changed"))
    return dict(status="ok",value=value)


def _synthetic_row(plan, job, ordinal, request):
    side, action = PHASES[ordinal]
    timeout = plan["scenario"]=="timeout" and side=="baseline" and action=="contract"
    clean = not (plan["scenario"]=="cleanup_failed" and action=="tests")
    return dict(ordinal=ordinal, side=side, action=action, instance=f"simulated-{ordinal}",
                request_sha256=request, response=None if timeout else _simulate(plan,job,side),
                timeout=timeout, simulated_cleanup=clean)


def _assess(plan, projects, recorded=None):
    """Consume observations in order. Stop before constructing the next job on failure."""
    if recorded is not None and (type(recorded) is not list or not 1 <= len(recorded) <= len(PHASES)):
        raise ValueError("invalid repository observation count")
    observed, seen, instances = [], {}, set()
    plan_hash = digest(plan)
    for ordinal, (side, action) in enumerate(PHASES):
        if recorded is not None and ordinal >= len(recorded):
            raise ValueError("incomplete repository observations")
        job = packet(plan, projects, ordinal)
        request = digest([plan_hash, ordinal, job])
        row = (_synthetic_row(plan, job, ordinal, request) if recorded is None else recorded[ordinal])
        if (type(row) is not dict or set(row) != {"ordinal","side","action","instance","request_sha256",
                                                   "response","timeout","simulated_cleanup"}
                or type(row["ordinal"]) is not int or row["ordinal"] != ordinal
                or (row["side"], row["action"]) != (side, action) or row["request_sha256"] != request
                or type(row["instance"]) is not str or not row["instance"].strip()
                or row["instance"] in instances or type(row["timeout"]) is not bool
                or type(row["simulated_cleanup"]) is not bool
                or row["timeout"] != (row["response"] is None)):
            raise ValueError(f"invalid repository observation at step {ordinal + 1}")
        instances.add(row["instance"])
        observed.append(row)
        reason = ("cleanup_unverified" if not row["simulated_cleanup"] else "timeout" if row["timeout"]
                  else _decide(plan,job,side,row["response"],seen))
        if reason:
            break
    if recorded is not None and len(observed) != len(recorded):
        raise ValueError("repository observations after stop")
    return observed, reason


def _assemble(root, stage, target, replacement, scenario, *, recorded=None):
    if scenario not in SCENARIOS:
        raise ValueError("invalid synthetic scenario")
    meta, diff, projects = repo_patch.build(root,stage,target,replacement)
    plan = dict(schema="repo-rehearsal-v1",origin="synthetic",scenario=scenario,
                isolation=isolation(), steps=[list(x) for x in PHASES], **meta)
    observed, reason = _assess(plan, projects, recorded)
    if recorded is not None:
        # A plausible observation alone is not evidence for the named scenario.
        expected, _ = _assess(plan, projects)
        if digest(expected) != digest(observed):
            raise ValueError("repository rehearsal evidence mismatch")
    verdict = dict(schema="repo-simulation-result-v1",origin="synthetic",executed=False,
                   adoption_enabled=False,timing_enabled=False,measurements=[],score=None,
                   phases=len(observed),status="simulation_stopped" if reason else "simulation_complete",
                   reason=reason, evidence_sha256=digest([plan,observed]))
    return {"replacement.txt":replacement,"patch.diff":diff.encode(),"plan.json":plan,
            "observations.json":observed,"verdict.json":verdict}


def rehearse(root, stage, target, replacement, scenario):
    return _assemble(root, stage, target, replacement, scenario)


def save(folder, data, root, stage):
    folder = folder.absolute()
    for parent in (*folder.parents,folder):
        repository._check_path(parent)
    for source in (root,stage):
        if (folder.resolve().is_relative_to(source.resolve())
                or source.resolve().is_relative_to(folder.resolve())):
            raise ValueError("separate rehearsal output required")
    if len(data["patch.diff"]) > repository.MAX_BYTES:
        raise ValueError("patch evidence too large")
    folder.mkdir(parents=True, exist_ok=False)
    for name,value in data.items():
        if isinstance(value,bytes):
            with (folder/name).open("xb") as stream:
                stream.write(value)
        else:
            write_once(folder/name,value)


def replay(root, stage, folder, expected=None):
    folder = folder.absolute()
    for part in (*folder.parents,folder):
        repository._check_path(part)
    repository._exact_tree(folder,FILES)
    raw = {k:repository._read(folder,k) for k in FILES}
    parsed = {k:decode_json(v) for k,v in raw.items() if k.endswith(".json")}
    plan = parsed["plan.json"]
    if type(parsed["observations.json"]) is not list:
        raise ValueError("invalid repository observations")
    module, fn = plan["target"]
    data = _assemble(root,stage,f"{module}.py:{fn}",raw["replacement.txt"],plan["scenario"],
                     recorded=parsed["observations.json"])
    for key,value in data.items():
        if isinstance(value,bytes):
            if value != raw[key]:
                raise ValueError("patch differs from reconstructed change")
        elif digest(value)!=digest(parsed[key]):
            raise ValueError("repository rehearsal evidence mismatch")
    verdict=data["verdict.json"]
    if expected is not None and expected!=verdict["evidence_sha256"]:
        raise ValueError("unexpected rehearsal digest")
    return verdict


def execute(args):
    try:
        if args.operation=="rehearse":
            file=args.candidate.absolute()
            for part in file.parents:
                repository._check_path(part)
            source=repository._read(file.parent,file.name)
            data=rehearse(args.snapshot,args.stage,args.target,source,args.simulate)
            save(args.out,data,args.snapshot,args.stage)
            result=replay(args.snapshot,args.stage,args.out,data["verdict.json"]["evidence_sha256"])
        else:
            result=replay(args.snapshot,args.stage,args.record,args.expect)
    except (KeyError,IndexError,AttributeError,TypeError,ArithmeticError) as exc:
        raise ValueError("invalid repository rehearsal") from exc
    print(json.dumps(result,indent=2))
    return 0 if result["status"]=="simulation_complete" else 2

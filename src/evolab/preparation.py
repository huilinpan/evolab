"""Read-only preparation of public controls. No engine, worker or timing side effects."""
from hashlib import sha256
from pathlib import Path
from zipfile import BadZipFile, ZipFile
import json

from evolab.benchmarks.controls import design, review
from evolab.contracts import digest
from evolab.environment import snapshot
from evolab.evaluator.paired import LOADS, PROTOCOL, order
from evolab.evidence import read_json, write_once


def package(wheel):
    """Compare the running package with the same members of a local build."""
    root = Path(__file__).resolve().parent
    files = {f.relative_to(root.parent).as_posix(): sha256(f.read_bytes()).hexdigest()
             for f in root.rglob("*") if f.is_file() and "__pycache__" not in f.parts
             and f.suffix in {".py",".txt",".json",".html",".js",".css"}}
    try:
        with ZipFile(wheel) as archive:
            members = [m for m in archive.infolist() if m.filename.startswith("evolab/") and not m.is_dir()]
            if (len(members) != len(files) or {m.filename for m in members} != set(files)
                    or any(m.file_size > 8_388_608 or sha256(archive.read(m)).hexdigest() != files[m.filename]
                           for m in members)):
                raise ValueError("wheel differs from running package")
    except (BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError("invalid local wheel") from exc
    return dict(package_sha256=digest(files), members=len(files), wheel_sha256=sha256(wheel.read_bytes()).hexdigest())


def readiness(choice, host):
    if choice not in ("A","B"):
        raise ValueError("unknown environment choice")
    reasons = []
    proc = host["process_host"]
    if choice == "A":
        if host["os"] != "Linux" or proc.get("wsl") is not False:
            reasons.append("native_linux_required")
        if not proc.get("governor_cpu0"):
            reasons.append("frequency_policy_unknown")
        reasons.append("dedicated_host_unverified")
    else:
        if host["os"] != "Windows" or proc.get("ac_power") is not True:
            reasons.append("windows_ac_required")
        reasons.append("fixed_vm_resources_unverified")
    if not proc.get("affinity") or not proc.get("cpu_model"):
        reasons.append("cpu_identity_incomplete")
    if not proc.get("topology"):
        reasons.append("cpu_topology_unknown")
    if host["timing_marker_present"] is not False:
        reasons.append("timing_lock_present_or_unknown")
    return reasons + ["runtime_inventory_missing", "exclusive_access_unverified",
                      "registration_not_sealed", "primary_not_passed", "independent_not_passed"]


def _fixed(host):
    proc = host["process_host"]
    identity = {k:host[k] for k in ("os","release","machine","logical_cpus","python","configured_runner")}
    identity["process"] = {k:proc.get(k) for k in (
        "cpu_model","affinity","governor_cpu0","wsl","ac_power","topology")}
    identity["cgroup"] = {k:v for k,v in (proc.get("cgroup_v2") or {}).items() if k != "cpu.stat"}
    return identity


def schedule(spec):
    sequence = []
    for task in spec["tasks"]:
        profiles = {p["slot"]:p for p in task["profiles"]}
        if set(profiles) != set(LOADS):
            raise ValueError("unexpected public load slots")
        for load in LOADS:
            sequence.append(dict(task=task["task"], load=load, name=profiles[load]["name"],
                                 cases_sha256=profiles[load]["cases_sha256"], pilot_side="base",
                                 warmup=[order(i) for i in range(PROTOCOL["warmups"])],
                                 pairs=[order(i) for i in range(PROTOCOL["pairs"]["calibration"])]))
    return dict(schema="public-schedule-v1", roles=["primary","independent_after_full_pass"],
                retry_noise=False, pool_batches=False, groups=sequence)


def _draft(choice, spec, wheel, host):
    protocol = spec["scoring"]
    tasks = [t["task"] for t in spec["tasks"]]
    profiles = [p for t in spec["tasks"] for p in t["profiles"]]
    if len(profiles) != 24 or any(len(t["profiles"]) != 4 for t in spec["tasks"]):
        raise ValueError("incomplete public workload")
    return dict(schema="public-environment-draft-v3", state="blocked", environment_choice=choice,
                package=package(wheel), host=host, host_inventory_sha256=digest(host),
                fixed_host_sha256=digest(_fixed(host)), runtime_inventory_sha256=None,
                schedule_sha256=digest(schedule(spec)),
                plan_sha256=spec["plan_sha256"], protocol_sha256=digest(protocol),
                workload_sha256=digest(spec["tasks"]), tasks=tasks, required_groups=len(profiles),
                median_ratio=protocol["noise_range"], max_relative_iqr=protocol["max_relative_iqr"],
                warmup_pairs=protocol["warmups"], measurement_pairs=protocol["pairs"]["calibration"],
                max_repeats=protocol["max_repeats"], target_ns=protocol["target_ns"],
                primary_batches=1, independent_batches_after_full_pass=1, allow_noise_retry=False,
                allow_pooling=False, exclusive_timing=True, probe_enabled=False, dispatch_enabled=False,
                formal_search_enabled=False, blockers=readiness(choice, host))


def prepare(choice, plan, wheel, host):
    return _draft(choice, design(plan), wheel, host)


def check_draft(folder, expected, spec, wheel, current):
    if {p.name for p in folder.iterdir()} != {"draft.json","schedule.json"}:
        raise ValueError("incomplete or unexpected draft members")
    draft = read_json(folder/"draft.json")
    if digest(draft) != expected or digest(read_json(folder/"schedule.json")) != draft["schedule_sha256"]:
        raise ValueError("draft or schedule differs from retained digest")
    choice = draft["environment_choice"]
    if digest(_draft(choice, spec, wheel, draft["host"])) != expected:
        raise ValueError("package, plan or protocol drift")
    then, now = _fixed(draft["host"]), _fixed(current)
    changed = sorted(k for k in then if digest(then[k]) != digest(now[k]))
    blockers = readiness(choice, current)
    if changed:
        blockers.append("fixed_host_drift")
    return dict(state="blocked", dispatch_enabled=False, draft_sha256=expected, environment_choice=choice,
                changed=changed, current_host=current, blockers=blockers)


def history(folder, plan):
    summary = review(folder, plan)
    groups = [dict(task=t["task"], **g) for t in summary["tasks"] for g in t["groups"]]
    stable = sum(g["stable"] for g in groups)
    complete = (not summary["missing"] and len(groups)==24 and stable==24
                and summary["status"]=="stable")
    return dict(schema="historical-controls-v1", batch=summary["batch"], stable_groups=stable,
                observed_groups=len(groups), required_groups=24, all_stable=complete,
                failures=[g for g in groups if not g["stable"]], missing=summary["missing"],
                task_states={t["task"]:t["state"] for t in summary["tasks"]},
                admission="blocked", historical_only=True, dispatch_enabled=False)


def _run(args):
    if ((args.runtime_template or args.runtime_record or args.runtime_expect is not None) and not args.check_draft
            or bool(args.runtime_record) != (args.runtime_expect is not None)):
        raise ValueError("runtime inventory requires --check-draft and a separate digest for a record")
    if args.out and not args.prepare or bool(args.expect) != bool(args.check_draft):
        raise ValueError("use --out with --prepare, --expect with --check-draft")
    if args.control_history:
        if not args.plan or args.wheel:
            raise ValueError("--control-history requires only --plan")
        return history(args.control_history, read_json(args.plan))
    if not args.prepare and not args.check_draft:
        if args.plan or args.wheel:
            raise ValueError("choose a preparation mode")
        return snapshot()
    if not args.plan or not args.wheel:
        raise ValueError("environment draft requires --plan and --wheel")
    spec = design(read_json(args.plan))
    host = snapshot()
    if args.check_draft:
        result = check_draft(args.check_draft, args.expect, spec, args.wheel, host)
        if args.runtime_template or args.runtime_record:
            from evolab import runtime_inventory
            choice = result["environment_choice"]
            if args.runtime_template:
                result["runtime_template"] = runtime_inventory.template(choice, args.expect)
            else:
                result["runtime_review"] = runtime_inventory.inspect(
                    runtime_inventory.read(args.runtime_record), args.runtime_expect, choice, args.expect)
                # A matching self-report is not an independently observed runtime.
                result["blockers"].remove("runtime_inventory_missing")
                result["blockers"].append("runtime_inventory_unverified")
                result["blockers"].extend(result["runtime_review"]["issues"])
        return result
    report = _draft(args.prepare, spec, args.wheel, host)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=False)
        write_once(args.out/"schedule.json", schedule(spec))
        write_once(args.out/"draft.json", report)
        return dict(report, draft_sha256=digest(report))
    return report


def execute(args):
    try:
        report = _run(args)
    except (KeyError, IndexError, TypeError, AttributeError, ArithmeticError) as exc:
        raise ValueError("invalid public plan or evidence") from exc
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 2 if args.prepare or args.check_draft or args.control_history else 0

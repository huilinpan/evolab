"""Offline consistency checks for a supervisor's resource inventory. Never run a probe."""
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from evolab.contracts import Contract, Natural, Positive, digest
from evolab.evidence import decode_json
from evolab.runner.docker import IMAGE, OPTIONS, validate_probe

Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
Timestamp = Annotated[str, Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")]
CpuSet = Annotated[list[Natural], Field(min_length=1, max_length=4096)]


class Resources(Contract):
    at_utc: Timestamp
    cgroup_sha256: Hash
    cpu_model: Annotated[str, Field(min_length=1, max_length=160)]
    cpu_max: list[Positive]
    cpuset_effective: CpuSet
    affinity: CpuSet
    memory_max: Positive
    pids_max: Positive
    nr_periods: Natural
    nr_throttled: Natural
    throttled_usec: Natural
    usage_usec: Natural


class Window(Contract):
    start_utc: Timestamp
    end_utc: Timestamp
    reviewer: Label
    output_id: Label
    reservation_sha256: Hash
    exclusive: bool
    competing_timers: Natural


class Machine(Contract):
    mode: Literal["native_linux", "fixed_vm"]
    config_sha256: Hash
    dedicated: bool
    vcpus: Positive | None
    ram_bytes: Positive | None
    fixed_resources: bool | None


class Inventory(Contract):
    version: Literal["runtime-inventory-v1"]
    origin: Literal["synthetic", "reported"]
    draft_sha256: Hash
    choice: Literal["A","B"]
    runner_options_sha256: Hash
    session_id: Label
    window: Window
    machine: Machine
    doctor: dict
    before: Resources
    after: Resources


def template(choice, draft_sha256):
    def blank(cls):
        return dict.fromkeys(cls.model_fields)
    return dict(version="runtime-inventory-v1", origin="unfilled", draft_sha256=draft_sha256,
                choice=choice, runner_options_sha256=digest(OPTIONS), session_id=None,
                machine=dict(blank(Machine), mode="native_linux" if choice=="A" else "fixed_vm"),
                window=blank(Window), doctor=None, before=blank(Resources), after=blank(Resources))


def _time(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")


def _limits(env):
    # The historical validator also understands failed attempts and partial records.
    # This inventory requires one complete, successful, cleaned-up Linux profile.
    if set(env) != {"python","image","image_id","server","status","wall_seconds","stream_bytes",
                    "protocol_bytes","probe_container","probe_cleanup_verified","limits"}:
        raise ValueError("incomplete runtime doctor fields")
    validate_probe(env)
    limits = env["limits"]
    if (env["status"] != "ready" or env["image"] != IMAGE
            or set(limits) != {"python","uid","root_read_only","interfaces","memory_max","pids_max",
                               "cpu_max","tmp_bytes","caps","no_new_privileges","docker_socket"}):
        raise ValueError("invalid runtime restrictions")
    return limits


def inspect(record, expected, choice, draft_sha256):
    if digest(record) != expected:
        raise ValueError("runtime inventory digest mismatch")
    try:
        data = Inventory.model_validate(record, strict=True)
    except ValidationError as exc:
        raise ValueError("invalid runtime inventory fields") from exc
    if (data.draft_sha256 != draft_sha256 or data.choice != choice
            or data.runner_options_sha256 != digest(OPTIONS)):
        raise ValueError("runtime inventory belongs to a different draft or runner")
    limits = _limits(data.doctor)
    window, machine = data.window, data.machine
    if not (_time(window.start_utc) <= _time(data.before.at_utc)
            < _time(data.after.at_utc) <= _time(window.end_utc)):
        raise ValueError("invalid exclusive window or sample order")
    issues = []
    if not window.exclusive or window.competing_timers:
        issues.append("resource_contention")
    if not machine.dedicated:
        issues.append("shared_machine")
    if choice == "A":
        if machine.mode != "native_linux" or any(x is not None for x in (
                machine.vcpus, machine.ram_bytes, machine.fixed_resources)):
            raise ValueError("native machine and VM metadata conflict")
    elif (machine.mode != "fixed_vm" or machine.vcpus is None or machine.ram_bytes is None
          or machine.ram_bytes < limits["memory_max"] or machine.fixed_resources is None):
        raise ValueError("incomplete fixed VM configuration")
    elif not machine.fixed_resources:
        issues.append("elastic_vm_resources")
    before, after = data.before, data.after
    for point in before, after:
        if (not point.cpu_model.strip() or point.affinity != sorted(set(point.affinity))
                or point.cpuset_effective != sorted(set(point.cpuset_effective))
                or not set(point.affinity) <= set(point.cpuset_effective)
                or (machine.vcpus and len(point.cpuset_effective) > machine.vcpus)
                or point.cpu_max != [int(v) for v in limits["cpu_max"]]
                or point.memory_max != limits["memory_max"] or point.pids_max != limits["pids_max"]
                or point.nr_throttled > point.nr_periods):
            raise ValueError("inconsistent runtime limits or CPU sets")
    counters = ("nr_periods","nr_throttled","throttled_usec","usage_usec")
    fixed = set(Resources.model_fields) - set(counters) - {"at_utc"}
    changed = sorted(k for k in fixed if getattr(before,k) != getattr(after,k))
    if "cgroup_sha256" in changed:
        raise ValueError("counters belong to different cgroups")
    if changed:
        issues.append("runtime_drift")
    delta = {k:getattr(after,k)-getattr(before,k) for k in counters}
    if min(delta.values()) < 0 or delta["nr_throttled"] > delta["nr_periods"]:
        raise ValueError("runtime counters reset or inconsistent")
    return dict(origin=data.origin, inventory_sha256=expected, changed=changed, issues=issues,
                counter_delta=delta, quota_cpus=before.cpu_max[0]/before.cpu_max[1],
                affinity_width=len(before.affinity), throttle_counter_increased=bool(
                    delta["nr_throttled"] or delta["throttled_usec"]),
                source_authenticated=False, admission="blocked", dispatch_enabled=False)


def read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("expected private runtime inventory file")
    with path.open("rb") as stream:
        data = stream.read(131073)
    if len(data) > 131072:
        raise ValueError("runtime inventory too large")
    return decode_json(data)

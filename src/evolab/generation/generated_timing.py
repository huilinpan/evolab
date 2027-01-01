"""Typed function timing. Only trusted, versioned loads can support replacement."""
from copy import deepcopy
from statistics import median

from evolab import benchmark
from evolab.contracts import digest
from evolab.evaluator import paired
from evolab.generation import function_oracles, function_runner, function_spec, optimize, oracle_policy
from evolab.generation.generated_tree import sha
from evolab.runner import docker
from evolab.runner.session import session, Rejected, CleanupFailure

PROTOCOL = dict(deepcopy(optimize.GEN_OPT_PROTOCOL), version=2, sizes=[4, 128, 224],
                task_family="typed-v1", clock="sum of isolated function calls (ns)")


def groups(spec, stage):
    if stage not in {"development", "final"}:
        raise ValueError("unknown workload stage")
    if spec.reference not in function_spec.PROFILES:
        return {}
    # Distinct domains, including the small-input guard, keep screening out of the final plan.
    offset = 1000 if stage == "development" else 10000
    result = {}
    for label, size in zip(("small_guard", "repeated", "distinct"), PROTOCOL["sizes"], strict=True):
        rows = []
        for i in range(16 if label=="small_guard" else 3):
            start = offset + 300*i
            values = [start + (j//16 if label=="repeated" else j) for j in range(size)]
            if spec.reference == "unique-strings-v1":
                values = [f"词-{v}" for v in values]
            elif spec.reference == "closed-intervals-v1":
                values = [[v*2+1, v*2] for v in reversed(values)]
            inputs = {spec.args[0]:values}
            expected = function_oracles.expected(spec.reference, values)
            function_spec.check_inputs(spec, inputs)
            function_spec.check_value(spec.result, expected, spec.limits)
            if not oracle_policy.consistent(spec.reference, values, expected):
                raise ValueError("timing oracle conflict")
            rows.append(function_spec.Example(inputs=inputs, expected=expected))
        result[label] = rows
    return result


def measure(client, cases):
    """Only inputs cross stdin. Validate all replies outside the measured interval."""
    if not 1 <= len(cases) <= 128:
        raise Rejected("invalid_batch")
    reply, _ = client.request({"inputs":[c.inputs for c in cases]})
    try:
        if (not isinstance(reply, dict) or set(reply) != {"status","ns","rows"} or reply["status"] != "ok"
                or type(reply["ns"]) is not int or not 0 < reply["ns"] <= docker.WALL_SECONDS*10**9
                or type(reply["rows"]) is not list or len(reply["rows"]) != len(cases)):
            raise ValueError
        for row, case in zip(reply["rows"], cases, strict=True):
            status = function_runner._judge(client.task, row, case.expected)
            if status != "passed":
                raise Rejected(status)
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise Rejected("protocol_error") from exc
    client._check_open()
    return reply["ns"]


def _probe():
    runner = docker.DockerRunner()
    runner.confirm_idle()
    probe = runner.doctor()
    docker.validate_probe(probe)
    if probe["status"] != "ready" or not probe.get("probe_cleanup_verified"):
        raise docker.Unavailable("probe failed")
    return {k:probe[k] for k in ("image_id","server","python","probe_cleanup_verified")}


def screen(spec, source, *, checkpoint=lambda: None):
    """Development-only ranking. Never use these numbers to make a speedup claim."""
    batches = groups(spec, "development")
    if not batches:
        return {"status":"no_workload"}
    function_runner.check_source(spec, source)
    record = dict(inputs=paired.fingerprints(batches), readings={})
    try:
        with benchmark.exclusive():
            checkpoint()
            record["environment"] = _probe()
            checkpoint()
            with session(source, task=spec) as client:
                record["session"] = client.name
                for label, rows in batches.items():
                    samples = record["readings"][label] = []
                    for _ in range(4):
                        checkpoint()
                        samples.append(client.measure(rows))
            record.update(status="complete",cleanup_verified=True)
    except CleanupFailure:
        record.update(status="cleanup_failed",cleanup_verified=False)
    except Rejected as exc:
        # The session context raises CleanupFailure instead if removal could not be verified.
        record.update(status="screen_rejected",reason=exc.code,cleanup_verified=True)
    except (OSError, docker.Unavailable, ValueError):
        record.update(status="interrupted",cleanup_verified="session" in record)
    return record


def score(screening):
    return sum(median(ns[1:]) for ns in screening["readings"].values())


def empty(spec, first, challenger):
    return dict(protocol=deepcopy(PROTOCOL), spec_sha256=digest(spec.model_dump()),
                loads=paired.fingerprints(groups(spec, "final")), sources=[sha(first),sha(challenger)],
                worker=digest(docker.FUNCTION_WORKER), image=docker.IMAGE, options=list(docker.OPTIONS),
                gates=[], pilots={}, calibration=None, retest=None)


def keep(reason):
    return dict(decision="inconclusive", winner="incumbent", reason=reason)


def decide(record):
    if not record["loads"]:
        return keep("no_workload")
    if record.get("blocked"):
        return keep(record["blocked"])
    if len(record["gates"]) != 2 or not all(
            g["status"]=="verified" and g["deliverable"] is True for g in record["gates"]):
        return keep("gate_rejected")
    stats = {}
    for phase in ("calibration","retest"):
        data = record[phase]
        if not data or data["state"] != "complete":
            return keep("cleanup_failed" if data and data["state"]=="cleanup_failed" else "measurement_interrupted")
        stats[phase] = paired.head_to_head_statistics(
            data["raw"],phase,loads=list(record["loads"]),protocol=PROTOCOL)
    decision = paired.decide_head_to_head(stats["calibration"], stats["retest"],
        identical=record["sources"][0]==record["sources"][1], protocol=PROTOCOL)
    decision = optimize._refine_decision(decision, PROTOCOL)
    decision["statistics"] = stats
    return decision


def audit(spec, first, challenger, record):
    expected = empty(spec, first, challenger)
    try:
        for key in ("protocol","spec_sha256","loads","sources","worker","image","options"):
            if digest(record[key]) != digest(expected[key]):
                raise ValueError("comparison binding mismatch")
        if record["calibration"] or record["retest"]:
            paired.verify_traces(record, list(expected["loads"]), worker=docker.FUNCTION_WORKER,
                                 image=docker.IMAGE,options=docker.OPTIONS)
        if digest(decide(record)) != digest(record["summary"]):
            raise ValueError("comparison decision mismatch")
    except (KeyError,TypeError,AttributeError,IndexError,OverflowError) as exc:
        raise ValueError("invalid paired evidence") from exc


def compare(spec, first, challenger, *, checkpoint=lambda: None):
    record = empty(spec, first, challenger)
    def finish(reason=None):
        if reason:
            record["blocked"] = reason
        record["summary"] = decide(record)
        return record

    if not record["loads"]:
        return finish()
    try:
        identities = [function_runner.check_source(spec,src) for src in (first, challenger)]
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return finish("invalid_source")
    if identities[0] == identities[1]:
        return finish("identical_ast")
    public, private, _ = oracle_policy.freeze(spec)
    for source in (first,challenger):
        checkpoint()
        gate = function_runner.verify(spec,source,public,private,checkpoint)
        record["gates"].append(gate)
        if gate["status"] != "verified" or not gate["deliverable"]:
            return finish("gate_rejected")
    batches = groups(spec, "final")
    try:
        with benchmark.exclusive():
            checkpoint()
            record["environment"] = _probe()
            for phase, source in (("calibration",first),("retest",challenger)):
                checkpoint()
                record[phase] = optimize._collect_phase(
                    phase, spec, list(batches), batches, record["pilots"], first, source, PROTOCOL,
                    checkpoint=checkpoint)
                if record[phase]["state"] != "complete":
                    break
    except (OSError, docker.Unavailable, ValueError):
        return finish("runner_unavailable")
    finish()
    audit(spec, first, challenger, record)
    return record

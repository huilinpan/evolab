"""D01 timing evidence. Live and replay consume the same ordered measurement plan."""
import re

from evolab.contracts import digest
from evolab.evaluator.paired import LOADS, PROTOCOL, order, repeats

SIDES = ("base", "test")


def phases(name):
    return ("calibration",) if name == "identical" else ("screen", "retest")


def collect(name, pilots, read):
    """Read one side at a time so even a failure mid-pair leaves a checkable prefix."""
    raw, warmups = {}, {}
    for phase in phases(name):
        raw[phase], warmups[phase] = [], {}
        for load in LOADS:
            if load not in pilots:
                pilots[load] = read("base", "pilot", phase, load, 0, 1)
            count = repeats(pilots[load])
            warmups[phase][load] = []
            for stage, size in (("warmup", PROTOCOL["warmups"]), ("pair", PROTOCOL["pairs"][phase])):
                for i in range(size):
                    values = {key + "_ns": read(key, stage, phase, load, i, count)
                              for key in order(i)}
                    if stage == "warmup":
                        warmups[phase][load].append(values)
                    else:
                        raw[phase].append(dict(load=load, pair=i, order=order(i), **values))
    return raw, warmups


def binding(batch, name, trial):
    # Bind both sessions and every sample to the actual gate executions, task,
    # performance inputs and worker. This is consistency evidence, not a signature.
    return digest([batch["id"], batch["signature"], batch["inputs"], name,
                   batch["gates"]["baseline"], batch["gates"][name],
                   {k: v for k, v in trial.items() if k != "binding"}])


def claim(seen, name):
    if not isinstance(name, str) or not name or name.strip() != name or name in seen:
        raise ValueError("missing or repeated container identity")
    seen.add(name)


REJECTIONS = {"load_failed", "protocol_limit", "protocol_error", "timeout", "output_limit",
              "wrong_answer", "input_mutated", "invalid_type", "runtime_error", "syntax_error",
              "memory_limit"}


def _known_diagnosis(detail):
    """A diagnostic can contradict a code, never grant permission to retry."""
    if detail.startswith("cleanup unverified"):
        return "cleanup_unverified"
    if detail == "candidate did not load":
        return "load_failed"
    if detail == "invalid protocol frame":
        return "protocol_error"
    first = detail.split(maxsplit=1)[0].rstrip(":") if detail.strip() else ""
    return first if first in REJECTIONS else None


def failure_record(side, stage, code, detail, *, search=False):
    """Derive status, retry permission and display text from the same typed cause."""
    if side not in SIDES or stage not in ("load", "pilot", "warmup", "pair", "close"):
        raise ValueError("invalid failure location")
    if not isinstance(detail, str) or not detail.strip():
        raise ValueError("missing failure detail")
    diagnosis = _known_diagnosis(detail)
    if diagnosis and diagnosis != code:
        raise ValueError("failure code contradicts diagnostic")
    if search and code == "controller_stop" and detail in ("cancelled", "time_limit") and stage != "close":
        kind = "control"
    elif code == "transport_interrupted":
        kind = "transport"
    elif code == "cleanup_unverified":
        kind = "cleanup"
    elif code in REJECTIONS:
        kind = "rejection"
    else:
        raise ValueError("unknown failure code")
    if ((stage == "pilot" and side != "base")
            or (code == "load_failed" and stage != "load")
            or (code in {"wrong_answer", "input_mutated", "invalid_type"}
                and stage not in ("pilot", "warmup", "pair"))
            or (kind == "cleanup" and stage not in ("load", "close"))):
        raise ValueError("failure code incompatible with stage")
    state = "rejected" if kind == "rejection" and side == "test" else "interrupted"
    label = "baseline" if side == "base" else "candidate"
    failure = dict(side=side, stage=stage, kind=kind, code=code, detail=detail)
    reason = code if detail == code else f"{code} ({detail})"
    return dict(state=state, failure=failure, error=f"{label} {stage} failed: {reason}")


def _v2_code(trial):
    # Old archives lack exception codes. Only positively identified connection
    # failures may authorize a retry. Bind the old diagnostic to its own side.
    f = trial["failure"]
    side, stage = f["side"], f["stage"]
    label = "baseline" if side == "base" else "candidate"
    prefix = f"{label} {stage} failed: "
    error = trial["error"]
    if not isinstance(error, str) or not error.startswith(prefix):
        raise ValueError("invalid v2 failure location")
    detail = error[len(prefix):]
    if detail in ("disconnect", "transport") or detail.startswith(
        ("lost response from ", "transport interrupted:", "attach exit ", "attach did not exit:")
    ):
        _check_diagnostic(dict(f, detail=detail), trial["sessions"])
        return "transport_interrupted"
    code = _known_diagnosis(detail)
    if not code:
        raise ValueError("unverifiable v2 failure cause")
    return code


def _check_diagnostic(failure, sessions, *, unwinding=False):
    """Session messages have a fixed grammar in runner.session."""
    side, stage, detail = failure["side"], failure["stage"], failure["detail"]
    index = SIDES.index(side)
    name = sessions[index] if index < len(sessions) else None
    if " | " in detail:
        raise ValueError("unstructured compound failure")
    # Only request IO sees stdin/stdout failures. The background stderr
    # reader's exception is retrieved by finish or by shutdown.
    if detail.startswith(("stdin pipe closed", "stdout pipe closed", "stderr pipe closed")):
        channel, _, reason = detail.partition(" pipe closed: ")
        if (channel not in ("stdin", "stdout", "stderr") or not reason.strip()
                or not name or failure["kind"] != "transport"
                or (channel == "stderr") != (stage == "close")):
            raise ValueError("pipe failure contradicts session, cause or phase")
    if detail.startswith(("lost response from ", "transport interrupted:")):
        if (not name or stage == "close" or failure["kind"] != "transport"
                or detail not in (f"lost response from {name}", f"transport interrupted: {name}")):
            raise ValueError("response failure contradicts session or phase")
    if detail.startswith(("attach exit ", "attach did not exit:")):
        # Only finish() inspects attach exit status. Both nested sessions
        # bypass finish once any earlier fault is propagating.
        if (unwinding or not name or stage != "close" or failure["kind"] != "transport"
                or not (detail == f"attach did not exit: {name}"
                        or re.fullmatch(r"attach exit -?[1-9]\d*: " + re.escape(name), detail))):
            raise ValueError("attach failure contradicts session or phase")
    if detail.startswith("cleanup unverified for ") and (
            not name or not detail.startswith(f"cleanup unverified for {name}: ")):
        raise ValueError("cleanup failure contradicts session")


def retryable(trial):
    if trial["state"] != "interrupted" or not all(trial["cleanup_verified"]):
        return False
    failure = trial["failure"]
    if "code" not in failure:
        return _v2_code(trial) == "transport_interrupted" and failure["kind"] == "transport"
    return all(f["code"] == "transport_interrupted" and f["kind"] == "transport"
               for f in [failure, *trial.get("secondary", [])])


def duration(value):
    if type(value) is not int or value <= 0:
        raise ValueError("expected positive integer nanoseconds")
    return value


class EndOfSamples(Exception):
    """An unfinished attempt must stop exactly at the recorded failure."""


def check_trial(name, trial, pilots, seen, version=PROTOCOL["version"], *, search=False):
    fields = {"state", "sessions", "cleanup_verified", "samples", "raw", "warmups", "binding"}
    if trial["state"] != "complete":
        fields.update(("failure", "error"))
        if version >= 3 and "secondary" in trial:
            fields.add("secondary")
            if not isinstance(trial["secondary"], list) or not trial["secondary"]:
                raise ValueError("empty secondary fault history")
    if set(trial) != fields:
        raise ValueError("unexpected timing fields")
    sessions = trial["sessions"]
    cleanup = trial["cleanup_verified"]
    samples = trial["samples"]
    if (not isinstance(sessions, list) or len(sessions) > 2 or not isinstance(cleanup, list)
            or len(cleanup) != len(sessions) or any(type(x) is not bool for x in cleanup)
            or not isinstance(samples, list)):
        raise ValueError("invalid session evidence")
    for session in sessions:
        claim(seen, session)
    it = iter(samples)
    total = 0

    def read(*step):
        nonlocal total
        try:
            sample = next(it)
        except StopIteration:
            raise EndOfSamples(*step) from None
        if set(sample) != {"step", "ns"} or digest(sample["step"]) != digest(step):
            raise ValueError("wrong side, phase, input or batch size")
        ns = duration(sample["ns"])
        total += ns
        return ns

    pending = None
    try:
        raw, warm = collect(name, pilots, read)
    except EndOfSamples as end:
        pending = end.args[:2]
        raw, warm = {}, {}
    if (list(it) or digest([raw, warm]) != digest([trial["raw"], trial["warmups"]])
            or (samples and len(sessions) != 2)):
        raise ValueError("inconsistent raw timing series")
    if trial["state"] == "complete":
        if pending or cleanup != [True, True]:
            raise ValueError("incomplete successful attempt")
        return total

    failure = trial["failure"]
    kind, side, stage = failure["kind"], failure["side"], failure["stage"]
    secondary = trial.get("secondary", [])
    unverified = set()
    if version == 2:
        if set(failure) != {"kind", "side", "stage"}:
            raise ValueError("invalid v2 failure fields")
        expected = failure_record(side, stage, _v2_code(trial), trial["error"].partition(": ")[2])
    else:
        expected = failure_record(side, stage, failure["code"], failure["detail"], search=search)
        _check_diagnostic(failure, sessions)
        # The live scheduler records the cumulative log limit once per side.
        exceeded = {side} if failure["code"] == "output_limit" else set()
        # After a primary fault, only shutdown may run. Nested contexts exit
        # test first, then base. A cleanup failure is terminal for that side.
        closing = SIDES.index(side) if stage in ("load", "close") else 1
        if kind == "cleanup":
            closing -= 1
        for fault in secondary:
            other = fault["side"]
            index = SIDES.index(other)
            if fault["stage"] != "close" or index > closing or index >= len(sessions):
                raise ValueError("invalid secondary failure order")
            record = failure_record(other, "close", fault["code"], fault["detail"])
            if fault != record["failure"]:
                raise ValueError("inconsistent secondary failure")
            _check_diagnostic(fault, sessions, unwinding=True)
            if fault["code"] == "output_limit":
                if other in exceeded:
                    raise ValueError("duplicate session output limit")
                exceeded.add(other)
            expected["error"] += " | " + record["error"]
            expected["state"] = "interrupted"
            closing = index
            if fault["kind"] == "cleanup":
                unverified.add(index)
                closing -= 1
        if failure != expected["failure"] or trial["error"] != expected["error"]:
            raise ValueError("inconsistent failure evidence")
    if kind == "cleanup":
        unverified.add(SIDES.index(side))
    if (trial["state"] != expected["state"] or kind != expected["failure"]["kind"]
            or unverified != {i for i, ok in enumerate(cleanup) if not ok}):
        raise ValueError("contradictory failure state")
    if stage == "load":
        if samples or len(sessions) not in (SIDES.index(side), SIDES.index(side) + 1):
            raise ValueError("invalid loading history")
    elif stage == "close":
        if len(sessions) <= SIDES.index(side) or (pending and kind != "cleanup"):
            raise ValueError("invalid close history")
    elif pending != (side, stage) or len(sessions) != 2 or kind == "cleanup":
        raise ValueError("failure does not match next measurement")
    return total


def check_legacy(trial, seen):
    # Version 1 did not record partial RPCs, cleanup or retry causes. A failed
    # attempt cannot certify a subsequent retry under the new requirements.
    if (trial["state"] != "complete" or set(trial) != {"raw", "warmups", "sessions", "state"}
            or not isinstance(trial["sessions"], list)):
        raise ValueError("legacy interrupted timing history cannot be certified")
    for session in trial["sessions"]:
        claim(seen, session)
    pairs = [row for rows in trial["raw"].values() for row in rows]
    pairs.extend(row for groups in trial["warmups"].values() for rows in groups.values() for row in rows)
    return sum(duration(pair[key + "_ns"]) for pair in pairs for key in SIDES)

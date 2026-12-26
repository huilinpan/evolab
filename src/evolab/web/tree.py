"""Read-only experiment projections from an already verified search record."""
from difflib import unified_diff
from statistics import median


def ledger(steps):
    """Each controller step owns one request, including finish and failed calls."""
    previous = {}
    result = []
    for step in steps:
        used = step["used"]
        changes = {k: v - previous.get(k, 0) for k, v in used.items()}
        pending = changes["tokens"] - changes["input_tokens"] - changes["output_tokens"]
        result.append(dict(turn=step["turn"], node=step.get("node"), outcome=step["outcome"],
                           elapsed_ns=step["ended_ns"] - step["started_ns"],
                           delta=changes, held=pending, cumulative=used["tokens"],
                           best_after=step["best_after"]))
        previous = used
    return result


def patch(old, new, entry):
    # Split only on LF so that CRLF, form feeds and Unicode separators survive.
    def lines(source):
        *body, tail = source.split("\n")
        return [line + "\n" for line in body] + ([tail] if tail else [])

    result = []
    for line in unified_diff(lines(old), lines(new), f"a/{entry}.py", f"b/{entry}.py"):
        result.append(line)
        if not line.endswith("\n"):
            result.append("\n\\ No newline at end of file\n")
    return "".join(result)


def performance(record, node):
    timing = node.get("timing")
    if not timing:
        return None
    summary = timing["summary"]
    phase = next((k for k in ("retest", "screen") if k in summary), None)
    if not phase:
        return None
    # The controller validates the final attempt. Never pool retries or pilot samples.
    trial = record["events"][timing["event"]]["value"][-1]
    stats = summary[phase]
    loads = []
    for name, group in stats["loads"].items():
        times = {"base": [], "test": []}
        for sample in trial["samples"]:
            side, stage, part, load, _, repeats = sample["step"]
            if stage == "pair" and part == phase and load == name:
                times[side].append(sample["ns"] / repeats)
        count = len(group["ratios"])
        if not all(len(values) == count for values in times.values()):
            raise ValueError("incomplete load")
        loads.append(dict(name=name, pairs=count, base_ns=median(times["base"]),
                          test_ns=median(times["test"]), median=group["median"], iqr=group["iqr"]))
    return dict(phase=phase, loads=loads, G=stats["G"], interval=stats.get("interval"))


def inspect_node(record, strategy, ident, base, entry):
    route = next((r for r in record["result"]["runs"] if r["strategy"] == strategy), None)
    if not route:
        return None
    nodes = {n["id"]: n for n in route["nodes"]}
    if ident not in nodes:
        return None
    node = nodes[ident]
    parent = nodes.get(node["parent_id"])
    origin = nodes["n0"] if parent and base == "baseline" else parent
    step = next((s for s in route["steps"] if s.get("node") == ident), {})
    action = step.get("action", {})
    return dict(id=ident, strategy=strategy, sha256=node["sha256"],
                base=origin and origin["id"], base_sha256=origin and origin["sha256"],
                patch=patch(origin["source"], node["source"], entry) if origin else None,
                baseline=None if origin else node["source"],
                proposal={k: action[k] for k in ("parent_reason", "expected_effect", "risk") if k in action},
                reused=node.get("reused"), gate=node.get("gate", {}).get("status"),
                performance=performance(record, node))

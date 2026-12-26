"""Budget projections from verified comparison events. No dispatch or re-scoring."""
from difflib import unified_diff


def windows(record):
    """Return (handoff, end) including any gap before the route's opening tick.

    A completed turn can be followed by a separate budget check. Bind the
    boundary to the next route, never assume the last decision ends a route.
    """
    result, events = record["result"], record["events"]
    runs = result["runs"]
    if not runs:
        return []

    def clock(i):
        if not 0 <= i < len(events) or events[i]["kind"] != "clock":
            raise ValueError("missing comparison clock")
        value = events[i]["value"][0]
        if type(value) is not int or value < 0:
            raise ValueError("invalid comparison clock")
        return value

    cursor = result["control"]["event"] + 1
    handoff = result["setup_ns"]
    spans = []
    for i, route in enumerate(runs):
        steps = route["steps"]
        if clock(cursor) != handoff:
            raise ValueError("comparison handoff mismatch")
        opening = clock(cursor + 1)
        if steps and steps[0]["model_event"] != cursor + 4:
            raise ValueError("invalid comparison opening")
        if i == len(runs) - 1:
            last = len(events) - 1
        elif runs[i+1]["steps"]:
            last = runs[i+1]["steps"][0]["model_event"] - 4
        else:
            # A following zero-request route has no model event to anchor it.
            # The previous non-interrupted route ended on its last observation
            # tick, plus one budget check if a limit stopped it.
            if route["decision"] == "inconclusive":
                raise ValueError("route after interruption")
            if steps:
                step = steps[-1]
                node = next((n for n in route["nodes"] if n["id"] == step.get("node")), {})
                event = node.get("timing") or node.get("gate") or {"event": step["model_event"]}
                last = event["event"] + 1
                if route["stop"] in ("request_limit", "token_limit", "proposal_limit"):
                    last += 1
            else:
                last = cursor + 2
        if not steps and last - cursor not in (2, 3):
            raise ValueError("invalid empty comparison window")
        end = clock(last)
        if (end - opening != route["elapsed_ns"] or opening < handoff or end < opening
                or last < cursor + 2):
            raise ValueError("invalid comparison duration")
        previous = handoff
        for j in range(cursor+1, last+1):
            if events[j]["kind"] == "clock":
                value = clock(j)
                if value < previous:
                    raise ValueError("comparison clock moved backwards")
                previous = value
        previous = opening
        for step in steps:
            if not previous <= step["started_ns"] <= step["ended_ns"] <= end:
                raise ValueError("decision outside comparison window")
            previous = step["ended_ns"]
        spans.append((handoff, end))
        cursor, handoff = last, end
    if result["elapsed_ns"] != handoff:
        raise ValueError("comparison end mismatch")
    return spans


def explain(card, step, nodes, visible, previous, plan):
    """Step order comes from SQLite replay. Expose accepted syntax only."""
    if step["best_before"] != previous or not set(card["available"]) <= visible.keys():
        raise ValueError("future candidate in comparison")
    if card["input_tokens"] is not None:
        card["charge_upper_micro_cny"] = (
            card["input_tokens"] * plan["input_micro_cny"] +
            card["output_tokens"] * plan["output_micro_cny"])
    node_id = card["node"]
    if node_id is not None:
        node = nodes[node_id]
        parent = card["parent"]
        reused = node.get("reused")
        if (node_id in visible or parent not in visible or parent not in card["available"]
                or (reused is not None and reused not in visible)):
            raise ValueError("invalid comparison lineage")
        # No raw model text, hidden inputs, stderr or arbitrary repository data.
        card.update(source_sha256=node["sha256"], reused=reused,
                    example=node.get("gate", {}).get("feedback", {}).get("example"),
                    diff="\n".join(unified_diff(
                        visible[parent]["source"].split("\n"), node["source"].split("\n"),
                        fromfile=parent, tofile=node_id, lineterm="")))
        visible[node_id] = node
    if card["best"] != previous and (card["best"] != node_id
            or node_id is None or card["outcome"] != "qualified_local"):
        raise ValueError("unavailable prefix selection")


def totals(rows, limits):
    """Count observed prefixes, retaining unknown charges and empty positions."""
    output = []
    for limit in limits:
        requests = tokens = cost = comparable = same = unknown = 0
        for row in rows:
            if row["status"] == "not_started":
                continue
            count = min(limit, len(row["curve"]))
            requests += count
            tip = row["curve"][count - 1] if count else None
            if tip:
                if tip["upper_micro_cny"] is None:
                    unknown += 1
                else:
                    tokens += tip["tokens"]
                    cost += tip["upper_micro_cny"]
            # Only this retrospective comparison uses the final choice.
            if row["selected"] is not None:
                comparable += 1
                same += (tip["best"] if tip else "n0") == row["selected"]
        output.append(dict(limit=limit, requests=requests, tokens=None if unknown else tokens,
                           upper_micro_cny=None if unknown else cost, unknown_routes=unknown,
                           comparable=comparable, same=same))
    return output


def repairs(rows):
    result = {}
    for strategy in "BCD":
        sample = [r for r in rows if r["strategy"] == strategy and r["status"] != "not_started"]
        applies = strategy != "D" and bool(sample)
        result[strategy] = dict(
            routes=len(sample), errors=sum(r["errors"] for r in sample),
            opportunities=sum(r["repair_opportunities"] for r in sample) if applies else None,
            next_gate_passes=sum(r["next_gate_passes"] for r in sample) if applies else None)
    return result

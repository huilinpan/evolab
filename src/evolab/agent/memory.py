"""Bounded, deterministic summaries. No state shared between routes or runs."""
from evolab.agent.model import encode

MAX_BYTES = 2048


def match(nodes, candidate):
    """Only byte-identical text can reuse a verdict. AST matches are advisory."""
    exact = next((n for n in nodes if n["sha256"] == candidate["sha256"]
                  and n["source"] == candidate["source"]), None)
    if exact:
        return exact, None
    similar = next((n["id"] for n in nodes if n["ast_hash"] == candidate["ast_hash"]), None)
    return None, similar


def summarize(task, node, step):
    action = step["action"]
    feedback = node["feedback"]
    loads = feedback.get("loads", {})
    gate = node.get("gate", {})
    timing = node.get("timing", {})
    return dict(id=node["id"], task=task, parent=node["parent_id"], action=action["action"],
                hypothesis=action["hypothesis"], expected=action["expected_effect"], risk=action["risk"],
                outcome=feedback["status"], example=feedback.get("example", {}).get("id"),
                code=feedback.get("code"), gate=gate.get("status"), score=feedback.get("G"),
                weakest=min(loads, key=loads.get) if loads else None,
                reused=node.get("reused"), ast_like=node.get("ast_like"),
                evidence=dict(model=step["model_event"], gate=gate.get("event"), timing=timing.get("event")))


def _brief(entry):
    # No source, model responses, diagnostics, case inputs or timing observations.
    fields = ("id", "parent", "outcome", "example", "code", "weakest", "score", "ast_like", "reused")
    view = {k: entry[k] for k in fields if entry[k] is not None}
    view.update(idea=entry["hypothesis"][:80], risk=entry["risk"][:48])
    return view


def _recommend(ctx, hits):
    legal = ctx["legal_parents"]
    for item in hits:
        if item["id"] in legal and item["outcome"] == "wrong_answer" and item.get("example"):
            return dict(parent=item["id"], reason="public_counterexample")
    if ctx["best_id"] in legal and ctx["best_id"] != "n0":
        return dict(parent=ctx["best_id"], reason="best_qualified")
    return dict(parent=legal[0], reason="available_parent")


def enrich(request, entries):
    """Keep recent distinct sources, then relevant older evidence. Drop history first."""
    ctx = request.context
    available = [e for e in reversed(entries) if e["task"] == ctx["task"] and not e["reused"]]
    if not available:
        return request
    latest = available[0]

    def relevance(item):
        error = item["code"] or item["outcome"]
        same_failure = (latest["gate"] != "eligible" or latest["outcome"] == "rejected") and (
            error == (latest["code"] or latest["outcome"]))
        same_load = bool(item["weakest"] and item["weakest"] == latest["weakest"])
        return (4 * same_failure + 2 * (item["id"] in ctx["legal_parents"]) + same_load
                + (item["parent"] == latest["parent"]))

    recent = [_brief(e) for e in available[:2]]
    others = sorted(available[2:], key=relevance, reverse=True)
    related = [_brief(e) for e in others if relevance(e)][:3]
    while recent:
        history = dict(recent=recent, related=related, suggestion=_recommend(ctx, recent + related))
        if len(encode(history).encode()) <= MAX_BYTES:
            trial = request.model_copy(update={"context": dict(ctx, memory=history)})
            if trial.input_bound + trial.max_output_tokens <= ctx["remaining"]["tokens"]:
                return trial
        (related or recent).pop()
    return request


def trace(request, entries):
    history = request.context.get("memory", {})
    ids = [item["id"] for group in ("recent", "related") for item in history.get(group, [])]
    return dict(hits=ids, suggestion=history.get("suggestion"),
                excluded=[e["id"] for e in entries if e["id"] not in ids])


def attempts(nodes, children):
    rows = []
    for ident in children:
        child = nodes[int(ident[1:])]
        rows.append(dict(parent=child["parent_id"], child=ident, passed=child["gate"]["status"] == "eligible",
                         outcome=child["feedback"]["status"],
                         accelerated=child["feedback"]["status"] == "qualified_local"))
    return rows


NON_FAILURE_OUTCOMES = frozenset({"qualified_local", "keep_baseline", "finish"})


def failure_summary(route):
    """Factual per-route failure summary across both pre-node and gate/dedup steps.

    Never guesses root causes; counts observed outcomes only.
    """
    counts = {}
    replayable = 0
    nodes = {n["id"]: n for n in route.get("nodes", ())}
    for step in route.get("steps", ()):
        outcome = step.get("outcome")
        if not outcome or outcome in NON_FAILURE_OUTCOMES:
            continue
        counts[outcome] = counts.get(outcome, 0) + 1
        node = nodes.get(step.get("node"))
        if node and isinstance(node.get("feedback", {}).get("example"), dict):
            replayable += 1
    repeated = [
        {"category": cat, "count": count}
        for cat, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if count >= 2
    ]
    return {
        "strategy": route.get("strategy"),
        "total_failures": sum(counts.values()),
        "by_category": counts,
        "replayable_public_examples": replayable,
        "repeated_categories": repeated,
    }

"""Versioned decisions from route-local prefixes. Never changes the final ranking."""
from dataclasses import dataclass

from evolab.agent import branch


@dataclass(frozen=True)
class Policy:
    name: str = "legacy"

    def options(self, nodes):
        return branch.options(nodes)

    def correction(self, error, context):
        return dict(status=error, hint="Return a valid allowed action for the current parent.")


class Guided(Policy):
    """Always retain the root. Offer at most one incumbent and one alternative."""

    def options(self, nodes):
        result = branch.options(nodes)
        root, *children = nodes
        visits = {n["id"]: 0 for n in nodes}
        for child in children:
            if "gate" in child:
                visits[child["parent_id"]] += 1
        pool = [(root, "baseline")]
        if len(children) >= 2:
            scored = [n for n in children if "gate" in n and "G" in n["feedback"]]
            incumbent = max(scored, key=lambda n: branch._priority(n, root["source"]), default=None)
            if incumbent:
                pool.append((incumbent, "best_measured"))
            failed = next((n for n in reversed(children)
                           if "gate" in n and n["feedback"].get("example") and not visits[n["id"]]), None)
            if failed:
                pool.append((failed, "public_counterexample"))
            elif incumbent:
                alternatives = [n for n in scored if n["ast_hash"] not in
                                {root["ast_hash"], incumbent["ast_hash"]}]
                if alternatives:
                    def priority(n):
                        return (-visits[n["id"]], branch._priority(n, root["source"]))
                    pool.append((max(alternatives, key=priority), "different_ast"))
        result["parents"] = [{k: n[k] for k in ("id", "source", "feedback")} for n, _ in pool]
        result["legal_parents"] = [n["id"] for n, _ in pool]
        result["parent_options"] = [dict(id=n["id"], reason=why, evaluated_children=visits[n["id"]])
                                    for n, why in pool]
        return result

    def correction(self, error, context):
        reply = dict(status=error, actions=list(context["actions"]))
        if error == "invalid_parent" or error == "invalid_parent_format":
            if error == "invalid_parent_format":
                reply["status"] = "invalid_action"
            reply.update(legal_parents=list(context["legal_parents"]),
                         hint="Choose parent_id from legal_parents. Do not invent or reuse an unavailable ID.")
        elif error == "invalid_source":
            reply.update(contract=context["contract"],
                         hint="Return one complete function with the exact signature. Use builtins only. "
                              "Remove imports, decorators, global state, file access and dynamic execution.")
        elif error == "repeated_hypothesis":
            previous = context["previous"]
            reply.update(previous_parent=previous["parent_id"], previous_idea=previous["hypothesis"][:80],
                         legal_parents=list(context["legal_parents"]),
                         hint="Change the algorithm or choose a different legal parent. Explain the difference.")
        else:
            reply.update(hint="Return a single JSON object with all fields for an allowed action.")
        return reply


LEGACY = Policy()
GUIDED = Guided("guided-v1")
GUIDED_V2 = Guided("guided-v2")


def resolve(name):
    if name == LEGACY.name:
        return LEGACY
    if name == GUIDED.name:
        return GUIDED
    if name == GUIDED_V2.name:
        return GUIDED_V2
    raise ValueError("unknown search policy")

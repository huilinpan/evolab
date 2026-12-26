"""D01 strategy C. Derive the public parent pool from the completed prefix only."""
from difflib import SequenceMatcher


def _changed_lines(base, candidate):
    matcher = SequenceMatcher(None, base.splitlines(), candidate.splitlines(), autojunk=False)
    return sum(max(j-i, y-x) for tag, i, j, x, y in matcher.get_opcodes() if tag != "equal")


def _priority(node, base):
    # Exploration only. Final qualification and selection still use the same rules as B.
    scores = node["feedback"]
    return (round(scores["G"], 2), scores["worst"], -_changed_lines(base, node["source"]),
            -int(node["id"][1:]))


def options(nodes):
    """Two accepted proposals per round. The opening pair explores the root."""
    root, *children = nodes
    pool = [root]
    if len(children) >= 2:
        measured = [n for n in children if "G" in n["feedback"]]
        if measured:
            pool.append(max(measured, key=lambda n: _priority(n, root["source"])))
        failed = next((n for n in reversed(children)
                       if "reused" not in n and "G" not in n["feedback"]), None)
        if failed and not any(n["parent_id"] == failed["id"] for n in children):
            pool.append(failed)

    parents = [{k: n[k] for k in ("id", "source", "feedback")} for n in pool]
    previous = children[-1] if children else None
    recent = None
    if previous:
        recent = {k: previous[k] for k in ("id", "parent_id", "hypothesis")}
    return dict(round=len(children)//2 + 1, slot=len(children)%2 + 1,
                legal_parents=[p["id"] for p in parents], parents=parents,
                previous=recent, rule="In slot 2 change the hypothesis or parent. Explain your parent choice.")


def repeated_hypothesis(action, context):
    previous = context["previous"]
    return (context["slot"] == 2 and previous["parent_id"] == action.parent_id
            and " ".join(previous["hypothesis"].casefold().split()) ==
            " ".join(action.hypothesis.casefold().split()))


def summary(nodes):
    evaluated = [n for n in nodes[1:] if "gate" in n]
    parents = [n["parent_id"] for n in evaluated]
    return dict(branched=len(set(parents)) < len(parents),
                departures=[n["id"] for n in evaluated
                            if int(n["parent_id"][1:]) != int(n["id"][1:]) - 1],
                repairs=[n["id"] for n in evaluated if n["parent_id"] != "n0"
                         and "G" not in nodes[int(n["parent_id"][1:])]["feedback"]])


def tree(nodes):
    children = {}
    for node in nodes[1:]:
        children.setdefault(node["parent_id"], []).append(node)

    def draw(parent, prefix):
        siblings = children.get(parent, [])
        for index, node in enumerate(siblings):
            last = index == len(siblings) - 1
            relation = "└─ " if last else "├─ "
            suffix = f" → {node['reused']}" if "reused" in node else ""
            yield f"{prefix}{relation}{node['id']}  {node['feedback']['status']}{suffix}"
            yield from draw(node["id"], prefix + ("   " if last else "│  "))

    return ["n0  baseline", *draw("n0", "")]

"""Reviewed public task adapters, isolated from the runnable development registry."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
import re

from evolab.benchmarks import public_loads
from evolab.benchmarks.tasks import PUBLIC, PublicCase
from evolab.contracts import Contract
from evolab.evaluator.paired import LOADS

# Bind each implementation to the reviewed public definition, including its
# examples, profile order and baseline. A changed draft needs a fresh review.
CONTRACTS = {
    "T01": "a6822241697e1c62b3f186adca7a56cb9e7b6b58b3d9dc20f87ccf5a01d86b7e",
    "T02": "cb7c1f3d8f855a385ba2fb733685d0c50a5d2f6b76452784eed95b790650b2a0",
    "T03": "a1eb65cc4dc1b416fc27c49c31fda7501a498295e328ce75cfd59c7813394c86",
    "T04": "f15615477f7704026a24f0cf9e073d5c7263643d9741942802c545b9be3e1119",
    "T05": "a2899b0c766ce272f636b64f909cee829c938fd071f10620670899c899853b1c",
    "T06": "8bd2c4fae18c6ba7da8b67a1cba6c4010a3aa3868f0e227781492c81c071d4ac",
}


class PublicSpec(Contract):
    id: str
    version: str
    entry: str
    description: str
    contract_sha256: str
    constraints: dict
    examples: tuple[PublicCase, ...]
    profiles: list[str]
    sizes: list[list[int]]


@dataclass(frozen=True)
class Suite:
    spec: PublicSpec
    baseline: str
    cases: list[PublicCase]
    groups: dict[str, list[PublicCase]]

    @property
    def profile_names(self):
        # Stable paired-engine positions. Display the task-specific names only.
        return dict(zip(LOADS, self.spec.profiles, strict=True))


def validate_args(rules, args):
    if type(args) is not list or len(args) != 2 or any(type(x) is not list for x in args):
        raise ValueError("two JSON arrays required")
    limits = rules["common"]["integer_input"]
    for name, items in zip(rules["argument_order"], args, strict=True):
        rule = rules["arguments"][name]
        kind = rule["items"]
        for item in items:
            if kind == "string":
                if (type(item) is not str or not rule["min_length"] <= len(item) <= rule["max_length"]
                        or not re.fullmatch("[a-z]*", item)):
                    raise ValueError(f"invalid string in {name}")
                continue
            if kind == "integer_pair" and (type(item) is not list or len(item) != 2):
                raise ValueError(f"expected pair in {name}")
            for v in item if kind == "integer_pair" else [item]:
                if type(v) is not int or not rule.get("min", limits["min"]) <= v <= rule.get("max", limits["max"]):
                    raise ValueError(f"invalid integer in {name}")
            if "interval" in rule and not 0 <= item[0] <= item[1] <= len(args[0]):
                raise ValueError("invalid interval")
        if rule.get("unique") and len(set(items)) != len(items):
            raise ValueError("duplicates")
        if rule.get("order") == "nondecreasing" and items != sorted(items):
            raise ValueError("unsorted")


def reference(task, values, queries):
    """Independent trusted oracles. No candidate or baseline calls."""
    if task == "T01":
        prefix = [0]
        for v in values:
            prefix.append(prefix[-1]+v)
        return [prefix[r]-prefix[l] for l, r in queries]
    if task == "T02":
        counts = Counter(values)
        same = sum(n*(n-1)//2 for n in counts.values())
        return [sum(n*counts[k+d] for k, n in counts.items()) if d else same for d in queries]
    if task == "T03":
        hits = Counter(word[:i] for word in values for i in range(len(word)+1))
        return [hits[p] for p in queries]
    if task == "T04":
        edges = defaultdict(set)
        for a, b in values:
            edges[a].add(b)
        distances, frontier, depth = {0: 0}, {0}, 0
        while frontier:
            depth += 1
            frontier = {v for u in frontier for v in edges[u] if v not in distances}
            distances.update(dict.fromkeys(frontier, depth))
        return [distances.get(v, -1) for v in queries]
    if task == "T05":
        bound = max(queries, default=0)
        costs, pending = {0: 0}, [0]
        for total in pending:
            for coin in values:
                nxt = total+coin
                if nxt <= bound and nxt not in costs:
                    costs[nxt] = costs[total]+1
                    pending.append(nxt)
        return [costs.get(x, -1) for x in queries]
    if task == "T06":
        # Merge sorted queries into the input, then restore the original order.
        result = [0]*len(queries)
        cursor = 0
        for pos in sorted(range(len(queries)), key=queries.__getitem__):
            while cursor < len(values) and values[cursor] < queries[pos]:
                cursor += 1
            result[pos] = cursor
        return result
    raise ValueError("unsupported public task")


def prepare(definition):
    raw = dict(definition)
    claimed = raw.pop("contract_sha256")
    actual = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    task, rules = raw["id"], raw["constraints"]
    if actual != claimed or actual != CONTRACTS.get(task):
        raise ValueError("unreviewed public contract")
    interface = PUBLIC[task]
    if raw["entry"] != interface.entry or tuple(rules["argument_order"]) != interface.args:
        raise ValueError("public signature mismatch")

    def case(name, args):
        validate_args(rules, args)
        return PublicCase(task=task, id=name, args=args, expected=reference(task, *args))

    examples = []
    for i, row in enumerate(raw["examples"]):
        sample = case(f"example-{i}", row["args"])
        if list(sample.expected) != row["expected"] or any(type(x) is not int for x in row["expected"]):
            raise ValueError("public example disagrees with reference")
        examples.append(sample)
    spec = PublicSpec(id=task, version=raw["version"], entry=raw["entry"], description=raw["contract"],
                      constraints=rules, contract_sha256=actual, examples=examples,
                      profiles=raw["profiles"], sizes=raw["sizes"])
    cases = examples + [case(name, args) for name, args in public_loads.checks(task)]
    groups = {}
    for mode, slot in enumerate(LOADS):
        groups[slot] = []
        for n, q in spec.sizes:
            args = public_loads.workload(task, mode, n, q)
            if list(map(len, args)) != [n, q]:
                raise ValueError("wrong workload size")
            groups[slot].append(case(f"profile-{mode}-{n}-{q}", args))
    return Suite(spec, raw["source"], cases, groups)

"""Versioned development contracts. Only the controller owns cases and answers."""
import random
from collections import Counter
from dataclasses import dataclass
from typing import Literal

from pydantic import StrictInt, model_validator

from evolab.benchmarks import d01
from evolab.benchmarks.fixtures import BASELINE
from evolab.contracts import Case, Contract, Natural
from evolab.evaluator.paired import LOADS, PROTOCOL, workloads


class OrderCase(Contract):
    id: str
    orders: tuple[tuple[Natural, StrictInt], ...]
    customers: tuple[Natural, ...]
    expected: tuple[StrictInt, ...]

    @model_validator(mode="after")
    def check(self):
        if len(self.customers) != len(self.expected):
            raise ValueError("one net total per query required")
        return self


class TextCase(Contract):
    id: str
    documents: tuple[str, ...]
    terms: tuple[str, ...]
    expected: tuple[Natural, ...]

    @model_validator(mode="after")
    def check(self):
        if len(self.terms) != len(self.expected) or any(t.split() != [t] for t in self.terms):
            raise ValueError("one document count per nonempty single token required")
        return self


class QuerySpec(Contract):
    id: Literal["D02", "D03"]
    version: str
    entry: str
    description: str
    seed: int
    random_count: int = 128
    examples: tuple[OrderCase | TextCase, ...]


@dataclass(frozen=True)
class Task:
    entry: str
    args: tuple[str, str]
    baseline: str
    hotspot: str

    @property
    def contract(self):
        return f"{self.entry}({', '.join(self.args)}) -> list[int]. One function. No imports."


TASKS = {
    "D01": Task("rolling_unique", ("events", "window"), BASELINE,
                "Baseline repeatedly scans the active window for each event."),
    "D02": Task("net_sales", ("orders", "customers"),
                """def net_sales(orders, customers):
    return [sum(amount for buyer, amount in orders if buyer == target)
            for target in customers]
""", "Baseline scans the order list once per requested customer."),
    "D03": Task("document_frequency", ("documents", "terms"),
                """def document_frequency(documents, terms):
    words = [doc.casefold().split() for doc in documents]
    return [sum(key in line for line in words) for key in map(str.casefold, terms)]
""", "Baseline scans all tokenized documents for each query."),
}


# Signatures only. Search, calibration and replay retain the development allowlist.
PUBLIC = {
    "T01": Task("interval_totals", ("values", "ranges"), "", "Each range creates and sums a slice."),
    "T02": Task("sparse_pairs", ("keys", "distances"), "", "Each distance scans every index pair."),
    "T03": Task("prefix_hits", ("words", "prefixes"), "", "Each query scans every word."),
    "T04": Task("hop_counts", ("edges", "targets"), "", "Each traversal repeatedly scans all edges."),
    "T05": Task("coin_counts", ("coins", "totals"), "", "Costs are rebuilt for every target."),
    "T06": Task("lower_bounds", ("sorted_values", "targets"), "", "Already uses binary search per query."),
}


def signature(task):
    return PUBLIC[task] if task in PUBLIC else TASKS[task]


class PublicCase(Contract):
    id: str
    task: Literal["T01", "T02", "T03", "T04", "T05", "T06"]
    args: tuple[tuple[StrictInt | str | tuple[StrictInt, StrictInt], ...],
                tuple[StrictInt | str | tuple[StrictInt, StrictInt], ...]]
    expected: tuple[StrictInt, ...]

    @model_validator(mode="after")
    def check(self):
        if len(self.expected) != len(self.args[1]):
            raise ValueError("one answer per query required")
        return self


def _spec(task):
    if task == "D02":
        return QuerySpec(id=task, version="1.0.0", entry=TASKS[task].entry, seed=20261222,
            description="orders 为 (非负客户 ID, 带符号整数分) 元组列表，负数为退款。按 customers 列表原顺序返回每人的全部净额，缺失为 0，保留重复查询。不得修改任一输入。",
            examples=(
                OrderCase(id="empty", orders=[], customers=[], expected=[]),
                OrderCase(id="refund", orders=[(7,120),(2,15),(7,-50)], customers=[7,2], expected=[70,15]),
                OrderCase(id="missing", orders=[], customers=[1,1], expected=[0,0]),
                OrderCase(id="negative", orders=[(0,-5)], customers=[0,1,0], expected=[-5,0,-5]),
                OrderCase(id="zero", orders=[(2,9),(2,-9),(1,0)], customers=[1,2], expected=[0,0])))
    if task == "D03":
        return QuerySpec(id=task, version="1.0.0", entry=TASKS[task].entry, seed=20261223,
            description="documents 为文本列表，terms 为非空单词列表。两侧用 str.casefold()，文档用 split() 按空白分词，保留标点。按查询原顺序返回包含完整词的文档数，单篇最多计一次，重复文档独立计数。不得修改输入。",
            examples=(
                TextCase(id="empty", documents=[], terms=[], expected=[]),
                TextCase(id="within_doc", documents=["Red red blue","RED"], terms=["red","BLUE"], expected=[2,1]),
                TextCase(id="exact", documents=["a! aa","a\tb",""], terms=["a","A!","x"], expected=[1,1,0]),
                TextCase(id="unicode", documents=["Straße 猫","猫"], terms=["STRASSE","猫","猫"], expected=[1,2,2]),
                TextCase(id="copies", documents=["z","z"], terms=["z"], expected=[2])))
    raise ValueError("unsupported task")


def reference(case):
    if isinstance(case, OrderCase):
        totals = Counter()
        for buyer, amount in case.orders:
            totals[buyer] += amount
        return tuple(totals[buyer] for buyer in case.customers)
    counts = Counter()
    for doc in case.documents:
        counts.update({word.casefold() for word in doc.split()})
    return tuple(counts[t.casefold()] for t in case.terms)


def _generate(task, rng, ident, n, queries, load=None):
    span = {"sparse": n*8, "dense": 64, "repeated": 4, "distinct": n}.get(load, rng.randint(1,32))
    def key(i):
        return i if load == "distinct" else rng.randrange(span)
    targets = [rng.randrange(span+2) for _ in range(queries)]
    if task == "D02":
        orders = [(key(i), rng.choice([0, -1, 1, 10**12, rng.randrange(-5000,5000)])) for i in range(n)]
        case = OrderCase(id=ident, orders=orders, customers=targets, expected=[0]*queries)
    else:
        vocab = ["x", "X", "猫", "x!", "Straße", "STRASSE", "å"]
        def word(k):
            return vocab[k] if k < len(vocab) and not load else f"t{k}"
        docs = []
        for i in range(n):
            size = {"sparse": 2, "dense": 12, "repeated": 8, "distinct": 1}.get(load, rng.randrange(9))
            docs.append(rng.choice([" ", "  ", "\t", "\n"]).join(word(key(i)) for _ in range(size)))
        terms = [word(t).upper() if i%2 else word(t) for i,t in enumerate(targets)]
        case = TextCase(id=ident, documents=docs, terms=terms, expected=[0]*queries)
    return case.model_copy(update={"expected":reference(case)})


def load_task(task):
    if task == "D01":
        spec, cases = d01.load_cases()
        return spec, cases, dict(workloads())
    spec = _spec(task)
    cases = list(spec.examples)
    for example in cases:
        if reference(example) != example.expected:
            raise ValueError(f"reference disagrees with {example.id}")
    rng = random.Random(spec.seed)
    for i in range(spec.random_count):
        cases.append(_generate(task, rng, f"seed-{i:03d}", rng.randrange(49), rng.randrange(17)))
    groups = {load: [_generate(task, random.Random(f"{spec.seed}/{load}/{n}"),
                               f"{load}-{n}", n, 96, load) for n in PROTOCOL["sizes"]]
              for load in LOADS}
    return spec, cases, groups


def task_of(cases):
    if cases and type(cases[0]) is PublicCase:
        if any(type(c) is not PublicCase or c.task != cases[0].task for c in cases):
            raise ValueError("expected a single public task")
        return cases[0].task
    types = {Case:"D01", OrderCase:"D02", TextCase:"D03"}
    if not cases or type(cases[0]) not in types or any(type(c) is not type(cases[0]) for c in cases):
        raise ValueError("expected a nonempty single-task case batch")
    return types[type(cases[0])]


def inputs(cases):
    task = task_of(cases)
    a, b = signature(task).args
    if task in PUBLIC:
        return [{a: c.args[0], b: c.args[1]} for c in cases]
    return [{a: getattr(c,a), b: getattr(c,b)} for c in cases]

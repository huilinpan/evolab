"""Validate the nested public projection at the development transport boundary."""
from functools import lru_cache
from typing import Literal

from evolab.agent.model import Node, Text, encode
from evolab.benchmarks import d01, tasks
from evolab.contracts import Contract, Natural

Load = Literal["sparse", "dense", "repeated", "distinct"]
Status = Literal["baseline", "duplicate", "qualified_local", "keep_baseline", "rejected",
                 "wrong_answer", "invalid_type", "input_mutated", "syntax_error", "runtime_error",
                 "timeout", "memory_limit", "output_limit", "protocol_error", "truncated",
                 "invalid_finish", "invalid_parent", "invalid_action", "invalid_source",
                 "repeated_hypothesis"]
Code = Literal["wrong_answer", "invalid_type", "input_mutated", "syntax_error", "runtime_error",
               "timeout", "memory_limit", "output_limit", "protocol_error", "protocol_limit", "load_failed"]


class Parent(Contract):
    id: Node
    source: str


class Previous(Contract):
    id: Node
    parent_id: Node
    hypothesis: Text


class Hint(Contract):
    id: Node
    parent: Node
    outcome: Status
    example: str | None = None
    code: Code | None = None
    weakest: Load | None = None
    score: float | None = None
    ast_like: Node | None = None
    reused: Node | None = None
    idea: str
    risk: str


class Suggestion(Contract):
    parent: Node
    reason: Literal["public_counterexample", "best_qualified", "available_parent"]


class History(Contract):
    recent: list[Hint]
    related: list[Hint]
    suggestion: Suggestion


class Feedback(Contract):
    status: Status
    original: Node | None = None
    result: "Feedback | None" = None
    hint: str | None = None
    code: Code | None = None
    G: float | None = None
    worst: float | None = None
    interval: list[float] | None = None
    loads: dict[Load, float] | None = None
    example: dict | None = None


class BranchParent(Parent):
    feedback: Feedback


class Remaining(Contract):
    proposals: Natural
    requests: Natural
    tokens: Natural


class Context(Contract):
    task: Literal["D01", "D02", "D03"]
    prompt_version: str
    version: str
    description: str
    contract: str
    hotspot: str
    examples: list[dict]
    actions: list[str]
    propose_fields: list[str]
    finish_fields: list[str]
    legal_parents: list[Node]
    best_id: Node
    remaining: Remaining
    feedback: Feedback
    memory: History | None = None
    parent: Parent | None = None
    parents: list[BranchParent] | None = None
    previous: Previous | None = None
    round: Natural | None = None
    slot: Natural | None = None
    rule: str | None = None


@lru_cache(maxsize=3)
def _public(task):
    spec = d01.load_cases()[0] if task == "D01" else tasks._spec(task)
    return spec, [c.model_dump(mode="json") for c in spec.examples]


def _feedback(item, examples):
    while item:
        if item.hint is not None and item.hint != "Return a valid allowed action for the current parent.":
            raise ValueError("unknown feedback hint")
        if item.example is not None:
            case = item.example.copy()
            actual = case.pop("actual", None)
            index = case.pop("index", None)
            if (item.status != "wrong_answer" or encode(case) not in {encode(e) for e in examples}
                    or type(index) is not int or index < 0 or not isinstance(actual, list)
                    or len(actual) > len(case["expected"]) + 1 or any(type(x) is not int for x in actual)):
                raise ValueError("unpublished feedback")
            expected = case["expected"]
            first = next((i for i, pair in enumerate(zip(expected, actual)) if pair[0] != pair[1]),
                         min(len(expected), len(actual)))
            if actual == expected or index != first:
                raise ValueError("feedback does not identify the first difference")
        item = item.result


def validate_context(raw, strategy, structured):
    ctx = Context.model_validate(raw, strict=True)
    spec, examples = _public(ctx.task)
    info = tasks.TASKS[ctx.task]
    proposal = ["parent_id", "hypothesis", "expected_effect", "risk", "source"]
    finish = ["node_id", "reason", "risk"]
    if strategy == "C":
        proposal.append("parent_reason")
    if structured:
        proposal.insert(0, "action")
        if strategy != "A":
            finish.insert(0, "action")
    kind = "branch" if strategy == "C" else "linear"
    if ctx.prompt_version != f"{ctx.task.lower()}-{kind}-v1":
        raise ValueError("unexpected task prompt")
    if (encode(ctx.examples) != encode(examples)
            or (ctx.version, ctx.description, ctx.contract, ctx.hotspot)
            != (spec.version, spec.description, info.contract, info.hotspot)
            or ctx.propose_fields != proposal or ctx.finish_fields != finish
            or ctx.actions != (["propose"] if strategy == "A" else ["propose", "finish"])):
        raise ValueError("unexpected public task or actions")
    if strategy == "C":
        if ctx.rule != "In slot 2 change the hypothesis or parent. Explain your parent choice.":
            raise ValueError("unexpected branch rule")
        if ctx.parent or not ctx.parents or [p.id for p in ctx.parents] != ctx.legal_parents:
            raise ValueError("invalid branch parents")
    elif (not ctx.parent or ctx.parents or ctx.legal_parents != [ctx.parent.id]
          or any(k in raw for k in ("rule", "slot", "round", "previous", "parents"))):
        raise ValueError("invalid linear parent")
    for item in [ctx.feedback, *(p.feedback for p in ctx.parents or [])]:
        _feedback(item, examples)
    if ctx.memory:
        for hint in ctx.memory.recent + ctx.memory.related:
            if hint.example is not None and hint.example not in {e["id"] for e in examples}:
                raise ValueError("unpublished memory example")

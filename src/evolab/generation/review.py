"""Public review evidence and a small set of independently checkable probes."""
import ast

from evolab.generation.acceptance import EventInput, RankingInput, checked
from evolab.generation.spec import CollapseSpec


def deletions(inputs):
    data = inputs.model_dump()
    for name, values in data.items():
        for i in range(len(values)):
            yield type(inputs)(**(data | {name: values[:i] + values[i+1:]}))


def with_probes(plan):
    """Include tiny witnesses and every one-item deletion before considering repairs."""
    if isinstance(plan.spec, CollapseSpec):
        seeds = [EventInput(events=events) for events in ((4, 1, 4), (1, 1), (1, -1))]
    else:
        seeds = [RankingInput(orders=rows, customers=ids) for rows, ids in (
            ([], [2, 1]), ([(1, -1, "refund")], [1, 2]),
            ([(2, 1, "cancelled")], [1, 2]), ([(2, 1, "paid")], [1, 2]),
            ([], [1, 1]), ([(1, 1, "paid")], []),
        )]
    existing = {case.inputs for case in plan.public + plan.properties}
    probes = []
    for item in seeds + [item for seed in seeds for item in deletions(seed)]:
        if item not in existing:
            existing.add(item)
            probes.append(checked(plan.spec, f"probe-{len(probes)}", item))
    return plan.model_copy(update={"properties": plan.properties + tuple(probes)})


SUGGESTIONS = {
    "non_adjacent": "只比较相邻事件。编号在另一段再次出现时仍应保留。",
    "run_order": "按原顺序输出每一段的首个事件。",
    "refund": "净额直接加带符号金额，实付口径跳过退款。",
    "cancelled": "累加前排除已取消订单。",
    "tie_break": "用金额降序、客户编号升序组成完整排序键。",
    "ranking": "只对去重后的查询客户排名，缺失金额按零。",
    "mutation": "对副本排序或聚合，保留两个入参的内容与顺序。",
    "type": "返回只含整数的列表，布尔值不能作为编号。",
}


def _rule(example):
    if example["status"] == "input_mutated":
        return "mutation"
    if example["status"] == "invalid_type":
        return "type"
    if "events" in example:
        expected = example["expected"]
        return "non_adjacent" if len(set(expected)) < len(expected) else "run_order"
    states = {row[2] for row in example["orders"]}
    if states == {"refund"}:
        return "refund"
    if states == {"cancelled"}:
        return "cancelled"
    if not states and len(set(example["customers"])) > 1:
        return "tie_break"
    return "ranking"


def location(source, rule):
    nodes = list(ast.walk(ast.parse(source)))
    for node in nodes:
        if rule == "refund" and isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "abs":
            return node
        if rule == "tie_break" and isinstance(node, ast.Lambda):
            return node
        if rule == "mutation" and isinstance(node, ast.Attribute) and node.attr in ("sort", "reverse", "clear", "pop"):
            return node
        if rule == "non_adjacent" and isinstance(node, ast.Compare) and isinstance(node.ops[0], ast.NotIn):
            return node
    return next((node for node in nodes if isinstance(node, ast.Return)), nodes[1])


def findings(source, plan, report):
    if not report["static"]["passed"]:
        return [dict(basis="static", impact="未进入容器", reason=report["static"]["reason"],
                     suggestion="检查语法、函数签名、导入和调用限制。")]
    failed = report.get("development_failures", {})
    if not failed:
        return []
    passed = {case.inputs for case in plan.public + plan.properties if case.id not in failed}

    def size(key):
        data = failed[key]
        return sum(len(data.get(field, [])) for field in plan.spec.args)

    key = min(failed, key=size)
    example = failed[key]
    case = next(c for c in plan.public + plan.properties if c.id == key)
    rule = _rule(example)
    line = location(source, rule).lineno
    return [dict(basis="observed", example=example, line=line, rule=rule,
                 minimal=all(smaller in passed for smaller in deletions(case.inputs)),
                 impact=example["status"], suggestion=SUGGESTIONS[rule],
                 location_basis="heuristic")]

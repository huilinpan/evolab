"""Handwritten D02 and D03 response sets for exercising the shared planner."""
from dataclasses import dataclass

from evolab.agent.model import simulated


@dataclass(frozen=True)
class Script:
    example: str
    ideas: tuple[str, str, str]
    risk: str
    sources: tuple[str, str, str]


SCRIPTS = {
    "D02": Script("refund", ("按客户建立金额查找表。", "退款反例说明必须累计所有带符号金额。",
                             "按客户收集流水后求和，避免覆盖同一客户的前一笔金额。"),
        "检查同一客户的多笔流水、净退款和缺失客户。",
        ("""def net_sales(orders, customers):
    lookup = dict(orders)
    return [lookup.get(key, 0) for key in customers]
""",
         """def net_sales(orders, customers):
    totals = {}
    for customer, amount in orders:
        totals[customer] = totals.get(customer, 0) + amount
    return [totals.get(c, 0) for c in customers]
""",
         """def net_sales(orders, customers):
    groups = {}
    for customer, amount in orders:
        groups.setdefault(customer, []).append(amount)
    totals = {key: sum(amounts) for key, amounts in groups.items()}
    return [totals.get(c, 0) for c in customers]
""")),
    "D03": Script("within_doc", ("一次扫描建立词频表。", "篇内重复反例要求先对每篇的词项去重。",
                                 "记录每个词项最后计入的文档编号，跳过同一篇内的重复出现。"),
        "检查同篇重复、大小写折叠和完整词边界。",
        ("""def document_frequency(documents, terms):
    counts = {}
    for doc in documents:
        for word in doc.casefold().split():
            counts[word] = counts.get(word, 0) + 1
    return [counts.get(t.casefold(), 0) for t in terms]
""",
         """def document_frequency(documents, terms):
    counts = {}
    for doc in documents:
        for word in set(doc.casefold().split()):
            counts[word] = counts.get(word, 0) + 1
    return [counts.get(t.casefold(), 0) for t in terms]
""",
         """def document_frequency(documents, terms):
    last = {}
    counts = {}
    for i, doc in enumerate(documents):
        for word in doc.casefold().split():
            if last.get(word) != i:
                last[word] = i
                counts[word] = counts.get(word, 0) + 1
    return [counts.get(t.casefold(), 0) for t in terms]
""")),
}


class QueryDemo:
    origin = "handwritten_simulation"

    def __init__(self, task):
        self.task = task
        self.name = f"{task.lower()}-script-v1"

    def complete(self, request):
        ctx = request.context
        if ctx["task"] != self.task:
            raise ValueError("wrong task for simulation")
        script = SCRIPTS[self.task]
        branch = request.strategy == "C"
        legal = ctx["legal_parents"]
        feedback = ctx["feedback"]
        repair = ctx.get("memory", {}).get("suggestion", {}).get("parent", "n1")
        if request.turn == 1:
            index, parent, reason = 0, "n0", "从基线的重复遍历入手。"
        elif (feedback.get("status") == "wrong_answer"
              and feedback.get("example", {}).get("id") == script.example):
            index, parent = 1, legal[0]
            reason = f"根据 {script.example} 的首处错答重新选择聚合规则。"
        elif (branch and "G" in feedback and any(
                p["id"] == repair and p["source"] == script.sources[0]
                and p["feedback"].get("example", {}).get("id") == script.example
                for p in ctx["parents"])):
            index, parent = 2, repair
            reason = f"已有复测结果，回到 {repair} 用另一种方法处理 {script.example}。"
        else:
            return simulated(request, dict(action="finish", node_id=ctx["best_id"],
                reason="根据已完成的开发集结果结束。", risk="未验证留出集。"))
        action = dict(action="propose", parent_id=parent, source=script.sources[index],
                      hypothesis=script.ideas[index], expected_effect="减少批量查询时的重复扫描。",
                      risk=script.risk)
        if branch:
            action["parent_reason"] = reason
        return simulated(request, action)

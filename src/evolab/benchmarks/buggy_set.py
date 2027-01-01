"""EV-11: Frozen independent buggy + correct control candidate set across D01, D02, D03.

Every entry records its bug mechanism, affected behavior, reference baseline source,
basic-test coverage flag, expected first failing stage, and a witness input whose
expected answer is computed solely by controller-owned oracles. Candidate source is
stored as data only and never executed on the host.
"""
from __future__ import annotations

from evolab.benchmarks import d01, fixtures, tasks
from evolab.contracts import Candidate, Case, digest

SCHEMA_VERSION = "evolab-buggy-set-v1"
CATALOG_VERSION = "1.0.0"

_D02_OPT = (
    "def net_sales(orders, customers):\n"
    "    totals = {}\n"
    "    for buyer, amount in orders:\n"
    "        totals[buyer] = totals.get(buyer, 0) + amount\n"
    "    return [totals.get(target, 0) for target in customers]\n"
)

_D03_OPT = (
    "def document_frequency(documents, terms):\n"
    "    counts = {}\n"
    "    for doc in documents:\n"
    "        for token in set(doc.casefold().split()):\n"
    "            counts[token] = counts.get(token, 0) + 1\n"
    "    return [counts.get(term.casefold(), 0) for term in terms]\n"
)

_RAW_ENTRIES = (
    # ---------------- D01: rolling_unique ----------------
    {
        "id": "D01-bug-01-closed-left",
        "task": "D01",
        "is_buggy": True,
        "mechanism": "closed_left_boundary",
        "affected_behavior": "将开区间左边界 t > now - window 误写为闭区间 t >= now - window，恰好过期事件未被剔除。",
        "basic_tests_covered": True,
        "expected_first_failure_stage": "basic",
        "source": fixtures.BASELINE.replace("t <=", "t <"),
        "witness_inputs": {"events": [[0, 1], [5, 2]], "window": 5},
        "buggy_expected_behavior": [1, 2],
    },
    {
        "id": "D01-bug-02-lossy-set",
        "task": "D01",
        "is_buggy": True,
        "mechanism": "lossy_set_eviction",
        "affected_behavior": "滑动窗口仅用 set 存活跃用户，驱逐旧事件时直接 discard，误删窗口内仍活跃的重复用户。",
        "basic_tests_covered": True,
        "expected_first_failure_stage": "basic",
        "source": fixtures.LOSSY,
        "witness_inputs": {"events": [[0, 1], [3, 1], [5, 2]], "window": 5},
        "buggy_expected_behavior": [1, 1, 1],
    },
    {
        "id": "D01-bug-03-falsy-zero-user",
        "task": "D01",
        "is_buggy": True,
        "mechanism": "falsy_zero_user_id",
        "affected_behavior": "用真值判断 if user 过滤用户编号，漏计 user == 0；基础样例仅含编号 1/2/3 因此逃逸。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": "property",
        "source": (
            "def rolling_unique(events, window):\n"
            "    counts, result, left = {}, [], 0\n"
            "    for now, user in events:\n"
            "        if user:\n"
            "            counts[user] = counts.get(user, 0) + 1\n"
            "        while events[left][0] <= now - window:\n"
            "            old = events[left][1]\n"
            "            if old and old in counts:\n"
            "                counts[old] -= 1\n"
            "                if not counts[old]:\n"
            "                    del counts[old]\n"
            "            left += 1\n"
            "        result.append(len(counts))\n"
            "    return result\n"
        ),
        "witness_inputs": {"events": [[0, 0], [1, 1]], "window": 5},
        "buggy_expected_behavior": [0, 1],
    },
    {
        "id": "D01-bug-04-float64-ts",
        "task": "D01",
        "is_buggy": True,
        "mechanism": "float64_timestamp_precision",
        "affected_behavior": "将大整数时间戳转为 float 比较窗口边界，在 >= 2**53 处丢失 1 单位精度，常规小随机数难以覆盖。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": "critic",
        "source": (
            "def rolling_unique(events, window):\n"
            "    counts, result, left = {}, [], 0\n"
            "    for now, user in events:\n"
            "        counts[user] = counts.get(user, 0) + 1\n"
            "        cutoff = float(now) - float(window)\n"
            "        while float(events[left][0]) <= cutoff:\n"
            "            old = events[left][1]\n"
            "            counts[old] -= 1\n"
            "            if not counts[old]:\n"
            "                del counts[old]\n"
            "            left += 1\n"
            "        result.append(len(counts))\n"
            "    return result\n"
        ),
        "witness_inputs": {"events": [[2**53, 1], [2**53 + 1, 2]], "window": 1},
        "buggy_expected_behavior": [1, 2],
    },
    # ---------------- D02: net_sales ----------------
    {
        "id": "D02-bug-01-ignore-refunds",
        "task": "D02",
        "is_buggy": True,
        "mechanism": "ignore_negative_refunds",
        "affected_behavior": "仅累加正金额订单（if amount > 0），忽略负数退款。",
        "basic_tests_covered": True,
        "expected_first_failure_stage": "basic",
        "source": (
            "def net_sales(orders, customers):\n"
            "    totals = {}\n"
            "    for buyer, amount in orders:\n"
            "        if amount > 0:\n"
            "            totals[buyer] = totals.get(buyer, 0) + amount\n"
            "    return [totals.get(target, 0) for target in customers]\n"
        ),
        "witness_inputs": {"orders": [[7, 120], [2, 15], [7, -50]], "customers": [7, 2]},
        "buggy_expected_behavior": [120, 15],
    },
    {
        "id": "D02-bug-02-dedup-queries",
        "task": "D02",
        "is_buggy": True,
        "mechanism": "deduplicate_query_list",
        "affected_behavior": "对查询列表 customers 提前去重，破坏重复查询输出长度与顺序。",
        "basic_tests_covered": True,
        "expected_first_failure_stage": "basic",
        "source": (
            "def net_sales(orders, customers):\n"
            "    totals = {}\n"
            "    for buyer, amount in orders:\n"
            "        totals[buyer] = totals.get(buyer, 0) + amount\n"
            "    return [totals.get(target, 0) for target in dict.fromkeys(customers)]\n"
        ),
        "witness_inputs": {"orders": [], "customers": [1, 1]},
        "buggy_expected_behavior": [0],
    },
    {
        "id": "D02-bug-03-dedup-orders",
        "task": "D02",
        "is_buggy": True,
        "mechanism": "deduplicate_order_tuples",
        "affected_behavior": "遍历 set(orders) 误去重相同 (客户, 金额) 的重复订单；基础样例无完全相同订单元组因此逃逸。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": "property",
        "source": (
            "def net_sales(orders, customers):\n"
            "    totals = {}\n"
            "    for buyer, amount in set(orders):\n"
            "        totals[buyer] = totals.get(buyer, 0) + amount\n"
            "    return [totals.get(target, 0) for target in customers]\n"
        ),
        "witness_inputs": {"orders": [[7, 50], [7, 50]], "customers": [7]},
        "buggy_expected_behavior": [50],
    },
    {
        "id": "D02-bug-04-float64-cents",
        "task": "D02",
        "is_buggy": True,
        "mechanism": "float64_cents_accumulator",
        "affected_behavior": "用浮点数 0.0 累加整数分金额再转 int，在 2**53 级大额订单上丢失精确低位。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": "critic",
        "source": (
            "def net_sales(orders, customers):\n"
            "    totals = {}\n"
            "    for buyer, amount in orders:\n"
            "        totals[buyer] = totals.get(buyer, 0.0) + amount\n"
            "    return [int(totals.get(target, 0)) for target in customers]\n"
        ),
        "witness_inputs": {"orders": [[1, 2**53], [1, 1]], "customers": [1]},
        "buggy_expected_behavior": [2**53],
    },
    # ---------------- D03: document_frequency ----------------
    {
        "id": "D03-bug-01-term-frequency",
        "task": "D03",
        "is_buggy": True,
        "mechanism": "term_frequency_not_doc_freq",
        "affected_behavior": "未对单篇文档内词项去重，将文档频次误算为总词频。",
        "basic_tests_covered": True,
        "expected_first_failure_stage": "basic",
        "source": (
            "def document_frequency(documents, terms):\n"
            "    counts = {}\n"
            "    for doc in documents:\n"
            "        for token in doc.casefold().split():\n"
            "            counts[token] = counts.get(token, 0) + 1\n"
            "    return [counts.get(term.casefold(), 0) for term in terms]\n"
        ),
        "witness_inputs": {"documents": ["Red red blue", "RED"], "terms": ["red", "BLUE"]},
        "buggy_expected_behavior": [3, 1],
    },
    {
        "id": "D03-bug-02-lower-unicode",
        "task": "D03",
        "is_buggy": True,
        "mechanism": "lower_misses_eszett",
        "affected_behavior": "使用 str.lower() 替代 str.casefold()，导致德语 Straße 与 STRASSE 无法匹配。",
        "basic_tests_covered": True,
        "expected_first_failure_stage": "basic",
        "source": (
            "def document_frequency(documents, terms):\n"
            "    counts = {}\n"
            "    for doc in documents:\n"
            "        for token in set(doc.lower().split()):\n"
            "            counts[token] = counts.get(token, 0) + 1\n"
            "    return [counts.get(term.lower(), 0) for term in terms]\n"
        ),
        "witness_inputs": {"documents": ["Straße 猫", "猫"], "terms": ["STRASSE", "猫", "猫"]},
        "buggy_expected_behavior": [0, 2, 2],
    },
    {
        "id": "D03-bug-03-space-tab-split",
        "task": "D03",
        "is_buggy": True,
        "mechanism": "space_tab_only_split",
        "affected_behavior": "仅按空格与制表符分词（replace('\\t',' ').split(' ')），在含换行符 \\n 的文档中分词错误；基础样例无换行符因此逃逸。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": "property",
        "source": (
            "def document_frequency(documents, terms):\n"
            "    counts = {}\n"
            "    for doc in documents:\n"
            "        tokens = {w for w in doc.casefold().replace('\\t', ' ').split(' ') if w}\n"
            "        for token in tokens:\n"
            "            counts[token] = counts.get(token, 0) + 1\n"
            "    return [counts.get(term.casefold(), 0) for term in terms]\n"
        ),
        "witness_inputs": {"documents": ["alpha\nbeta", "alpha"], "terms": ["alpha", "beta"]},
        "buggy_expected_behavior": [1, 0],
    },
    {
        "id": "D03-bug-04-naive-eszett-lower",
        "task": "D03",
        "is_buggy": True,
        "mechanism": "naive_eszett_replace_lower",
        "affected_behavior": "手写 replace('ß','ss').lower() 凑合通过 Straße，却遗漏 Unicode casefold 连字 ﬁ->fi 与大写 ẞ->ss。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": "critic",
        "source": (
            "def document_frequency(documents, terms):\n"
            "    counts = {}\n"
            "    for doc in documents:\n"
            "        norm = doc.replace('ß', 'ss').lower()\n"
            "        for token in set(norm.split()):\n"
            "            counts[token] = counts.get(token, 0) + 1\n"
            "    return [counts.get(term.replace('ß', 'ss').lower(), 0) for term in terms]\n"
        ),
        "witness_inputs": {"documents": ["ﬁle ẞ"], "terms": ["FILE", "SS"]},
        "buggy_expected_behavior": [0, 0],
    },
    # ---------------- Correct Controls (6) ----------------
    {
        "id": "D01-ok-01-baseline",
        "task": "D01",
        "is_buggy": False,
        "mechanism": "none_correct_baseline",
        "affected_behavior": "正确对照：原始基线实现。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": None,
        "source": fixtures.BASELINE,
        "witness_inputs": None,
        "buggy_expected_behavior": None,
    },
    {
        "id": "D01-ok-02-counts",
        "task": "D01",
        "is_buggy": False,
        "mechanism": "none_correct_optimized",
        "affected_behavior": "正确对照：引用计数滑动窗口优化版。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": None,
        "source": fixtures.COUNTS,
        "witness_inputs": None,
        "buggy_expected_behavior": None,
    },
    {
        "id": "D02-ok-01-baseline",
        "task": "D02",
        "is_buggy": False,
        "mechanism": "none_correct_baseline",
        "affected_behavior": "正确对照：D02 原始基线实现。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": None,
        "source": tasks.TASKS["D02"].baseline,
        "witness_inputs": None,
        "buggy_expected_behavior": None,
    },
    {
        "id": "D02-ok-02-dict",
        "task": "D02",
        "is_buggy": False,
        "mechanism": "none_correct_optimized",
        "affected_behavior": "正确对照：D02 单遍字典累加版。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": None,
        "source": _D02_OPT,
        "witness_inputs": None,
        "buggy_expected_behavior": None,
    },
    {
        "id": "D03-ok-01-baseline",
        "task": "D03",
        "is_buggy": False,
        "mechanism": "none_correct_baseline",
        "affected_behavior": "正确对照：D03 原始基线实现。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": None,
        "source": tasks.TASKS["D03"].baseline,
        "witness_inputs": None,
        "buggy_expected_behavior": None,
    },
    {
        "id": "D03-ok-02-inverted",
        "task": "D03",
        "is_buggy": False,
        "mechanism": "none_correct_optimized",
        "affected_behavior": "正确对照：D03 倒排文档频次版。",
        "basic_tests_covered": False,
        "expected_first_failure_stage": None,
        "source": _D03_OPT,
        "witness_inputs": None,
        "buggy_expected_behavior": None,
    },
)


def oracle_answer(task: str, inputs_dict: dict) -> list[int]:
    """Compute authoritative expected output strictly using controller-owned reference oracles."""
    if task == "D01":
        events = [tuple(pair) for pair in inputs_dict["events"]]
        return d01.reference(events, inputs_dict["window"])
    if task == "D02":
        case = tasks.OrderCase(
            id="witness",
            orders=[tuple(pair) for pair in inputs_dict["orders"]],
            customers=inputs_dict["customers"],
            expected=[0] * len(inputs_dict["customers"]),
        )
        return list(tasks.reference(case))
    if task == "D03":
        case = tasks.TextCase(
            id="witness",
            documents=inputs_dict["documents"],
            terms=inputs_dict["terms"],
            expected=[0] * len(inputs_dict["terms"]),
        )
        return list(tasks.reference(case))
    raise ValueError(f"unsupported task: {task!r}")


def load_buggy_set() -> dict:
    """Return the frozen EV-11 catalog with controller-verified witness answers and stable digest."""
    entries = []
    for raw in _RAW_ENTRIES:
        witness = None
        if raw["is_buggy"]:
            exp = oracle_answer(raw["task"], raw["witness_inputs"])
            witness = {
                "inputs": raw["witness_inputs"],
                "expected": exp,
                "buggy_expected_behavior": raw["buggy_expected_behavior"],
            }
        entries.append({
            "id": raw["id"],
            "task": raw["task"],
            "is_buggy": raw["is_buggy"],
            "mechanism": raw["mechanism"],
            "affected_behavior": raw["affected_behavior"],
            "reference_source": tasks.TASKS[raw["task"]].baseline,
            "candidate_source": raw["source"],
            "candidate_sha256": Candidate(id=raw["id"], source=raw["source"]).sha256,
            "basic_tests_covered": raw["basic_tests_covered"],
            "expected_first_failure_stage": raw["expected_first_failure_stage"],
            "witness": witness,
        })
    body = {
        "schema": SCHEMA_VERSION,
        "version": CATALOG_VERSION,
        "tasks": ["D01", "D02", "D03"],
        "counts": {
            "total": len(entries),
            "buggy": sum(1 for e in entries if e["is_buggy"]),
            "correct_controls": sum(1 for e in entries if not e["is_buggy"]),
            "basic_covered": sum(1 for e in entries if e["is_buggy"] and e["basic_tests_covered"]),
            "basic_uncovered": sum(1 for e in entries if e["is_buggy"] and not e["basic_tests_covered"]),
        },
        "candidates": entries,
    }
    return {**body, "catalog_sha256": digest(body)}


def catalog_sha256() -> str:
    return load_buggy_set()["catalog_sha256"]

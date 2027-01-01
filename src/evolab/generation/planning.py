"""Interpret proposals as data. Only the controller can construct executable contracts."""
import re

from evolab.contracts import digest
from evolab.generation.acceptance import make_plan
from evolab.generation.proposals import CAPABILITIES, ProposalError, planning_request, validate_reply
from evolab.generation.report import REASONS, public_tests
from evolab.generation.spec import (
    DIGITS, MAX_K, MAX_TEXT, QUESTIONS, TOKENS, CollapseSpec, RankingSpec, parse_requirement,
)

ASK = {
    **QUESTIONS,
    "adjacent_only": "是否仅合并相邻重复的编号，保留非相邻的重复编号？",
    "retain_non_adjacent": "隔开后再次出现的编号是否保留？",
    "preserve_order": "是否保留输入顺序？",
}
UNSUPPORTED = "目前仅支持整数编号相邻去重和客户消费排行。请单独描述一项受支持的纯函数。"
ASSUMPTIONS = {
    "collapse_runs": ["按原顺序，每段连续相同的整数保留一个。非相邻重复仍保留。",
                      "空列表返回空列表，允许负数，不修改输入。"],
    "rank_customers": ["每笔订单为客户编号、带符号的金额（分）和状态。退款为负数，取消单不计。",
                       "只对去重后的查询客户排序，缺失金额按零。同额按编号升序，不修改输入。"],
}
# Also check explicit constraints when the original closed grammar cannot parse a paraphrase.
EXTRA = re.compile(r"数据库|文件|[Ee]xcel|PDF|CSV|导出|写入|保存到|发给|发送|邮件|上传到|联网|分组|按地区|"
                   r"出现次数|统计次数|全局去重|全局只保留|(?:再|并|然后)排序|倒序输出|逆序|翻译|求和", re.I)
TOP = re.compile(r"(?:前|最高的?|最大的?|只取|取)\s*([+-]?\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+)\s*(?:名|位)")
NUMERALS = dict(zip("零一二三四五六七八九", range(10))) | {"两": 2}


def _quantity(value):
    if value.isdecimal():
        return int(value)
    if value in NUMERALS:
        return NUMERALS[value]
    if value in ("一百", "百"):
        return 100
    if value.count("十") == 1:
        left, right = value.split("十")
        if (not left or left in NUMERALS) and (not right or right in NUMERALS):
            return 10 * NUMERALS.get(left, 1) + NUMERALS.get(right, 0)
    return 0


def _decision(status, *, unresolved=(), questions=None):
    return dict(status=status, spec=None, fields={}, task=None, evidence={}, examples=[], assumptions=[],
                unresolved=list(unresolved), questions=list(questions or [ASK[k] for k in unresolved]))


def _ready(spec, evidence):
    task = spec.entry
    fields = ({k: getattr(spec, k) for k in CAPABILITIES[task]} if isinstance(spec, RankingSpec)
              else dict(CAPABILITIES[task]))
    assumptions = list(ASSUMPTIONS[task])
    if isinstance(spec, RankingSpec):
        metric = "净额（扣除退款）" if spec.metric == "net" else "实付总额（只计 paid）"
        assumptions.append(f"按{metric}从高到低取前 {spec.k} 名。")
    return dict(status="awaiting_confirmation", spec=spec.model_dump(mode="json"), task=task,
                fields=fields, evidence=evidence, assumptions=assumptions,
                examples=public_tests(make_plan(spec)), unresolved=[], questions=[])


def _clarified(text, answers):
    """Replace a conflicting rule only with a direct, unambiguous answer to that question."""
    choices = {"metric": {"paid", "net"}, "k": {"top"}, "tie_break": {"tie_asc", "tie_desc"},
               "exclude_cancelled": {"include", "exclude"}, "order": {"asc", "desc"}}
    for answer in answers:
        decision = parse_requirement(text)
        if decision.conflict:
            token = TOKENS.fullmatch("".join(answer.translate(DIGITS).split()).strip("。，"))
            for key in decision.conflict:
                if token and token.lastgroup in choices[key]:
                    compact = "".join(text.translate(DIGITS).split())
                    text = TOKENS.sub(lambda m: "" if m.lastgroup in choices[key] else m.group(), compact)
                    break
        text += "，" + answer
    return text


def _rules(text):
    decision = parse_requirement(text)
    if decision.status == "ready":
        return _ready(decision.spec, {})
    keys = decision.missing + decision.conflict + decision.invalid
    if decision.status == "needs_clarification" and not keys:
        keys = ("adjacent_only",)
    return _decision(decision.status, unresolved=keys, questions=decision.questions)


def _constraints(text, task, fields, quotes, missing):
    if task == "collapse_runs":
        if (re.search("按金额|客户排行|排序|统计|总额", text)
                or not re.search("相邻|连续|紧挨|挨着|连在一起|连报|隔开|每段|邻接|紧邻", text)):
            return _decision("unsupported", questions=[UNSUPPORTED])
        return None
    if not re.search("消费|净额|支付|实付|金额|退款|顾客|客户", text):
        return _decision("unsupported", questions=[UNSUPPORTED])
    if not re.search("同额|同分|并列|金额相同|金额相等|金额一致|一样|相同时|同金额|相等时", text):
        missing.add("tie_break")
    if not re.search("取消|撤销", text):
        missing.add("exclude_cancelled")
    counts = {_quantity(n) for n in TOP.findall(text.translate(DIGITS))}
    quoted = quotes.get("k", "").translate(DIGITS)
    numbers = {_quantity(n) for n in re.findall(r"[+-]?\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+", quoted)}
    if fields.get("k") not in numbers:
        missing.add("k")
    if any(not 1 <= n <= MAX_K for n in counts):
        return _decision("invalid_spec", unresolved=["k"])
    if len(counts) > 1:
        missing.add("k")
    elif counts and "k" in fields and fields["k"] not in counts:
        raise ValueError("count differs from request")
    if re.search(r"(?:保留|不排除|包含|计入)(?:已)?取消|同额.{0,10}降序|金额(?:从低到高|升序)", text):
        return _decision("needs_clarification", questions=["请核对是否排除取消单、金额降序和同额编号升序。"],
                         unresolved=["exclude_cancelled", "order", "tie_break"])
    paid = re.search(r"实付|不扣(?:除)?退款|退款.{0,5}(?:别|不).{0,6}减|忽略退款|已支付总额", text)
    net = re.search(r"净(?:消费|支付)?额|(?<!不)扣(?:除|掉)?退款|退款要扣", text)
    if bool(paid) == bool(net):
        missing.add("metric")
    elif "metric" in fields and ((paid and fields["metric"] != "paid") or (net and fields["metric"] != "net")):
        raise ValueError("metric differs from request")
    return None


def interpret(text, answers, reply):
    """Rebuild the same decision both when drafting and when confirming."""
    parts = [text, *answers]
    if any(not isinstance(s, str) or not s.strip() or len(s) > MAX_TEXT for s in parts):
        return _decision("invalid_spec", unresolved=["text"], questions=["每次请提供 1 至 256 个字符。"])
    combined = _clarified(text, answers)
    rules = _rules(combined)
    if reply is None:
        return rules
    data = validate_reply(reply)
    task, fields, quotes = data["task"], data["fields"], data["evidence"]
    if task == "unknown" or EXTRA.search(combined):
        return _decision("unsupported", questions=[UNSUPPORTED])
    allowed = CAPABILITIES[task]
    for key, value in fields.items():
        quote = quotes[key]
        if not quote.strip() or not any(quote in part for part in parts):
            raise ValueError("unbound evidence")
        if key == "k":
            if type(value) is not int or not 1 <= value <= MAX_K:
                raise ValueError("invalid count")
        elif key == "metric":
            if value not in allowed[key]:
                raise ValueError("invalid metric")
        elif type(value) is not type(allowed[key]) or value != allowed[key]:
            raise ValueError("unsupported constraint")
    if rules["status"] in {"invalid_spec", "needs_clarification"}:
        return rules
    if rules["spec"] and (task != rules["task"] or any(v != rules["fields"][k] for k,v in fields.items())):
        raise ValueError("conflict with explicit requirement")
    missing = set(allowed) - fields.keys()
    blocked = _constraints(combined, task, fields, quotes, missing)
    if blocked:
        return blocked
    if missing:
        value = _decision("needs_clarification", unresolved=sorted(missing))
        value.update(task=task, fields={k: v for k, v in fields.items() if k not in missing},
                     evidence={k: v for k, v in quotes.items() if k not in missing})
        return value
    spec = CollapseSpec() if task == "collapse_runs" else RankingSpec(metric=fields["metric"], k=fields["k"])
    return _ready(spec, quotes)


def materialize(text, answers, previous, stats, reply, decision):
    request = planning_request(text, answers, previous)
    data = dict(schema_version=1, requirement=text, requirement_sha256=digest(text),
                answers=answers, revision=1+len(answers), previous_sha256=previous,
                request_sha256=digest(request), planning=stats, proposal=reply, **decision)
    data["plan_sha256"] = digest(data)
    return data


def create(text, *, answers=None, previous=None, planner=None):
    answers = list(answers or [])
    stats = dict(origin="rules", requests=0, replays=0, calls=[], model_version=None)
    reply = None
    try:
        if planner is not None and all(s.strip() and len(s) <= MAX_TEXT for s in [text, *answers]):
            stats = planner.stats
            reply = planner.plan(text, answers, previous)
        decision = interpret(text, answers, reply)
    except (ProposalError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ProposalError) else "invalid_response"
        if reason == "invalid_response":
            message = "规划回复格式、字段或原文依据不符合要求。"
        elif reason == "timeout":
            message = "规划调用超时，未重试。"
        else:
            message = REASONS[reason]
        decision = _decision(reason, questions=[message])
        reply = None
    return materialize(text, answers, previous, stats, reply, decision)

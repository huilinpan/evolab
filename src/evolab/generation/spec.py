"""Closed vocabularies for ranking and event runs. Consume the whole requirement."""
import re
from typing import Literal

from pydantic import Field, StrictInt

from evolab.contracts import Contract

MAX_TEXT = 256
MAX_K = 100
ORDERS_TYPE = "list[tuple[int, int, Literal['paid', 'refund', 'cancelled']]]"
CUSTOMERS_TYPE = "list[int]"


class RankingSpec(Contract):
    version: Literal["rank-customers-v1"] = "rank-customers-v1"
    entry: Literal["rank_customers"] = "rank_customers"
    args: tuple[Literal["orders"], Literal["customers"]] = ("orders", "customers")
    orders_type: Literal[ORDERS_TYPE] = ORDERS_TYPE
    customers_type: Literal[CUSTOMERS_TYPE] = CUSTOMERS_TYPE
    units: Literal["signed_cents"] = "signed_cents"
    result: Literal["list[int]"] = "list[int]"
    metric: Literal["net", "paid"]
    k: StrictInt = Field(ge=1, le=MAX_K)
    exclude_cancelled: Literal[True] = True
    order: Literal["amount_desc"] = "amount_desc"
    tie_break: Literal["customer_id_asc"] = "customer_id_asc"
    unique_queries: Literal[True] = True
    missing_amount: Literal[0] = 0
    mutate_inputs: Literal[False] = False


class CollapseSpec(Contract):
    version: Literal["collapse-runs-v1"] = "collapse-runs-v1"
    entry: Literal["collapse_runs"] = "collapse_runs"
    args: tuple[Literal["events"]] = ("events",)
    events_type: Literal["list[int]"] = "list[int]"
    result: Literal["list[int]"] = "list[int]"
    rule: Literal["first_of_each_consecutive_run"] = "first_of_each_consecutive_run"
    preserve_order: Literal[True] = True
    retain_non_adjacent: Literal[True] = True
    mutate_inputs: Literal[False] = False


Spec = RankingSpec | CollapseSpec


class Decision(Contract):
    status: Literal["ready", "needs_clarification", "invalid_spec", "unsupported", "draft"]
    spec: Spec | None = None
    missing: tuple[str, ...] = ()
    conflict: tuple[str, ...] = ()
    invalid: tuple[str, ...] = ()
    questions: tuple[str, ...] = ()


QUESTIONS = {
    "metric": "按扣除退款后的净额，还是不扣退款的实付总额排名？",
    "k": f"取前几名？请指定 1 至 {MAX_K} 的一个整数。",
    "exclude_cancelled": "是否排除已取消的订单？目前仅支持排除。",
    "order": "是否按金额从高到低排名？目前仅支持降序。",
    "tie_break": "金额相同时，是否按客户编号升序？",
}
DESC = r"降序|从高到低|从大到小|由高到低|由大到小"
ASC = r"升序|从低到高|从小到大|由低到高|由小到大"
TIE = r"(?:同额|同分|金额相同|金额相等|金额一致|并列)(?:时|的)?(?:则|再)?按(?:照)?客户(?:编号|id)"
CANCEL = r"(?:已)?取消(?:的)?(?:订单|单)"
TOKENS = re.compile("|".join(f"(?P<{name}>{pattern})" for name, pattern in [
    ("separator", r"[,，。；;、！!：:？?]+|请(?:帮我)?|帮我|同时|然后|并且"),
    ("exclude", rf"(?:排除|剔除|忽略|去掉|过滤掉?|不计入?|不包含?){CANCEL}"),
    ("include", rf"(?:不排除|保留|包含?|计入){CANCEL}"),
    ("tie_asc", rf"{TIE}(?:{ASC})"),
    ("tie_desc", rf"{TIE}(?:{DESC})"),
    ("tie_unspecified", TIE),
    ("net", r"(?:按(?:照)?)?(?:净消费(?:总)?额|净支付额|净额|扣(?:除|减)?退款(?:后)?)"),
    ("paid", r"(?:按(?:照)?)?(?:实付总?额|支付总额|不(?:扣除?|计入?|减去?)退款|忽略退款)"),
    ("ranking", r"(?:按(?:照)?)?(?:客户)?(?:消费榜|消费总?额|金额)|排一下|排行榜|排名|排序|排列"),
    ("desc", DESC),
    ("asc", ASC),
    ("k_unspecified", r"(?:选取|取|返回|列出|只取)?前(?:几|多少|k)名"),
    ("top", r"(?:选取|取|返回|列出|只取)?前[+-]?[0-9]+(?:\.[0-9]+)?名"),
]), re.IGNORECASE)
DIGITS = str.maketrans("０１２３４５６７８９－＋", "0123456789-+")


EVENT_TOKENS = re.compile(
    r"(?P<adjacent>相邻去重|(?:连续|相邻)(?:重复|相同)(?:的)?(?:事件编号|事件|数字)?"
    r"(?:只|仅)?(?:保留|留)(?:第一(?:个|次)|一个|一次))"
    r"|(?P<retain>(?:其他位置再次出现的|非(?:相邻|连续)重复(?:的)?)(?:仍然|仍|要)?保留)"
    r"|(?P<global_rule>全局去重|全部去重|全局只保留一个)"
    r"|(?P<plain>去重)|(?P<other>我有一串|请|帮我|将|把|事件编号|事件|同时|[,，。；;、！!：:？?]+)"
)


def _events(compact):
    seen = set()
    pos = 0
    while pos < len(compact):
        token = EVENT_TOKENS.match(compact, pos)
        if token is None:
            return Decision(status="unsupported", questions=("仅支持按原顺序压缩相邻重复的事件编号。",))
        seen.add(token.lastgroup)
        pos = token.end()
    if "global_rule" in seen and not seen.intersection({"adjacent", "retain"}):
        return Decision(status="unsupported", questions=("目前不支持全局去重。",))
    if "global_rule" in seen or "adjacent" not in seen:
        return Decision(status="needs_clarification",
                        questions=("是否仅去除连续重复的编号，保留非相邻的重复编号？",))
    return Decision(status="ready", spec=CollapseSpec())


def parse_requirement(text: str) -> Decision:
    if not isinstance(text, str) or not 0 < len(text) <= MAX_TEXT or not text.strip():
        return Decision(status="invalid_spec", invalid=("text",),
                        questions=(f"请提供 1 至 {MAX_TEXT} 字符的非空订单排行需求。",))
    compact = "".join(text.translate(DIGITS).split())
    if any(term in compact for term in ("去重", "事件", "连续", "相邻")):
        return _events(compact)
    seen, counts = set(), set()
    pos = 0
    while pos < len(compact):
        token = TOKENS.match(compact, pos)
        if token is None:
            return Decision(status="unsupported", questions=(
                "仅支持按消费额取前 K 名的客户排行。请移除其他要求，使用支持的词句。",))
        pos = token.end()
        kind = token.lastgroup
        seen.add(kind)
        if kind == "top":
            number = token.group().split("前")[1][:-1]
            if not number.isdecimal() or not 1 <= int(number) <= MAX_K:
                return Decision(status="invalid_spec", invalid=("k",), questions=(QUESTIONS["k"],))
            counts.add(int(number))

    # “前 K 名” already specifies high-to-low. Never override an explicit contrary order.
    metrics = seen & {"net", "paid"}
    missing, conflict = [], []
    for field, present, contrary in (
        ("metric", metrics, len(metrics) > 1),
        ("k", counts, len(counts) > 1),
        ("exclude_cancelled", "exclude" in seen, "include" in seen),
        ("order", True, "asc" in seen),
        ("tie_break", "tie_asc" in seen, "tie_desc" in seen),
    ):
        if contrary:
            conflict.append(field)
        elif not present:
            missing.append(field)
    if missing or conflict:
        return Decision(status="needs_clarification", missing=tuple(missing), conflict=tuple(conflict),
                        questions=tuple(QUESTIONS[field] for field in missing + conflict))
    return Decision(status="ready", spec=RankingSpec(metric=metrics.pop(), k=counts.pop()))

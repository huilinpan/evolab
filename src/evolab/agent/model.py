"""Small, provider-independent planning contract. No SDK, network or credential lookup."""
import ast
import json
from typing import Annotated, Callable, Literal, Protocol

from pydantic import Field, TypeAdapter

from evolab.benchmarks.tasks import signature
from evolab.contracts import Contract, Natural, digest

Text = Annotated[str, Field(min_length=1, max_length=400)]
Node = Annotated[str, Field(pattern=r"^n[0-6]$")]
OUTPUT_LIMIT = 2048


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Propose(Contract):
    action: Literal["propose"]
    parent_id: Node
    hypothesis: Text
    expected_effect: Text
    risk: Text
    source: Annotated[str, Field(min_length=1, max_length=12_000)]


class BranchProposal(Propose):
    parent_reason: Text


class Finish(Contract):
    action: Literal["finish"]
    node_id: Node
    reason: Text
    risk: Text


ACTION = TypeAdapter(Annotated[Propose | Finish, Field(discriminator="action")])
BRANCH_ACTION = TypeAdapter(Annotated[BranchProposal | Finish, Field(discriminator="action")])


def source_ast(source, task="D01"):
    """Static scope/contract checks, never load a candidate on the host."""
    spec = signature(task)
    tree = checked_function(source, spec.entry, spec.args)
    return digest(ast.dump(tree, include_attributes=False))


def checked_function(source, entry, parameters):
    """Check one function against a controller-supplied signature."""
    if not 0 < len(source.encode()) <= 12_000:
        raise ValueError("invalid source length")
    tree = ast.parse(source, mode="exec")
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise ValueError("expected one function")
    fn = tree.body[0]
    args = fn.args
    if (fn.name != entry or fn.decorator_list or fn.type_params or args.posonlyargs
            or tuple(a.arg for a in args.args) != parameters or args.defaults
            or args.kwonlyargs or args.vararg or args.kwarg):
        raise ValueError("invalid signature")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.ClassDef,
                             ast.AsyncFunctionDef, ast.Yield, ast.YieldFrom, ast.Await)):
            raise ValueError("unsupported dependency or syntax")
        if isinstance(node, ast.Name) and node.id in {
            "__import__", "exec", "eval", "open", "compile", "globals", "locals", "input", "breakpoint",
        }:
            raise ValueError("unsupported builtin")
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise ValueError("unsupported attribute")
    return tree


class Request(Contract):
    model: str
    strategy: Literal["A", "B", "C"]
    turn: Natural
    context: dict
    max_output_tokens: Natural = OUTPUT_LIMIT

    @property
    def key(self):
        return digest(self.model_dump())

    @property
    def input_bound(self):
        # The live request includes the system message. Allow extra framing
        # for the two chat roles. Financial holds are independent of this estimate.
        framing = 256 if "provider_v1" in self.context else 0
        return len(encode(self.model_dump()).encode()) + framing


class Usage(Contract):
    input_tokens: Natural
    output_tokens: Natural


class Response(Contract):
    text: Annotated[str, Field(max_length=16_384)]
    usage: Usage | None
    finish_reason: Literal["stop", "length", "error"]
    error: Literal["unavailable", "recording_miss", "provider_error", "invalid_response"] | None


class Adapter(Protocol):
    name: str
    origin: str

    def complete(self, request: Request) -> Response: ...


class ProviderAdapter:
    """Injection point only. The offline command never constructs this adapter."""
    origin = "provider"

    def __init__(self, name: str, send: Callable[[Request], Response]):
        self.name = name
        self._send = send

    def complete(self, request):
        try:
            return Response.model_validate(self._send(request), strict=True)
        except Exception:
            # Provider exception text can contain credentials or raw HTTP headers.
            return Response(text="", usage=None, finish_reason="error", error="provider_error")


class RecordedAdapter:
    """Exact request matching. A miss never delegates to a live model."""
    origin = "recorded"

    def __init__(self, name, responses):
        self.name = name
        self.responses = responses

    def complete(self, request):
        if request.key not in self.responses:
            return Response(text="", usage=Usage(input_tokens=0, output_tokens=0),
                            finish_reason="error", error="recording_miss")
        return Response.model_validate(self.responses[request.key], strict=True)


def simulated(request, action):
    text = encode(action) if isinstance(action, dict) else action
    return Response(text=text, usage=Usage(input_tokens=request.input_bound,
                                           output_tokens=len(text.encode())),
                    finish_reason="stop", error=None)


# Handwritten proposals, distinct from the fixed benchmark fixture registry.
FIRST = """def rolling_unique(events, window):
    active = set()
    start = 0
    sizes = []
    for timestamp, uid in events:
        while start < len(events) and events[start][0] <= timestamp - window:
            active.discard(events[start][1])
            start += 1
        active.add(uid)
        sizes.append(len(active))
    return sizes
"""

REVISION = """def rolling_unique(events, window):
    latest = {}
    start = 0
    sizes = []
    for index, (timestamp, uid) in enumerate(events):
        latest[uid] = index
        cutoff = timestamp - window
        while events[start][0] <= cutoff:
            old_user = events[start][1]
            if latest[old_user] == start:
                del latest[old_user]
            start += 1
        sizes.append(len(latest))
    return sizes
"""


REPAIR = """def rolling_unique(events, window):
    active = {}
    start = 0
    sizes = []
    for timestamp, uid in events:
        while events[start][0] <= timestamp - window:
            expired = events[start][1]
            left = active[expired] - 1
            if left:
                active[expired] = left
            else:
                del active[expired]
            start += 1
        active[uid] = active.get(uid, 0) + 1
        sizes.append(len(active))
    return sizes
"""


def _branch_demo(request):
    ctx = request.context
    choices = {p["id"]: p for p in ctx["parents"]}
    if ctx["previous"] is None:
        return simulated(request, dict(action="propose", parent_id="n0", source=FIRST,
            parent_reason="从基线的重复回扫入手。", hypothesis="用集合和前移的左边界代替反复回扫。",
            expected_effect="减少长窗口的重复遍历。", risk="同一用户重复出现时，过期删除可能误删。"))
    if (ctx["previous"]["id"] == "n1" and ctx["feedback"].get("status") == "wrong_answer"
            and ctx["feedback"].get("example", {}).get("id") == "repeated_user"):
        return simulated(request, dict(action="propose", parent_id="n0", source=REVISION,
            parent_reason="n1 在 repeated_user 误删仍有效的用户，回到 n0 改用最近索引。",
            hypothesis="只在过期索引等于该用户最新索引时删除。",
            expected_effect="单遍处理长窗口。", risk="核查同秒事件和窗口左端点。"))
    # With memory enabled the script follows the suggested legal repair point.
    repair_id = ctx["memory"]["suggestion"]["parent"] if "memory" in ctx else "n1"
    failed = choices.get(repair_id)
    if (failed and failed["source"] == FIRST
            and failed["feedback"].get("example", {}).get("id") == "repeated_user"
            and "G" in ctx["feedback"]):
        return simulated(request, dict(action="propose", parent_id=repair_id, source=REPAIR,
            parent_reason="n2 已完成计时。回到 n1，用反例验证能否修好原来的删除逻辑。",
            hypothesis="统计窗口中每人出现次数，过期时只减去一次。",
            expected_effect="重复用户只保留一个计数。", risk="核查计数归零后再次进入窗口。"))
    return simulated(request, dict(action="finish", node_id=ctx["best_id"],
        reason="按已完成的开发集结果结束分支演示。", risk="未做独立留出验证。"))


class DemoAdapter:
    name = "d01-script-v1"
    origin = "handwritten_simulation"

    def complete(self, request):
        if request.strategy == "C":
            return _branch_demo(request)
        ctx = request.context
        parent = ctx["parent"]["id"]
        feedback = ctx["feedback"]
        if parent == "n0":
            return simulated(request, dict(action="propose", parent_id=parent, source=FIRST,
                hypothesis="用集合和前移的左边界代替反复回扫。",
                expected_effect="减少长窗口的重复遍历。", risk="同一用户重复出现时，过期删除可能误删。"))
        if (parent == "n1" and ctx["parent"]["source"] == FIRST
                and feedback.get("status") == "wrong_answer"
                and feedback.get("example", {}).get("id") == "repeated_user"):
            return simulated(request, dict(action="propose", parent_id=parent, source=REVISION,
                hypothesis="反例中用户 1 在第 3 秒仍有效。只在过期索引等于该用户最新索引时删除。",
                expected_effect="保留单遍扫描并修复重复用户计数。", risk="核查同秒事件和左端点。"))
        return simulated(request, dict(action="finish", node_id=ctx["best_id"],
            reason="依据已返回的开发集结果结束本次演示。", risk="未做独立留出验证。"))

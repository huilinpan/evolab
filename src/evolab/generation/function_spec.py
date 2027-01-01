"""Bounded, declarative Python function contracts. Type names are data, never evaluated."""
import builtins
import json
import keyword
import re
from typing import Literal

from pydantic import Field

from evolab.contracts import Contract, digest
from evolab.evidence import decode_json
from evolab.generation import general_profiles
from evolab.generation.imports import read_file

VERSION = "python-function-v1"
MAX_EXAMPLES = 16
MAX_DEPTH = 3
MAX_SPEC_BYTES = 262144
_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,63}")
_IO = re.compile(r"文件|磁盘|联网|邮件|数据库|访问网址|网络请求|命令行|系统命令|子进程|"
                 r"\b(?:https?|ftp|import|eval|exec|assert|subprocess|socket|filesystem|open)\b", re.I)


class Limits(Contract):
    max_items: int = Field(default=256, ge=1, le=256)
    max_string_bytes: int = Field(default=1024, ge=1, le=1024)
    max_bytes: int = Field(default=16384, ge=64, le=16384)


class Parameter(Contract):
    name: str
    type: str = Field(max_length=64)


class Example(Contract):
    inputs: dict[str, object]
    expected: object


class FunctionSpec(Contract):
    version: Literal["python-function-v1"]
    entry: str
    parameters: list[Parameter] = Field(min_length=1, max_length=8)
    result: str = Field(max_length=64)
    requirement: str = Field(max_length=1024)
    assumptions: list[str] = Field(max_length=32)
    unresolved: list[str] = Field(default_factory=list, max_length=8)
    mutate_inputs: bool
    limits: Limits = Field(default_factory=Limits)
    reference: str | None = Field(default=None, min_length=1, max_length=64)
    example_origin: Literal["user", "model"] = "user"
    examples: list[Example] = Field(default_factory=list, max_length=MAX_EXAMPLES)

    @property
    def args(self):
        return tuple(p.name for p in self.parameters)

    @property
    def signature(self):
        params = ", ".join(f"{p.name}: {p.type}" for p in self.parameters)
        return f"{self.entry}({params}) -> {self.result}"


# Registered references certify only their exact semantics. Renaming entry/arguments is fine.
PROFILES = {
    "runs-v1": ("list[int]", "list[list[int]]", "按原顺序统计每段连续相同的整数，返回编号与次数。",
                ["空列表返回空列表。", "允许负数，非相邻的相同编号分开计数。"]),
    "unique-strings-v1": ("list[str]", "list[str]", "按首次出现顺序对字符串去重。",
                          ["区分大小写，不做 Unicode 归一化。", "保留空字符串和首尾空格。"]),
    "closed-intervals-v1": ("list[list[int]]", "list[list[int]]", "合并闭区间，按左端点升序返回。",
                            ["每项恰有两个整数，反向端点先交换。", "共享端点合并，相隔一个单位不合并。",
                             "输入可乱序，空列表返回空列表。"]),
}


# Rule-based defaults are data only. The same behavior may use other valid function/argument names.
_DEFAULTS = {
    "runs-v1": ("count_runs", "events", [([7,7,2,7], [[7,2],[2,1],[7,1]]), ([], [])]),
    "unique-strings-v1": ("unique_strings", "words",
                          [(["Hi","hi","Hi","","hi "], ["Hi","hi","","hi "]), (["中","中","国"], ["中","国"])]),
    "closed-intervals-v1": ("merge_intervals", "intervals",
                            [([[5,2],[1,2],[7,8],[8,9]], [[1,5],[7,9]]), ([[0,0],[1,1]], [[0,0],[1,1]])]),
}


def registered(text):
    """Match a complete published requirement. Never drop trailing clauses."""
    for name, (arg_type, result, requirement, assumptions) in PROFILES.items():
        if text == requirement:
            entry, arg, rows = _DEFAULTS[name]
            return parse(dict(version=VERSION, entry=entry, parameters=[dict(name=arg, type=arg_type)],
                              result=result, requirement=requirement, assumptions=assumptions,
                              reference=name, mutate_inputs=False,
                              examples=[dict(inputs={arg: x}, expected=y) for x, y in rows]))
    return None


def _kind(annotation, depth=0):
    if annotation in ("int", "bool", "str"):
        return annotation
    if depth < MAX_DEPTH and annotation.endswith("]"):
        for prefix, name in (("list[", "list"), ("dict[str,", "dict")):
            if annotation.startswith(prefix):
                return name, _kind(annotation[len(prefix):-1], depth + 1)
    raise ValueError("unsupported type")


def _check(kind, value, limits):
    if isinstance(kind, str):
        if type(value) is not {"int": int, "bool": bool, "str": str}[kind]:
            raise ValueError("wrong scalar type")
        if kind == "int" and not -(2**63) <= value < 2**63:
            raise ValueError("integer out of range")
        if kind == "str" and len(value.encode()) > limits.max_string_bytes:
            raise ValueError("string out of bounds")
        return
    name, child = kind
    if type(value) is not (list if name == "list" else dict) or len(value) > limits.max_items:
        raise ValueError("invalid collection")
    if name == "dict":
        for k, item in value.items():
            _check("str", k, limits)
            _check(child, item, limits)
    else:
        for item in value:
            _check(child, item, limits)


def _bounded(value, limits):
    if len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()) > limits.max_bytes:
        raise ValueError("value too large")


def check_value(annotation, value, limits):
    _check(_kind(annotation), value, limits)
    _bounded(value, limits)


def check_inputs(spec, inputs):
    if type(inputs) is not dict or set(inputs) != set(spec.args):
        raise ValueError("input names do not match signature")
    for param in spec.parameters:
        check_value(param.type, inputs[param.name], spec.limits)
    _bounded(inputs, spec.limits)
    if spec.reference == "closed-intervals-v1" and any(len(pair) != 2 for pair in inputs[spec.args[0]]):
        raise ValueError("each interval needs two endpoints")
    if spec.reference in general_profiles.TASKS and not general_profiles.valid(spec.reference, inputs[spec.args[0]]):
        raise ValueError("outside evaluation domain")


def _text(text, maximum=512):
    if not text.strip() or len(text) > maximum or _IO.search(text) or not text.isprintable():
        raise ValueError("invalid pure function description")
    text.encode()


def parse(data):
    spec = FunctionSpec.model_validate(data, strict=True)
    names = (spec.entry, *spec.args)
    if (len(set(names)) != len(names) or spec.mutate_inputs
            or any(not _NAME.fullmatch(n) or keyword.iskeyword(n) or n in vars(builtins) for n in names)):
        raise ValueError("invalid pure function signature")
    for annotation in [spec.result, *(p.type for p in spec.parameters)]:
        _kind(annotation)
    _text(spec.requirement, 1024)
    for text in spec.assumptions + spec.unresolved:
        _text(text)
    if spec.reference:
        if spec.reference in PROFILES:
            arg, result, requirement, assumptions = PROFILES[spec.reference]
        elif spec.reference in general_profiles.TASKS:
            arg, result, requirement, assumptions = general_profiles.profile(spec.reference)
        else:
            raise ValueError("unregistered reference")
        if ([p.type for p in spec.parameters] != [arg] or spec.result != result
                or spec.requirement != requirement or spec.assumptions != assumptions
                or spec.unresolved or spec.limits != Limits()):
            raise ValueError("reference does not match declared behavior")
    seen = set()
    for row in spec.examples:
        check_inputs(spec, row.inputs)
        check_value(spec.result, row.expected, spec.limits)
        key = digest(row.inputs)
        if key in seen:
            raise ValueError("duplicate example")
        seen.add(key)
    if len(spec.model_dump_json().encode()) + 1 > MAX_SPEC_BYTES:
        raise ValueError("spec too large")
    return spec


def load_spec(path):
    try:
        return parse(decode_json(read_file(path, MAX_SPEC_BYTES).encode()))
    except (OSError, ValueError, RecursionError, OverflowError) as exc:
        raise ValueError("invalid_spec · 请核对签名、类型、纯函数约束、样例与规模。") from exc


def draft(original, answers=(), previous=None, *, origin="user_spec"):
    if origin not in {"user_spec", "rules"} or (origin == "rules" and registered(original.requirement) != original):
        raise ValueError("unknown contract origin")
    if type(answers) not in (list, tuple) or len(answers) > len(original.unresolved):
        raise ValueError("unexpected answer")
    assumptions = list(original.assumptions)
    for question, answer in zip(original.unresolved, answers):
        _text(answer, 256)
        assumptions.append(f"{question} {answer}")
    spec = parse(original.model_dump() | dict(assumptions=assumptions, unresolved=original.unresolved[len(answers):]))
    from evolab.generation.function_oracles import cases
    public, _ = cases(spec)
    questions = list(spec.unresolved)
    status = "needs_clarification" if questions else "awaiting_confirmation"
    if not questions and (spec.example_origin == "model" or (not spec.reference and not spec.examples)):
        status = "draft"
        questions = ["缺少独立依据。请提供人工核对的输入与期望，或使用匹配的受信判据。"]
    result = dict(schema_version=VERSION, task=spec.entry, signature=spec.signature, status=status,
                  original=original.model_dump(), spec=spec.model_dump(), requirement=spec.requirement,
                  revision=1+len(answers), previous_sha256=previous, answers=list(answers),
                  assumptions=assumptions, questions=questions, examples=[row.model_dump() for row in public],
                  requirement_sha256=digest(spec.requirement), request_sha256=digest(original.model_dump()),
                  planning=dict(origin=origin, requests=0, replays=0, calls=[], model_version=None))
    result["plan_sha256"] = digest(result)
    return result

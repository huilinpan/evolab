"""Two pinned project contracts. Host code inspects bytes and constructs worker inputs only."""
import ast
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory

from evolab import repo_execution, repo_isolation as iso, repo_optimization as opt
from evolab import repo_patch, repo_validation, repository
from evolab.contracts import digest

ROMAN_SHA = "3a86572e9bc9183e771769601189e5fa32f1620ffeceebb9eca836affb409986"
BRIDGE = Path(__file__).with_name("runner") / "roman_bridge.txt"
ORIGINS = ("rule", "manual", "historical_model", "synthetic")


@dataclass
class Proposal:
    origin: str
    replacement: bytes
    reason: str

    def validate(self):
        # Historical and simulated candidates are for display only. No model dispatch.
        if self.origin not in ORIGINS[:2] or not self.reason.strip() or len(self.reason) > 300:
            raise ValueError("expected a rule or a documented manual function")


@dataclass
class Project:
    metadata: dict
    projects: dict
    proposal: Proposal
    exports: dict
    timer: list
    inputs: dict
    expected: dict
    contract: dict

    def packet(self, index):
        return repo_validation.packet(self.metadata, self.projects, index)

    def check_contract(self, value, prior):
        return discrepancy(value, self.contract["outputs"], "orders")


def discrepancy(actual, expected, label):
    """Keep the location of the first mismatch, including type-only changes."""
    if type(actual) is not list or len(actual) != len(expected):
        return label + ".length"
    if digest(actual) != digest(expected):
        for i, (a, b) in enumerate(zip(actual, expected, strict=True)):
            if digest(a) != digest(b):
                return f"{label}[{i}]"
    return None


def orders(root, manual, day):
    with TemporaryDirectory() as temp:
        stage = Path(temp) / "snapshot"
        inventory = repository.stage(root, stage)["inventory"]
        if inventory["manifest_sha256"] != iso.MANIFEST_SHA256:
            raise ValueError("unsupported orders release")
        proposal = manual or Proposal("rule", opt.propose(root),
                                     "每个查询都要遍历全部订单。先构建一次频次表，再按原顺序查表。")
        meta, patch, projects = repo_patch.build(root, stage, iso.TARGET, proposal.replacement)
    cases = iso.cases()
    meta.update(version="orders-v1", source_sha256=iso.MANIFEST_SHA256,
                test_ids=repo_execution.TESTS, contract_cases=cases, profile_calls=1,
                profile_targets=meta["candidates"], rule="counting_rule_v1",
                labels=["订单计数", "完整报表", "少量查询", "重复查询"])
    return Project(meta, projects, proposal, {"patch.diff": patch.encode()}, meta["target"],
                   opt.inputs(), {k: opt._oracle(k) for k in opt.LOADS}, iso._oracle(cases))


def numeral(n):
    """Decimal place oracle independent of the upstream parser and encoder."""
    if n == 0:
        return "N"

    def place(d, one, five, ten):
        if d < 4:
            return one * d
        if d < 9:
            return one + five if d == 4 else five + one * (d - 5)
        return one + ten

    return ("M" * (n // 1000) + place(n // 100 % 10, "C", "D", "M")
            + place(n // 10 % 10, "X", "L", "C") + place(n % 10, "I", "V", "X"))


def release(path):
    data = iso._file(path)
    if sha256(data).hexdigest() != ROMAN_SHA:
        raise ValueError("expected the pinned roman 5.1 source archive")
    files = {}
    with tarfile.open(fileobj=BytesIO(data), mode="r:gz") as archive:
        for name in ("src/roman.py", "src/tests.py", "COPYRIGHT.txt", "LICENSE.txt"):
            item, = [m for m in archive if m.name == "roman-5.1/" + name]
            if not item.isfile() or item.size > 65536:
                raise ValueError("invalid release member")
            files[name] = archive.extractfile(item).read()
    return files


def roman_rule(source):
    fn = repo_patch._function(ast.parse(source), "fromRoman")
    lines = source.splitlines(True)
    start = fn.body[-4].lineno - 1
    fast = """    if type(s) is str:
        digits = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
        previous = total = 0
        for symbol in s:
            value = digits.get(symbol, 0)
            total += value
            if previous < value:
                total -= 2 * previous
            previous = value
        return total

"""
    text = "".join(lines[fn.lineno - 1:start]) + fast + "".join(lines[start:fn.end_lineno])
    return Proposal("rule", text.encode(), "保留原校验和非普通字符串分支。对已校验的字符串单次扫描，遇到减法组合时修正前一位。")


def check_parser(fn):
    # A narrow operation set, not a substitute for running in the isolated worker.
    calls = {"len", "type", "int", "str", "range", "enumerate", "InvalidRomanNumeralError"}
    names = calls | {"romanNumeralPattern", "romanNumeralMap", "s", "special_case", "bool"}
    names.update(n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
    for node in ast.walk(fn):
        if (isinstance(node, (ast.Global, ast.Nonlocal, ast.Import, ast.ImportFrom, ast.ClassDef,
                              ast.Lambda, ast.AsyncFunctionDef, ast.With, ast.AsyncWith, ast.Yield,
                              ast.YieldFrom, ast.Await, ast.Delete, ast.NamedExpr, ast.Match))
                or isinstance(node, ast.FunctionDef) and node is not fn
                or isinstance(node, ast.Name) and node.id not in names
                or isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load)
                or isinstance(node, ast.Attribute) and
                (node.attr not in {"get", "upper", "search"} or not isinstance(node.ctx, ast.Load))
                or isinstance(node, ast.Call) and not (isinstance(node.func, ast.Attribute)
                    or isinstance(node.func, ast.Name) and node.func.id in calls)):
            raise ValueError("unsupported roman parser operation")


class Roman(Project):
    def packet(self, index):
        side, action = repo_validation.PHASES[index]
        if action == "contract":
            project = dict(self.projects[side], workload=["bridge", "coverage"])
            return dict(action="workload", project=project)
        return super().packet(index)

    def check_contract(self, value, prior):
        if type(value) is not dict or set(value) != {*self.contract, "boundary"}:
            return "coverage.schema"
        for name, expected in self.contract.items():
            issue = discrepancy(value[name], expected, name)
            if issue:
                return issue
        edges = value["boundary"]
        if (type(edges) is not list or len(edges) != self.metadata["edge_count"]
                or any(type(x) is not list or len(x) != 2 or type(x[0]) is not str for x in edges)):
            return "boundary.schema"
        if prior is not None:
            return discrepancy(edges, prior["boundary"], "boundary")


def roman(path, manual, day):
    files = release(path)
    original = files["src/roman.py"]
    tests = files["src/tests.py"].decode()
    ids = sorted("tests." + node.name + "." + test.name for node in ast.parse(tests).body
                 if isinstance(node, ast.ClassDef) for test in node.body
                 if isinstance(test, ast.FunctionDef) and test.name.startswith("test_"))
    bridge = BRIDGE.read_text("utf8")
    edge, = [node.value for node in ast.walk(ast.parse(bridge)) if isinstance(node, ast.Assign)
             and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "edge"]
    if len(ids) != 8 or not isinstance(edge, ast.List) or len(edge.elts) != 26:
        raise ValueError("roman test inventory changed")
    proposal = manual or roman_rule(original.decode())
    # Keep the upstream notices alongside the diff and include the change date in the file.
    head, _, body = proposal.replacement.partition(b"\n")
    if len(proposal.replacement) > 12000:
        raise ValueError("invalid replacement size")
    notice = f"    # Modified by EvoLab on {date.fromisoformat(day).isoformat()}.\n".encode()
    updated, change, patch = repo_patch._replace(
        original, "src/roman.py", "fromRoman", head + b"\n" + notice + body, check_function=check_parser)
    change["path"] = "roman.py"  # Container and rollback copies use a flat module layout.
    projects = {k: dict(modules=dict(roman=code.decode(), tests=tests, bridge=bridge),
                        tests=["tests"], workload=["bridge", "encode_then_parse"])
                for k, code in (("baseline", original), ("trial", updated))}
    numbers = list(range(5000))
    values = dict(function=numbers, report=numbers, sparse_queries=list(range(1, 501)) * 8,
                  repeated_queries=[4, 9, 3999, 444, 1994, 0] * 700)
    inputs = {k: [list(map(numeral, v)), []] if k != "report" else None for k, v in values.items()}
    targets = [["roman", "fromRoman"], ["roman", "toRoman"]]
    meta = dict(version="roman-5.1", source_sha256=ROMAN_SHA, license="ZPL-2.1",
                files={k: sha256(v).hexdigest() for k, v in files.items()}, source_path="src/roman.py",
                test_ids=ids, target=targets[0], candidates=targets, profile_targets=targets,
                profile_calls=5000, edge_count=2 * len(edge.elts), rule="validated_scan_v1",
                change=change, labels=["批量解析", "编码再解析", "小数值", "重复数值"])
    exports = {name: files[name] for name in ("COPYRIGHT.txt", "LICENSE.txt")}
    exports["patch.diff"] = patch.encode()
    return Roman(meta, projects, proposal, exports, ["bridge", "parse_many"], inputs, values,
                 dict(uppercase=inputs["function"][0], lower=numbers, upper=numbers))


ADAPTERS = {"orders": orders, "roman-5.1": roman}

"""Generate a standalone function from validated fields only."""
import ast

from evolab.agent.model import checked_function
from evolab.contracts import digest
from evolab.generation.spec import CollapseSpec, Spec


def generate(spec: Spec) -> str:
    if isinstance(spec, CollapseSpec):
        return '''def collapse_runs(events) -> list[int]:
    result = []
    for event in events:
        if not result or result[-1] != event:
            result.append(event)
    return result
'''
    condition = {"net": 'status != "cancelled"', "paid": 'status == "paid"'}[spec.metric]
    return f'''def rank_customers(orders, customers) -> list[int]:
    totals = {{customer: 0 for customer in customers}}
    for customer, cents, status in orders:
        if customer in totals and {condition}:
            totals[customer] += cents
    ranked = sorted(totals, key=lambda customer: (-totals[customer], customer))
    return ranked[:{spec.k:d}]
'''


_BUILTINS = {"abs", "dict", "enumerate", "int", "len", "list", "max", "min",
             "range", "reversed", "set", "sorted", "sum", "tuple", "zip"}
_METHODS = {"add", "append", "copy", "extend", "fromkeys", "get", "items", "keys",
            "pop", "reverse", "setdefault", "sort", "values"}


def check_source(source: str, spec: Spec | None = None) -> str:
    if spec is None:
        tree = checked_function(source, "rank_customers", ("orders", "customers"))
    else:
        tree = checked_function(source, spec.entry, spec.args)
    fn = tree.body[0]
    for arg in fn.args.args:
        annotation = "list[tuple[int, int, str]]" if arg.arg == "orders" else "list[int]"
        if arg.annotation is not None and ast.unparse(arg.annotation) != annotation:
            raise ValueError("invalid annotation")
    if fn.returns is not None and ast.unparse(fn.returns) != "list[int]":
        raise ValueError("invalid annotation")
    return check_body(tree)


def check_body(tree, *, builtins=_BUILTINS, methods=_METHODS):
    fn = tree.body[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node is not fn:
            raise ValueError("nested function")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise ValueError("unsupported name")
        if isinstance(node, ast.Attribute) and node.attr not in methods:
            raise ValueError("unsupported method")
        if isinstance(node, ast.Call) and not (
                isinstance(node.func, ast.Attribute)
                or isinstance(node.func, ast.Name) and node.func.id in builtins):
            raise ValueError("unsupported call")
    return digest(ast.dump(tree, include_attributes=False))

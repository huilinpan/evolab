"""Build one reversible source change in memory from an already verified stage."""
import ast
from difflib import unified_diff
from hashlib import sha256
from pathlib import Path
import sys

from evolab import repository as repo
from evolab.contracts import digest


def _modules(inventory, members):
    # Contract v1 is intentionally limited to flat, UTF-8 stdlib unittest projects.
    modules = {}
    tests = []
    for row in inventory["files"]:
        data = members[row["path"]]
        if row["role"] == "lock":
            if any(s.strip() and not s.lstrip().startswith("#")
                   for s in data.decode("utf-8-sig").splitlines()):
                raise ValueError("external dependencies not supported by repository worker v1")
            continue
        key = row["path"].removesuffix(".py")
        if not key.isidentifier() or key.startswith("__") or key in sys.stdlib_module_names:
            raise ValueError("expected flat Python modules without stdlib collisions")
        if row["role"] == "test":
            tests.append(key)
        modules[key] = data.decode("utf-8-sig")
    if sum(len(text.encode()) for text in modules.values()) > 2**20:
        raise ValueError("repository worker source limit")
    for key, text in modules.items():
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.ImportFrom) and (node.level or any(a.name=="*" for a in node.names)):
                raise ValueError("unresolved repository dependency")
            imports = ([a.name for a in node.names] if isinstance(node, ast.Import) else
                       [node.module] if isinstance(node, ast.ImportFrom) else [])
            if any(m not in modules and m != "unittest" for m in imports):
                raise ValueError("unresolved repository dependency")
            if key not in tests and any(m in tests for m in imports):
                raise ValueError("source module imports tests")
    work = inventory["workload"]
    return dict(modules=modules, tests=tests, workload=[work["path"][:-3],work["function"]])


def _function(tree, name):
    matches = [fn for fn in tree.body if isinstance(fn,ast.FunctionDef) and fn.name == name]
    if len(matches)!=1 or matches[0].lineno == matches[0].body[0].lineno:
        raise ValueError("expected one multiline target")
    return matches[0]


def _replace(original, path, name, replacement, *, check_function=None):
    if not replacement or len(replacement)>12_000 or b"\x00" in replacement:
        raise ValueError("invalid replacement size or encoding")
    # Preserve the original signature, all bytes before the body and the entire suffix.
    # Only single-line function headers are supported by the first adapter.
    old = original.decode("utf8")
    source = replacement.decode("utf8").replace("\r\n","\n").rstrip("\n")
    if "\r" in source or "\r" in old.replace("\r\n","\n"):
        raise ValueError("unsupported line endings")
    old_lines = old.split("\n")
    lines = source.split("\n")
    try:
        base = ast.parse(old)
        target = _function(base, name)
        tree = ast.parse(source)
        new = _function(tree, name)
        if (len(tree.body)!=1 or new.decorator_list or new.lineno != 1 or new.end_lineno != len(lines)
                or not lines[0].rstrip().endswith(":")
                or old_lines[target.lineno-1].rstrip("\r") != lines[0]):
            raise ValueError("replace the target body only")
        eol = "\r\n" if old_lines[target.lineno-1].endswith("\r") else "\n"
        head = "\n".join(old_lines[:target.lineno])+"\n"
        tail = "\n".join(old_lines[target.end_lineno:])
        tail = eol+tail if target.end_lineno < len(old_lines) else ""
        body = eol.join(lines[1:])
        updated = (head+body+tail).encode()
        if len(updated)>repo.MAX_BYTES:
            raise ValueError("patched module too large")
        changed = ast.parse(updated.decode())
        patched = _function(changed, name)
        if ast.dump(patched) != ast.dump(new) or ast.dump(patched)==ast.dump(target):
            raise ValueError("inconsistent or unchanged replacement")
        patched.body = target.body
        if ast.dump(changed) != ast.dump(base):
            raise ValueError("unexpected change outside target")
        if check_function is not None:
            check_function(new)
            # AST parsing alone accepts, for example, a misplaced break.
            compile(updated, path, "exec", dont_inherit=True, optimize=0)
        elif not any(f["name"]==name and not f["reasons"] for f in repo._python(updated,path)["functions"]):
            raise ValueError("unsupported candidate function")
    except (SyntaxError, OverflowError) as exc:
        raise ValueError("invalid replacement syntax") from exc
    start = len(head.encode())
    old_end = len(original)-len(tail.encode())
    new_end = start+len(body.encode())
    restored = updated[:start]+original[start:old_end]+updated[new_end:]
    if restored != original:
        raise ValueError("rollback mismatch")
    lines = unified_diff(old.splitlines(True), updated.decode().splitlines(True),
                         "a/"+path, "b/"+path)
    patch = "".join(line if line.endswith("\n") else line+"\n\\ No newline at end of file\n"
                    for line in lines)
    diff = dict(path=path, function=name, start=start, old_end=old_end, new_end=new_end,
                before=sha256(original).hexdigest(), after=sha256(updated).hexdigest(),
                restored=sha256(restored).hexdigest(), unified_sha256=sha256(patch.encode()).hexdigest())
    return updated, diff, patch


def build(root, stage, target, replacement):
    plan = repo.stage(root, stage, verify=True)
    inventory = plan["inventory"]
    path, _, name = target.partition(":")
    if dict(path=path,function=name) not in inventory["candidates"]:
        raise ValueError("choose an eligible source module and function")
    _, members = repo._snapshot(Path(stage)/"baseline")
    baseline = _modules(inventory,members)
    updated, change, patch = _replace(members[path],path,name,replacement)
    trial = _modules(inventory,dict(members, **{path:updated}))
    if digest(repo.stage(root,stage,verify=True))!=digest(plan):
        raise ValueError("stage drift")
    return dict(stage_sha256=digest(plan), change=change, target=[path[:-3],name],
                protected=plan["protected"], replacement_sha256=sha256(replacement).hexdigest(),
                candidates=[[c["path"][:-3],c["function"]] for c in inventory["candidates"]]), patch, {
                    "baseline": baseline, "trial":trial}

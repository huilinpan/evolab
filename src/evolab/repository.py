"""Static, opt-in inventory for repository experiments. Never imports the snapshot."""
import ast
import codecs
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path, PureWindowsPath
import re
import stat
import symtable
import tokenize

from evolab.contracts import digest
from evolab.evidence import write_once

MAX_BYTES = 512 * 1024
MAX_FILES = 100
MANIFEST = "evolab-repo.json"
BLOCKED = {"__pycache__", "node_modules", "logs", "secrets", "venv", "env", "credentials"}
BUILTINS = {"len", "sum", "min", "max", "abs", "range", "enumerate", "zip", "int", "list", "dict", "set", "sorted"}
POSITIONAL = {"len": (1,1), "abs": (1,1), "range": (1,3), "int": (0,2),
              "sum": (1,2), "enumerate": (1,2), "sorted": (1,1),
              "dict": (0,1), "list": (0,1), "set": (0,1)}
KEYWORDS = {"sum": {"start"}, "sorted": {"key","reverse"}, "int": {"base"},
            "enumerate": {"start"}, "min": {"key","default"}, "max": {"key","default"},
            "zip": {"strict"}}


def _supported_call(node):
    name = node.func.id
    if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
        return False
    keys = {k.arg for k in node.keywords}
    if name != "dict" and keys - KEYWORDS.get(name, set()):
        return False
    size = len(node.args)
    if name in {"min","max"}:
        return size >= 1 and ("default" not in keys or size == 1)
    if name in POSITIONAL:
        low, high = POSITIONAL[name]
        if name in {"enumerate","sum","int"} and size == 2 and keys:
            return False
        if name == "int" and not size and keys:
            return False
        return low <= size <= high
    return name == "zip"


def _keys(obj, required):
    if type(obj) is not dict or set(obj) != set(required):
        raise ValueError("unexpected manifest fields")


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate manifest field")
    return dict(pairs)


def _check_path(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("snapshot links are not allowed")


def _name(name):
    if (type(name) is not str or len(name)>240 or not name
            or any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part)
                   or part.endswith(".") or PureWindowsPath(part).is_reserved()
                   or part.casefold().split(".")[0] in BLOCKED for part in name.split("/"))):
        raise ValueError("use a relative allowlisted file")


def _read(root, name):
    _name(name)
    p = root
    for part in name.split("/"):
        p = p/part
        _check_path(p)
    meta = p.stat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or not p.resolve().is_relative_to(root):
        raise ValueError("expected a regular private snapshot file")
    if meta.st_size > MAX_BYTES:
        raise ValueError("snapshot member exceeds size limit")
    with p.open("rb") as file:
        data = file.read(MAX_BYTES+1)
    if len(data) > MAX_BYTES:
        raise ValueError("snapshot member exceeds size limit")
    return data


def _list_int(node):
    return (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
            and node.value.id == "list" and isinstance(node.slice, ast.Name) and node.slice.id == "int")


def _inspect(fn, module, masked, wildcard):
    reasons = []
    if wildcard:
        reasons.append("unresolved_wildcard_import")
    args = fn.args
    if (not isinstance(fn, ast.FunctionDef) or fn.decorator_list or fn.type_params or args.vararg
            or args.kwarg or args.kwonlyargs or args.defaults or args.posonlyargs
            or len(args.args)!=2 or not all(_list_int(a.annotation) for a in args.args)
            or not _list_int(fn.returns)):
        reasons.append("signature")
    # Accept writes only to a fresh dictionary initialized at function entry.
    # Aliases of inputs and rebinding the accumulator are excluded.
    local_map = None
    first = fn.body[0]
    if (isinstance(first, ast.Assign) and len(first.targets) == 1
            and isinstance(first.targets[0], ast.Name)
            and isinstance(first.value, ast.Dict) and not first.value.keys):
        name = first.targets[0].id
        if (name not in {a.arg for a in args.args}
                and sum(isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id == name
                        for n in ast.walk(fn)) == 1
                and not any(isinstance(n,(ast.Match,ast.Try,ast.TryStar)) for n in ast.walk(fn))):
            local_map = name
    # The first pass only identifies review candidates. Purity is never inferred from syntax.
    for n in ast.walk(fn):
        if isinstance(n, (ast.Global,ast.Nonlocal,ast.Import,ast.ImportFrom,ast.Attribute,ast.ClassDef,
                          ast.Yield,ast.YieldFrom,ast.Await,ast.Lambda,ast.AsyncFunctionDef,
                          ast.With,ast.AsyncWith,ast.NamedExpr,ast.Delete,ast.AugAssign,ast.Raise)) or (
                isinstance(n,ast.FunctionDef) and n is not fn) or (
                isinstance(n,ast.Subscript) and isinstance(n.ctx,ast.Store)
                and not (isinstance(n.value,ast.Name) and n.value.id == local_map)) or (
                isinstance(n,ast.Call) and (not isinstance(n.func,ast.Name) or n.func.id not in BUILTINS)):
            reasons.append("unsupported_operation")
            break
        if isinstance(n, ast.Call) and not _supported_call(n):
            reasons.append("unsupported_builtin_arguments")
            break
    calls = {n.func.id for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}

    def shadows_call(table):
        return (any(s.get_name() in calls and s.is_local() for s in table.get_symbols())
                or any(shadows_call(child) for child in table.get_children()))

    def unresolved(table):
        for symbol in table.get_symbols():
            if symbol.is_global() and symbol.is_referenced() and (
                    symbol.get_name() not in BUILTINS or symbol.get_name() in masked):
                return True
        return any(unresolved(child) for child in table.get_children())
    scope = next((t for t in module.get_children() if t.get_name()==fn.name and t.get_lineno()==fn.lineno),None)
    if scope is None or unresolved(scope):
        reasons.append("external_state")
    elif shadows_call(scope):
        reasons.append("shadowed_builtin")
    return dict(name=fn.name, line=fn.lineno, end=fn.end_lineno, reasons=reasons,
                status="excluded" if reasons else "needs_dynamic_validation")


def _python(data, name):
    try:
        # The worker writes UTF-8 and imports the result from disk. A conflicting
        # encoding cookie would make Python reinterpret the reviewed text.
        encoding, _ = tokenize.detect_encoding(BytesIO(data).readline)
        if codecs.lookup(encoding).name not in ("utf-8", "utf-8-sig"):
            raise ValueError("expected UTF-8 Python source")
        text = data.decode("utf-8-sig")
        tree = ast.parse(text, filename=name)
        table = symtable.symtable(text, name, "exec")
        # Check the exact full module sent to the worker. Parsing alone accepts
        # misplaced loop controls and repeated keywords. Discard the code object.
        compile(text, name, "exec", dont_inherit=True, optimize=0)
    except SyntaxError as exc:
        raise ValueError(f"invalid Python snapshot member {name} at line {exc.lineno}") from exc
    except (ValueError, RecursionError, OverflowError) as exc:
        raise ValueError("invalid Python snapshot member") from exc
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node,ast.Import):
            imports.update(alias.name for alias in node.names)
        if isinstance(node,ast.ImportFrom):
            imports.add("."*node.level + (node.module or ""))
    masked = {s.get_name() for s in table.get_symbols() if s.is_assigned() or s.is_imported()}
    wildcard = any(isinstance(n,ast.ImportFrom) and any(a.name=="*" for a in n.names)
                   for n in ast.walk(tree))
    functions = [_inspect(f,table,masked,wildcard) for f in tree.body if isinstance(f,(ast.FunctionDef,ast.AsyncFunctionDef))]
    if len({f["name"] for f in functions}) != len(functions):
        raise ValueError("ambiguous function in manifest")
    return dict(imports=sorted(imports), functions=functions)


def _snapshot(root):
    root = Path(root).absolute()
    for part in (*root.parents,root):
        _check_path(part)
    root = root.resolve(strict=True)
    try:
        members = {MANIFEST: _read(root, MANIFEST)}
        manifest = json.loads(members[MANIFEST].decode("utf-8-sig"), object_pairs_hook=_unique)
    except (UnicodeError,json.JSONDecodeError) as exc:
        raise ValueError("invalid repository manifest") from exc
    _keys(manifest, ["schema","files","workload","tests","lock"])
    files = manifest["files"]
    if manifest["schema"]!="repo-inspect-v1" or not isinstance(files,dict) or not 1<=len(files)<=MAX_FILES:
        raise ValueError("invalid snapshot file list")
    if len({name.casefold() for name in files}) != len(files):
        raise ValueError("case-ambiguous snapshot paths")
    checks = manifest["tests"]
    lock = manifest["lock"]
    if (type(lock) is not str or lock not in files
            or not (lock.endswith(".lock") or Path(lock).name == "requirements.txt")
            or type(checks) is not list or not checks or not all(type(t) is str and t.endswith(".py")
            and t in files for t in checks) or len(set(checks))!=len(checks)):
        raise ValueError("missing tests or dependency lock")
    work = manifest["workload"]
    _keys(work, ["path","function"])
    entry = work["path"]
    if (type(entry) is not str or entry not in files or entry in checks or entry==lock
            or type(work["function"]) is not str or not work["function"].isidentifier()):
        raise ValueError("invalid workload entry")
    rows = []
    for name, expected in sorted(files.items()):
        if name != lock and not name.endswith(".py"):
            raise ValueError("only approved Python modules and lock allowed")
        data = _read(root, name)
        if sha256(data).hexdigest()!=expected:
            raise ValueError("snapshot digest mismatch")
        members[name] = data
        role = "lock" if name==lock else "test" if name in checks else "workload" if name==entry else "source"
        details = _python(data,name) if role!="lock" else {}
        if role=="workload" and work["function"] not in {f["name"] for f in details["functions"]}:
            raise ValueError("workload function not found")
        rows.append(dict(path=name,role=role,sha256=expected,**details))
    targets = [dict(path=r["path"],function=f["name"]) for r in rows if r["role"]=="source"
               for f in r["functions"] if not f["reasons"]]
    inventory = dict(schema="repo-inventory-v1", manifest_sha256=digest(manifest), files=rows, workload=work,
                     candidates=targets, status="review_required" if targets else "no_supported_function",
                     executed=False, profile=None, patch=None)
    return inventory, members


def inspect(root):
    return _snapshot(root)[0]


def _stage_plan(inventory, members):
    if not inventory["candidates"]:
        raise ValueError("no supported function for dynamic validation")
    return dict(schema="repo-stage-v1", inventory=inventory,
                file_sha256={k: sha256(v).hexdigest() for k,v in members.items()},
                copies=["baseline", "trial"], maximum_changed_functions=1,
                protected=[r["path"] for r in inventory["files"] if r["role"] != "source"] + [MANIFEST],
                required=["baseline_tests", "hotspot", "contract", "equivalence", "full_regression",
                          "local_pairs", "end_to_end_pairs", "cleanup"],
                executed=False, adoption_enabled=False, status="awaiting_isolated_validation")


def _exact_tree(folder, names):
    allowed = {Path(name).as_posix() for name in names}
    for name in names:
        allowed.update(p.as_posix() for p in Path(name).parents if p != Path("."))
    present = set()
    stack = [folder]
    while stack:
        for child in stack.pop().iterdir():
            _check_path(child)
            name = child.relative_to(folder).as_posix()
            if name not in allowed:
                raise ValueError("unexpected stage file")
            present.add(name)
            if child.is_dir():
                stack.append(child)
    if present != allowed:
        raise ValueError("incomplete stage")


def stage(root, folder, *, verify=False):
    """Materialize only bytes already inspected. No imports, patching or test execution."""
    root, folder = Path(root).absolute(), Path(folder).absolute()
    for part in (*folder.parents,folder):
        _check_path(part)
    if folder.resolve().is_relative_to(root.resolve()) or root.resolve().is_relative_to(folder.resolve()):
        raise ValueError("stage must be separate from snapshot")
    inventory, members = _snapshot(root)
    plan = _stage_plan(inventory, members)
    if not verify:
        folder.mkdir(parents=True, exist_ok=False)
        for side in plan["copies"]:
            for name, data in members.items():
                target = folder/side/name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(data)
        write_once(folder/"stage.json", plan)
    _exact_tree(folder, ["stage.json", *(f"{side}/{name}" for side in plan["copies"] for name in members)])
    if digest(json.loads(_read(folder,"stage.json").decode(), object_pairs_hook=_unique)) != digest(plan):
        raise ValueError("stage plan mismatch")
    for side in plan["copies"]:
        if _snapshot(folder/side) != (inventory, members):
            raise ValueError("stage differs from snapshot")
    if _snapshot(root) != (inventory, members):
        raise ValueError("source snapshot changed")
    return plan


def configure(commands):
    repo = commands.add_parser("repo", help="static repository inventory")
    actions = repo.add_subparsers(dest="operation", required=True)
    from evolab.repo_validation import configure as configure_validation
    configure_validation(actions)
    from evolab.repo_isolation import configure as configure_isolation
    configure_isolation(actions)
    from evolab.repo_execution import configure as configure_execution
    configure_execution(actions)
    from evolab.repo_optimization import configure as configure_optimization
    configure_optimization(actions)
    from evolab.repo_workflow import configure as configure_workflow
    configure_workflow(actions)
    for name in ("stage", "check-stage"):
        cmd = actions.add_parser(name, allow_abbrev=False)
        cmd.add_argument("snapshot", type=Path)
        cmd.add_argument("--out" if name == "stage" else "--stage", dest="folder", type=Path, required=True)
    p = actions.add_parser("inspect")
    p.add_argument("snapshot",type=Path)
    p.add_argument("--out",type=Path,help="new directory outside snapshot, otherwise stdout")


def execute(args):
    if args.operation in ("propose","optimize","review"):
        from evolab.repo_workflow import execute as workflow
        return workflow(args)
    if args.operation in ("plan-optimization","run-optimization","review-optimization"):
        from evolab.repo_optimization import execute as optimize
        return optimize(args)
    if args.operation in ("execute-isolation","audit-isolation"):
        from evolab.repo_execution import execute as execute_repository
        return execute_repository(args)
    if args.operation in ("prepare-isolation","check-isolation"):
        from evolab.repo_isolation import execute as check_isolation
        return check_isolation(args)
    if args.operation in ("rehearse", "replay"):
        from evolab.repo_validation import execute as validate
        return validate(args)
    if args.operation in ("stage","check-stage"):
        result = stage(args.snapshot, args.folder, verify=args.operation == "check-stage")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    result = inspect(args.snapshot)
    if args.out:
        if args.out.resolve().is_relative_to(args.snapshot.resolve()):
            raise ValueError("output must be outside snapshot")
        args.out.mkdir(parents=True, exist_ok=False)
        write_once(args.out/"inventory.json",result)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0

"""Conservative static map for the V4.1 pure-Python snapshot subset. Never import a target."""
import ast
import keyword
from pathlib import PurePosixPath
import sys

STDLIB = {"math", "statistics", "collections", "itertools", "functools", "operator",
          "bisect", "decimal", "fractions", "re", "string", "typing", "datetime",
          "json", "heapq", "unicodedata", "__future__"}
DENIED = {"eval", "exec", "compile", "open", "breakpoint", "input", "globals", "locals",
          "vars", "getattr", "setattr", "delattr", "help", "exit", "quit", "load_tests"}


def require(condition, message="unsupported project structure"):
    if not condition:
        raise ValueError(message)


def modules(files):
    paths = {}
    tests = set()
    src = any(path.startswith("src/") for path in files)
    for path in sorted(files):
        if not path.endswith(".py"):
            continue
        parts = list(PurePosixPath(path).with_suffix("").parts)
        is_test = parts[0]=="tests" or parts[-1].startswith("test_") or parts[-1].endswith("_test")
        if path.startswith("src/"):
            require(not is_test)
            parts.pop(0)
        elif src:
            require(is_test, "mixed source layouts")
        if parts[-1]=="__init__":
            parts.pop()
        require(parts and all(p.isidentifier() and not keyword.iskeyword(p) for p in parts))
        require(parts[0] not in sys.stdlib_module_names and parts[0] not in sys.builtin_module_names
                and not parts[0].startswith("__"), "module name shadows the runtime")
        key = ".".join(parts)
        require(key not in paths, "duplicate module")
        paths[key] = path
        if is_test:
            tests.add(key)
    for name in paths:
        if "." in name:
            parent = name.rsplit(".",1)[0]
            if parent=="tests" and parent not in paths:
                continue
            require(paths.get(parent,"").endswith("/__init__.py"), "missing package initializer")
    return paths, tests


def parse(text,*,test=False):
    try:
        tree = ast.parse(text, filename="<snapshot>")
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        raise ValueError("invalid Python source") from None
    # Ignore only the exact standalone unittest launcher. Importing a test module
    # in the container leaves its __main__ guard false.
    if test and tree.body and isinstance(tree.body[-1],ast.If):
        guard = ast.parse('if __name__ == "__main__": unittest.main()').body[0]
        if ast.dump(tree.body[-1])==ast.dump(guard):
            tree.body.pop()
    # A static subset for dependency and scope analysis, not an execution sandbox.
    for n in ast.walk(tree):
        if isinstance(n,(ast.Import,ast.ImportFrom)):
            require(n in tree.body,"imports must be explicit and unconditional")
        if isinstance(n,ast.Name):
            require(n.id not in DENIED and not n.id.startswith("__"),"dynamic operation not supported")
        if isinstance(n,ast.Attribute):
            require(not n.attr.startswith("_") and isinstance(n.ctx,ast.Load))
        if isinstance(n,ast.FunctionDef):
            require(not n.decorator_list and n.name not in DENIED and not n.name.startswith("__"))
        require(not isinstance(n,(ast.AsyncFunctionDef,ast.Global,ast.Nonlocal,ast.Lambda,ast.Yield,
                                  ast.YieldFrom,ast.Await,ast.NamedExpr)))
    return tree


def doc(n):
    return isinstance(n,ast.Expr) and isinstance(n.value,ast.Constant) and isinstance(n.value.value,str)


def imports(module, tree, paths, tests, functions, stdlib):
    aliases = {}
    for n in tree.body:
        if not isinstance(n,(ast.Import,ast.ImportFrom)):
            continue
        for item in n.names:
            require(item.name!="*" and not item.name.startswith("__"),"wildcard or private import")
            direct = isinstance(n,ast.Import)
            target = item.name if direct else n.module or ""
            if not direct and n.level:
                parent = module.split(".")
                if not paths[module].endswith("/__init__.py"):
                    parent.pop()
                require(len(parent)>=n.level,"relative import outside package")
                target = ".".join(parent[:len(parent)+1-n.level]+([target] if target else []))
            alias = item.asname or (item.name.split(".")[0] if direct else item.name)
            require(alias not in aliases and module+":"+alias not in functions,"ambiguous binding")
            child = target+"."+item.name
            if target in paths:
                require(target not in tests, "imports from tests are not permitted")
                if direct:
                    resolved = target if item.asname else alias
                elif child in paths and child not in tests:
                    resolved = child
                else:
                    resolved = target+":"+item.name
                    require(resolved in functions, "missing imported function")
            else:
                require(target in STDLIB or (target=="unittest" and module in tests),
                        "missing or unapproved dependency")
                require(target!="__future__" or item.name=="annotations")
                stdlib.add(target)
                resolved = target if direct else child
            aliases[alias] = resolved
    return aliases


def reference(node, aliases):
    if isinstance(node,ast.Name):
        return aliases.get(node.id,node.id)
    if isinstance(node,ast.Attribute):
        return reference(node.value,aliases)+"."+node.attr
    return ""


def links(fn, module, aliases, functions, paths):
    found = set()
    local = {k.split(":")[1] for k in functions if k.startswith(module+":")}
    direct = {n.func for n in ast.walk(fn) if isinstance(n,ast.Call)}
    for n in ast.walk(fn):
        if (isinstance(n,ast.Name) and isinstance(n.ctx,ast.Store)) or isinstance(n,ast.arg):
            name = n.id if isinstance(n,ast.Name) else n.arg
            require(name not in aliases and name not in local, "shadowed project binding")
        if isinstance(n,ast.FunctionDef):
            require(n is fn,"nested definition")
        if isinstance(n,(ast.Name,ast.Attribute)) and isinstance(n.ctx,ast.Load):
            ref = reference(n,aliases)
            parent,_,name = ref.rpartition(".")
            if ":" not in ref and parent in paths and ref not in paths:
                ref = parent+":"+name
                require(ref in functions,"missing function")
            if ref in local:
                ref = module+":"+ref
            if ref in functions:
                require(n in direct,"indirect project calls are not supported")
                found.add(ref)
    return sorted(found)


def analyze(files, entry):
    paths, test_modules = modules(files)
    trees = {key:parse(files[p].decode("utf-8-sig"),test=key in test_modules) for key,p in paths.items()}
    functions = {}
    for module,tree in trees.items():
        for n in tree.body:
            if doc(n) or isinstance(n,(ast.Import,ast.ImportFrom)):
                continue
            if isinstance(n,ast.Assign) and all(isinstance(t,ast.Name) for t in n.targets):
                require(not any(isinstance(x,(ast.Call,ast.Attribute,ast.Name)) and x not in n.targets
                                for x in ast.walk(n)), "unsupported initializer")
                continue
            if module in test_modules:
                require(isinstance(n,ast.ClassDef) and not n.decorator_list and len(n.bases)==1,
                        "expected unittest cases")
                continue
            require(isinstance(n,ast.FunctionDef),"only module-level functions are supported")
            key = module+":"+n.name
            require(key not in functions and len(functions)<256, "ambiguous or excessive definitions")
            functions[key] = n
    require(entry in functions,"entry must be an existing module:function")
    signature = functions[entry].args
    require(not (signature.vararg or signature.kwarg or signature.kwonlyargs),"unsupported signature")
    calls, tests, stdlib = {}, {}, set()
    for module,tree in trees.items():
        aliases = imports(module,tree,paths,test_modules,functions,stdlib)
        names = {k.split(":")[1] for k in functions if k.startswith(module+":")} | set(aliases)
        before = len(tests)
        for n in tree.body:
            if isinstance(n,(ast.Assign,ast.ClassDef)):
                for name in ([n.name] if isinstance(n,ast.ClassDef) else [t.id for t in n.targets]):
                    require(name not in names,"shadowed definition")
                    names.add(name)
            if isinstance(n,ast.FunctionDef):
                calls[module+":"+n.name] = links(n,module,aliases,functions,paths)
            if isinstance(n,ast.ClassDef):
                require(reference(n.bases[0],aliases)=="unittest.TestCase" and not n.keywords)
                for method in n.body:
                    if doc(method):
                        continue
                    require(isinstance(method,ast.FunctionDef))
                    if not method.name.startswith("test"):
                        continue
                    key = ".".join([module,n.name,method.name])
                    require(key not in tests and len(tests)<256)
                    tests[key] = links(method,module,aliases,functions,paths)
        if module in test_modules and not paths[module].endswith("/__init__.py"):
            require(len(tests)>before,"test module without discoverable tests")

    def closure(roots):
        seen, pending = set(), list(roots)
        while pending:
            key = pending.pop()
            if key not in seen:
                seen.add(key)
                pending.extend(calls[key])
        return sorted(seen)

    covered = {key:closure(links) for key,links in tests.items()}
    require(tests and any(entry in refs for refs in covered.values()),"no original unittest covers the entry")
    reachable = closure([entry])
    scope = {paths[key.split(":")[0]] for key in reachable}
    require(not any(p.endswith("/__init__.py") for p in scope),"initializer is protected")
    return dict(entry=entry,modules=paths,test_modules=sorted(test_modules),tests=sorted(tests),test_links=tests,
                arity=[len(signature.args)+len(signature.posonlyargs)-len(signature.defaults),
                       len(signature.args)+len(signature.posonlyargs)],
                lines={k:[v.lineno,v.end_lineno] for k,v in functions.items()},
                calls=calls,reachable=reachable,test_reach=covered,scope=sorted(scope),protected=sorted(set(files)-scope),
                dependencies=dict(python="3.12.14",stdlib=sorted(stdlib),third_party=[]))

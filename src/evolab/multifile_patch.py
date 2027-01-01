"""Literal, independently authorized edits. Only materialize complete trees in new directories."""
import ast
from difflib import unified_diff
from hashlib import sha256
import json
from pathlib import Path

from evolab import project_import as imp, project_scope, repository
from evolab.evidence import decode_json
from evolab.project_scope import require

FILES = {"bundle.json","forward.diff","reverse.diff"}
ACTIONS = ("propose-patch","check-patch","apply-copy","undo-copy","test-patch","review-patch")


def encode(data):
    return (json.dumps(data,ensure_ascii=False,sort_keys=True,allow_nan=False,indent=2)+"\n").encode()


def hashes(files):
    return {k:sha256(v).hexdigest() for k,v in files.items()}


def write(path,data):
    with path.open("xb") as stream:
        stream.write(data)


def scope_path(path):
    repository._name(path)
    name = Path(path).stem.casefold()
    require(path.endswith(".py") and name.isidentifier() and name not in {"tests","test"}
            and not name.startswith(("__","test_"))
            and not name.endswith("_test") and "tests" not in path.casefold().split("/")
            and not imp.SENSITIVE.search(path), "only approved source modules may change")


def signature(data):
    tree = project_scope.parse(data.decode("utf-8-sig"))
    return {fn.name:ast.dump(fn.args) for fn in tree.body if isinstance(fn,ast.FunctionDef)}


def revise(data,operations):
    require(type(operations) is list and 1<=len(operations)<=32,"expected 1 to 32 replacements")
    spans = []
    for op in operations:
        require(type(op) is dict and set(op)=={"before","after"} and
                all(type(x) is str and x for x in op.values()),"invalid literal edit")
        old,new = op["before"].encode(),op["after"].encode()
        start = data.find(old)
        require(old!=new and start>=0 and data.find(old,start+1)<0,"ambiguous or stale edit")
        spans.append((start,old,new))
    result, inverse, cursor = bytearray(),[],0
    for start,old,new in sorted(spans):
        require(start>=cursor,"overlapping edits")
        result.extend(data[cursor:start])
        inverse.append(dict(at=len(result),remove=len(new),insert=old.decode()))
        result.extend(new)
        cursor = start+len(old)
    result.extend(data[cursor:])
    require(data!=result,"empty change")
    return bytes(result),inverse


def reverse(files,bundle):
    require(hashes(files)==bundle["after"],"patched snapshot drift")
    restored = dict(files)
    for key in bundle["add"]:
        del restored[key]
    for key,edits in bundle["inverse"].items():
        value = files[key]
        for step in reversed(edits):
            at = step["at"]
            value = value[:at]+step["insert"].encode()+value[at+step["remove"]:]
        restored[key] = value
    require(hashes(restored)==bundle["before"],"rollback mismatch")
    return restored


def build(inv,files,token,changes,edit,add):
    require(hashes(files)==inv["files"],"source digest mismatch")
    require(type(changes) is dict and type(edit) is list and type(add) is list
            and all(type(p) is str for p in edit+add),"invalid authorization")
    require(1<=len(edit) and 2<=len(changes)<=12 and len(edit+add)==len(changes)
            and set(edit+add)==set(changes),"approved paths must exactly match edits")
    require(set(edit)<=set(inv["scope"]) and not set(edit)&set(inv["protected"]),
            "edit outside reachable source files")
    require(len(encode(changes))<=131072,"oversized change")
    trial = dict(files)
    inverse = {}
    for path in sorted(changes):
        scope_path(path)
        if path in edit:
            value,inverse[path] = revise(files[path],changes[path])
        else:
            require(path not in files and type(changes[path]) is str and changes[path].strip(),
                    "new file already exists or has no contents")
            require(any(Path(path).parent==Path(p).parent for p in inv["scope"]),
                    "new module must use an existing source directory")
            value = changes[path].encode()
        imp.validate(path,value)
        if path in edit:
            original,updated = signature(files[path]),signature(value)
            require(original.items()<=updated.items(),"existing function signature changed")
        trial[path] = value
    total = sum(map(len,trial.values()))
    names = set(trial)
    for path in trial:
        names.update(p.as_posix() for p in Path(path).parents if p!=Path("."))
    require(total<=repository.MAX_BYTES and len(names)<=repository.MAX_FILES
            and len({p.casefold() for p in names})==len(names),"snapshot limit or filename collision")
    info = project_scope.analyze(trial,inv["entry"])
    require(set(changes)<=set(info["scope"]) and inv["tests"]==info["tests"]
            and inv["test_modules"]==info["test_modules"],"unreachable changes or test drift")
    info.update(schema=inv["schema"],files=hashes(trial),bytes=total,read_only=True,
                source_guard=inv["source_guard"],config=inv["config"])
    bundle = dict(schema="multifile-patch-v1",entry=inv["entry"],inventory_sha256=token,
                  before=inv["files"],after=info["files"],edit=sorted(edit),add=sorted(add),
                  changes=changes,inverse=inverse,protected=inv["protected"],auto_apply=False,
                  origin="manual",requests=0)
    require(reverse(trial,bundle)==files,"non-reversible patch")
    return bundle,info,trial


def diff(left,right):
    lines = []
    for name in sorted(set(left)|set(right)):
        if left.get(name)==right.get(name):
            continue
        old = left.get(name,b"").decode().splitlines(True)
        new = right.get(name,b"").decode().splitlines(True)
        for line in unified_diff(old,new,"a/"+name if name in left else "/dev/null",
                                 "b/"+name if name in right else "/dev/null"):
            lines.append(line if line.endswith("\n") else line+"\n\\ No newline at end of file\n")
    return "".join(lines).encode()


def artifacts(bundle,files,trial):
    return {"bundle.json":encode(bundle),"forward.diff":diff(files,trial),"reverse.diff":diff(trial,files)}


def verify(folder,key,inv,files,token):
    folder = imp.checked(folder)
    require({p.name for p in folder.iterdir()}==FILES,"unexpected patch files")
    raw = imp.read(folder/"bundle.json",2**20)
    require(sha256(raw).hexdigest()==key,"incorrect patch digest")
    saved = decode_json(raw)
    require(type(saved) is dict,"invalid patch")
    bundle,info,trial = build(inv,files,token,saved.get("changes"),saved.get("edit"),saved.get("add"))
    require(all(imp.read(folder/name,2**20)==data for name,data in artifacts(bundle,files,trial).items()),
            "patch or approval changed")
    return bundle,info,trial


def outside(dest,inv,*inputs):
    out = imp.separate(dest,*inputs)
    require(all(imp.location(p)!=inv["source_guard"] for p in (out,*out.parents)),
            "no output in original project")
    return out


def materialize(source,out,expected,target,entry):
    source = imp.checked(source)
    require(imp.scan(source,entry)[1]==expected,"clean input differs from approved snapshot")
    out.mkdir(parents=True)
    for name,value in target.items():
        path = out/name
        path.parent.mkdir(parents=True,exist_ok=True)
        write(path,value)
    require(imp.scan(out,entry)[1]==target and imp.scan(source,entry)[1]==expected,
            "copy or input changed during rehearsal")


def configure(actions):
    for name in ACTIONS:
        cmd = actions.add_parser(name,allow_abbrev=False,help="V4.2 snapshot patch / "+name)
        cmd.add_argument("stage",type=Path)
        cmd.add_argument("--expect",required=True,help="independently retained inventory SHA-256")
        if name=="propose-patch":
            cmd.add_argument("--changes",type=Path,required=True)
            cmd.add_argument("--edit",action="append",required=True,help="one existing source path")
            cmd.add_argument("--add",action="append",default=[],help="one new module path")
        else:
            cmd.add_argument("--patch",type=Path,required=True)
            cmd.add_argument("--patch-expect",required=True,help="approved bundle.json SHA-256")
        if name in ("apply-copy","undo-copy"):
            cmd.add_argument("--input",type=Path,required=True)
        if name in ("test-patch","review-patch"):
            cmd.add_argument("--cases",type=Path,required=True)
            cmd.add_argument("--loads",type=Path,help="independent performance inputs and expectations")
        if name=="review-patch":
            cmd.add_argument("--run",type=Path,required=True)
            cmd.add_argument("--run-expect",required=True)
        elif name!="check-patch":
            cmd.add_argument("--out",type=Path,required=True)


def execute(args):
    inv,files = imp.verify(args.stage,args.expect)
    if args.operation=="propose-patch":
        out = outside(args.out,inv,args.stage,args.changes)
        changes = decode_json(imp.read(imp.checked(args.changes),131072))
        bundle,info,trial = build(inv,files,args.expect,changes,args.edit,args.add)
        outputs = artifacts(bundle,files,trial)
        out.mkdir(parents=True)
        for name,data in outputs.items():
            write(out/name,data)
        print("proposal only | bundle SHA-256",sha256(outputs["bundle.json"]).hexdigest())
        return 0
    bundle,info,trial = verify(args.patch,args.patch_expect,inv,files,args.expect)
    if args.operation in ("test-patch","review-patch"):
        from evolab.multifile_gate import execute as assess
        return assess(args,inv,files,bundle,info,trial)
    if args.operation in ("apply-copy","undo-copy"):
        out = outside(args.out,inv,args.stage,args.patch,args.input)
        if args.operation=="apply-copy":
            materialize(args.input,out,files,trial,inv["entry"])
        else:
            materialize(args.input,out,trial,reverse(trial,bundle),inv["entry"])
        imp.verify(args.stage,args.expect)
    print("verified",args.operation,args.patch_expect)
    return 0

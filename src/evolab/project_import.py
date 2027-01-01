"""V4.1 opt-in snapshot import. No discovery outside the selected directory, no build hooks."""
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import tomllib

from evolab import repository
from evolab.evidence import write_once
from evolab.project_scope import analyze, require

CONFIGS = {"requirements.txt","pyproject.toml","README.md","LICENSE","LICENSE.txt"}
SENSITIVE = re.compile(r"(?i)(?:secret|credential|password|passwd|token|private[_-]?key|api[_-]?key|id_rsa|auth[_-]?key)")
MATERIAL = re.compile(
    r"(?im)-----BEGIN [^\r\n]*PRIVATE KEY-----|(?:secret|credential|password|passwd|token|api[_-]?key|private[_-]?key)"
    r"""[\w-]*["']?\s*[:=]|(?:https?://)[^/\s]+:[^/\s]+@|(?:sk-[a-zA-Z0-9_-]{20,}|gh[pousr]_[a-zA-Z0-9]{30,}|AKIA[A-Z0-9]{16})""")


def plain(path):
    repository._check_path(path)
    try:
        s = path.lstat()
    except FileNotFoundError:
        return None
    require(not getattr(s,"st_file_attributes",0) & 0x400, "snapshot reparse point")
    require(stat.S_ISDIR(s.st_mode) or (stat.S_ISREG(s.st_mode) and s.st_nlink==1),
            "expected unlinked ordinary file")
    return s


def checked(path):
    require(not str(path).startswith(("\\\\","//")), "select a local path")
    path = Path(path).absolute()
    require(".." not in path.parts,"use a normalized path")
    for part in (*reversed(path.parents),path):
        plain(part)
    return path.resolve()


def separate(out,*inputs):
    out = checked(out)
    for other in inputs:
        other = checked(other)
        require(not (out.is_relative_to(other) or other.is_relative_to(out)),"overlapping paths")
    require(not out.exists(),"choose a new output directory")
    return out


def read(path, limit=repository.MAX_BYTES):
    info = plain(path)
    require(info and stat.S_ISREG(info.st_mode) and info.st_size<=limit,"invalid file size or type")
    with path.open("rb") as handle:
        current = os.fstat(handle.fileno())
        require(os.path.samestat(info,current) and current.st_nlink==1,"changed source file")
        data = handle.read(limit+1)
    require(len(data)==info.st_size<=limit,"source length changed")
    return data


def validate(name,data):
    require(name in CONFIGS or name.endswith(".py"),"unsupported snapshot file")
    require(not SENSITIVE.search(name) and name.split("/")[-1].casefold() not in
            {"setup.py","conftest.py","sitecustomize.py","usercustomize.py"}, "sensitive or executable configuration")
    text = data.decode("utf-8-sig")
    require("\0" not in text and not MATERIAL.search(text),"sensitive or binary material")
    if name.endswith(".py"):
        for line in text.splitlines()[:2]:
            cookie = re.match(r"^\s*#.*?coding[:=]\s*([-\w.]+)",line)
            require(not cookie or cookie[1].lower() in ("utf8","utf-8","utf_8"),
                    "only UTF-8 sources are supported")
    if name=="requirements.txt":
        require(all(not line.strip() or line.lstrip().startswith("#") for line in text.splitlines()),
                "third-party dependencies not approved")
    if name=="pyproject.toml":
        try:
            obj = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            raise ValueError("invalid project metadata") from None
        project = obj.get("project")
        require(set(obj)=={"project"} and isinstance(project,dict)
                and set(project)<={"name","version","description","requires-python","dependencies"}
                and project.get("dependencies",[])==[]
                and all(type(v) is str for k,v in project.items() if k!="dependencies"),
                "unapproved metadata or dependencies")
        require(project.get("requires-python") in (None,"==3.12.*","==3.12.14","~=3.12")
                or re.fullmatch(r">=3\.(?:[7-9]|1[012])(?:,\s*<4)?",project["requires-python"]),
                "unsupported Python constraint")


def location(root):
    return sha256(os.fsencode(os.path.normcase(root))).hexdigest()


def scan(root, entry, *, original=None):
    require(root.is_dir(),"missing project snapshot")
    files,seen,total = {},set(),0
    stack = [root]
    while stack:
        folder = stack.pop()
        for path in folder.iterdir():
            name = path.relative_to(root).as_posix()
            repository._name(name)
            require(len(seen)<repository.MAX_FILES and name.casefold() not in seen
                    and len(name.split("/"))<=10, "ambiguous path or excessive snapshot")
            seen.add(name.casefold())
            meta = plain(path)
            require(meta and path.resolve().is_relative_to(root),"unsafe snapshot member")
            if stat.S_ISDIR(meta.st_mode):
                require(not SENSITIVE.search(name) and any(path.iterdir()),"empty or sensitive folder")
                stack.append(path)
                continue
            require(original is None or not meta.st_mode & 0o222,"snapshot copy must stay read-only")
            total += meta.st_size
            require(total<=repository.MAX_BYTES,"snapshot size exceeded")
            require((name in CONFIGS or name.endswith(".py")) and not SENSITIVE.search(name),
                    "unsupported or sensitive member")
            data = read(path)
            validate(name,data)
            files[name] = data
    analysis = analyze(files,entry)
    inventory = dict(schema="project-import-v1",**analysis,source_guard=original or location(root),
                     files={k:sha256(files[k]).hexdigest() for k in sorted(files)},
                     config=sorted(set(files)&CONFIGS),bytes=total,read_only=True)
    return inventory,files


def stage(root,entry,out):
    root = checked(root)
    out = separate(out,root)
    inventory,files = scan(root,entry)
    out.mkdir(parents=True)
    for name,data in files.items():
        target = out/"snapshot"/name
        target.parent.mkdir(parents=True,exist_ok=True)
        with target.open("xb") as stream:
            stream.write(data)
        target.chmod(0o444)
    write_once(out/"inventory.json",inventory)
    token = sha256(read(out/"inventory.json")).hexdigest()
    require(verify(out,token)==(inventory,files)==scan(root,entry),"source or copy changed")
    return token


def verify(out,token):
    from evolab.evidence import decode_json
    from evolab.contracts import digest
    out = checked(out)
    require(out.is_dir() and {p.name for p in out.iterdir()}=={"inventory.json","snapshot"})
    raw = read(out/"inventory.json")
    require(sha256(raw).hexdigest()==token, "import digest mismatch")
    saved = decode_json(raw)
    require(type(saved) is dict and type(saved.get("entry")) is str)
    require(type(saved.get("source_guard")) is str and re.fullmatch("[0-9a-f]{64}",saved["source_guard"]))
    inventory,files = scan(checked(out/"snapshot"),saved["entry"],original=saved["source_guard"])
    require(digest(saved)==digest(inventory),"changed snapshot or scope")
    return inventory,files


def configure(actions):
    imp = actions.add_parser("import",allow_abbrev=False,help="freeze a restricted local Python snapshot")
    imp.add_argument("snapshot",type=Path)
    imp.add_argument("--entry",required=True,help="module:function")
    imp.add_argument("--out",type=Path,required=True)
    for name in ("check-import","baseline","check-baseline"):
        cmd = actions.add_parser(name,allow_abbrev=False)
        cmd.add_argument("stage",type=Path)
        cmd.add_argument("--expect",required=True,help="inventory SHA-256 saved during import")
        if name!="check-import":
            cmd.add_argument("--cases",type=Path,required=True,help="independent control and issue JSON")
            if name=="baseline":
                cmd.add_argument("--out",type=Path,required=True)
            else:
                cmd.add_argument("--run",type=Path,required=True)
                cmd.add_argument("--run-expect",required=True)


def execute(args):
    if args.operation=="import":
        token = stage(args.snapshot,args.entry,args.out)
        print("imported | inventory SHA-256",token)
    elif args.operation=="check-import":
        inventory,_ = verify(args.stage,args.expect)
        print("verified",inventory["entry"],args.expect)
    else:
        from evolab.project_baseline import execute as baseline
        return baseline(args)
    return 0

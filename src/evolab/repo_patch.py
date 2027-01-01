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


# ---------- EV-08: Plan-Bound Constrained Patch Bundle ----------

PATCH_BUNDLE_SCHEMA = "repo-patch-bundle-v1"
ALLOWED_ORIGINS = ("rule", "manual", "replay")


def load_replay_replacement(replay_path: Path, target: str) -> tuple[bytes, str]:
    """Read an offline replay JSON recording without fabricating live model provenance."""
    from evolab.evidence import read_json

    raw = read_json(replay_path)
    if (
        not isinstance(raw, dict)
        or set(raw) != {"version", "task", "responses"}
        or type(raw["version"]) is not int
        or raw["version"] != 1
        or raw["task"] != target
        or not isinstance(raw["responses"], list)
        or not raw["responses"]
    ):
        raise ValueError("invalid repository candidate replay recording")
    first = raw["responses"][0]
    if not isinstance(first, dict) or set(first) != {"source"} or type(first["source"]) is not str:
        raise ValueError("invalid replay candidate entry")
    source = first["source"]
    if not source.strip() or len(source.encode("utf-8")) > 12_000:
        raise ValueError("invalid replay candidate source size")
    return source.encode("utf-8"), digest(raw)


def _diff_stats(patch_text: str) -> dict:
    added = sum(1 for ln in patch_text.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in patch_text.splitlines() if ln.startswith("-") and not ln.startswith("---"))
    return {
        "changed_files": 1,
        "changed_functions": 1,
        "added_lines": added,
        "removed_lines": removed,
        "diff_bytes": len(patch_text.encode("utf-8")),
    }


def build_constrained_patch(
    root: Path,
    plan_dir: Path,
    *,
    origin: str,
    replacement: bytes | None = None,
    reason: str | None = None,
    target_override: str | None = None,
    recording_sha256: str | None = None,
) -> tuple[dict, str, bytes]:
    """Build a single-function minimal diff bound to an audited EV-07 plan without modifying root."""
    from evolab import repo_optimization, repo_profile

    if origin not in ALLOWED_ORIGINS:
        raise ValueError(f"unsupported or forged patch origin: {origin!r}")

    inv_before, members_before = repo._snapshot(root)
    plan = repo_profile.verify_plan(plan_dir, root)

    target = target_override if target_override is not None else plan.get("recommended_target")
    if type(target) is not str or ":" not in target:
        raise ValueError("optimization plan has no admitted target")
    path, _, fn_name = target.partition(":")
    if path in plan["scope"]["protected_files"]:
        raise ValueError(f"protected_file_modification: cannot modify {path}")
    if target not in plan.get("admitted_targets", []):
        raise ValueError(f"out_of_scope_change: target {target} is not admitted")
    if dict(path=path, function=fn_name) not in inv_before["candidates"]:
        raise ValueError(f"out_of_scope_change: target {target} is not statically eligible")

    if origin == "rule":
        proposed = repo_optimization.propose(root)
        if replacement is not None and replacement != proposed:
            raise ValueError("manual replacement cannot be attributed to rule")
        replacement = proposed
        reason_text = (reason or "离线规则：使用单遍频次表替代嵌套计数遍历，保持函数签名与外部行为不变。").strip()
    else:
        if replacement is None or not isinstance(replacement, bytes):
            raise ValueError("replacement bytes required for manual/replay patch")
        reason_text = (reason or "").strip()
        if not reason_text or len(reason_text) > 300:
            raise ValueError("non-empty rationale (<= 300 chars) required")
        if origin == "replay" and (type(recording_sha256) is not str or len(recording_sha256) != 64):
            raise ValueError("replay patch requires recording_sha256")

    updated, change, patch_text = _replace(members_before[path], path, fn_name, replacement)

    inv_after, members_after = repo._snapshot(root)
    if inv_after != inv_before or members_after != members_before:
        raise ValueError("source snapshot changed unexpectedly during patch build")

    bundle = {
        "schema": PATCH_BUNDLE_SCHEMA,
        "snapshot_sha256": inv_before["manifest_sha256"],
        "plan_sha256": digest(plan),
        "origin": origin,
        "reason": reason_text,
        "recording_sha256": recording_sha256,
        "target": target,
        "target_path": path,
        "target_function": fn_name,
        "editable_scope": list(plan["scope"]["editable_scope"]),
        "protected_files": list(plan["scope"]["protected_files"]),
        "replacement_sha256": sha256(replacement).hexdigest(),
        "diff": change,
        "rollback": {
            "before": change["before"],
            "after": change["after"],
            "restored": change["restored"],
            "reversible": change["before"] == change["restored"],
        },
        "change_stats": _diff_stats(patch_text),
        "snapshot_unchanged": True,
        "applied_to_source": False,
        "verify_command": "python -m evolab repo patch <snapshot> --verify <patch_dir>",
    }
    return bundle, patch_text, replacement


def render_patch_md(bundle: dict, patch_text: str) -> str:
    st = bundle["change_stats"]
    rb = bundle["rollback"]
    lines = [
        "# EvoLab · 受限仓库单函数补丁记录",
        "",
        f"- 补丁目标：`{bundle['target']}` · 来源：`{bundle['origin']}` · 未写回原仓库（`applied_to_source={bundle['applied_to_source']}`）",
        f"- 原快照未改动：`{bundle['snapshot_unchanged']}`（摘要 `{bundle['snapshot_sha256'][:16]}`）",
        f"- 改动规模：`{st['changed_files']}` 个文件、`{st['changed_functions']}` 个函数、`+{st['added_lines']} / -{st['removed_lines']}` 行（`{st['diff_bytes']}` 字节）",
        f"- 回滚校验：`reversible={rb['reversible']}`（`before={rb['before'][:12]}` · `after={rb['after'][:12]}` · `restored={rb['restored'][:12]}`）",
        f"- 修改理由：{bundle['reason']}",
        "",
        "## 最小统一差异 (`patch.diff`)",
        "",
        "```diff",
        patch_text.rstrip("\n"),
        "```",
        "",
        "## 受保护文件（禁止修改）",
        "",
        *[f"- `{f}`" for f in bundle["protected_files"]],
        "",
        "## 复查命令",
        "",
        "```powershell",
        bundle["verify_command"],
        "```",
    ]
    return "\n".join(lines) + "\n"


def save_patch_bundle(
    bundle: dict,
    patch_text: str,
    replacement: bytes,
    out_dir: Path,
    snapshot_root: Path | None = None,
) -> Path:
    from evolab.evidence import write_once

    out = out_dir.absolute()
    for part in (*out.parents, out):
        repo._check_path(part)
    if snapshot_root is not None and out.resolve().is_relative_to(snapshot_root.resolve()):
        raise ValueError("output must be outside snapshot")
    if out.exists():
        raise ValueError("output directory already exists")
    out.mkdir(parents=True, exist_ok=False)
    write_once(out / "patch_bundle.json", bundle)
    (out / "patch.diff").write_bytes(patch_text.encode("utf-8"))
    (out / "replacement.txt").write_bytes(replacement)
    (out / "checksum.txt").write_text(digest(bundle) + "\n", encoding="ascii", newline="\n")
    (out / "report.md").write_text(render_patch_md(bundle, patch_text), encoding="utf-8", newline="\n")
    return out


def verify_patch_bundle(patch_dir: Path, snapshot_root: Path) -> tuple[dict, str, bytes]:
    """Recompute minimal diff and rollback proof from snapshot + replacement to detect tampering."""
    from evolab.evidence import read_json

    b_file = patch_dir / "patch_bundle.json"
    d_file = patch_dir / "patch.diff"
    r_file = patch_dir / "replacement.txt"
    c_file = patch_dir / "checksum.txt"
    if not (b_file.is_file() and d_file.is_file() and r_file.is_file() and c_file.is_file()):
        raise ValueError("missing patch bundle files")

    bundle = read_json(b_file)
    if digest(bundle) != c_file.read_text(encoding="ascii").strip():
        raise ValueError("patch bundle checksum mismatch")
    replacement = r_file.read_bytes()
    stored_patch = d_file.read_bytes().decode("utf-8")
    return validate_patch(snapshot_root, bundle, replacement, stored_patch)


def validate_patch(snapshot_root, bundle, replacement, stored_patch):
    if not isinstance(bundle, dict) or bundle.get("schema") != PATCH_BUNDLE_SCHEMA:
        raise ValueError("invalid patch bundle schema")
    if bundle.get("origin") not in ALLOWED_ORIGINS:
        raise ValueError("invalid or forged patch origin")
    if bundle.get("applied_to_source") is not False or bundle.get("snapshot_unchanged") is not True:
        raise ValueError("patch bundle violates read-only source invariant")
    if bundle["origin"] == "replay" and (type(bundle.get("recording_sha256")) is not str or len(bundle["recording_sha256"]) != 64):
        raise ValueError("replay patch missing recording_sha256")

    inv, members = repo._snapshot(snapshot_root)
    if bundle.get("snapshot_sha256") != inv["manifest_sha256"]:
        raise ValueError("patch bundle belongs to a different snapshot")

    path = bundle.get("target_path")
    fn_name = bundle.get("target_function")
    if path in bundle.get("protected_files", []) or dict(path=path, function=fn_name) not in inv["candidates"]:
        raise ValueError("patch bundle target is protected or ineligible")

    scope = repo.analyze_scope(snapshot_root)
    if (bundle.get("target") != f"{path}:{fn_name}" or bundle["target"] not in scope["admissible_targets"]
            or bundle.get("protected_files") != scope["protected_files"]
            or bundle.get("editable_scope") != scope["editable_scope"]):
        raise ValueError("patch scope mismatch")
    if bundle["origin"] == "rule":
        from evolab import repo_optimization
        if replacement != repo_optimization.propose(snapshot_root):
            raise ValueError("replacement differs from rule output")
    if sha256(replacement).hexdigest() != bundle.get("replacement_sha256"):
        raise ValueError("replacement.txt sha256 mismatch")

    _, recomputed_diff, recomputed_patch = _replace(members[path], path, fn_name, replacement)
    if stored_patch != recomputed_patch or digest(recomputed_diff) != digest(bundle.get("diff")):
        raise ValueError("patch.diff differs from recomputed single-function change")
    if digest(_diff_stats(recomputed_patch)) != digest(bundle.get("change_stats")):
        raise ValueError("patch change_stats mismatch")
    rollback = {k: recomputed_diff[k] for k in ("before", "after", "restored")}
    if (digest(bundle.get("rollback")) != digest(dict(rollback, reversible=True))
            or recomputed_diff["before"] != recomputed_diff["restored"]):
        raise ValueError("patch rollback verification failed")
    return bundle, stored_patch, replacement


def configure_patch(actions):
    p = actions.add_parser("patch", allow_abbrev=False, help="generate or verify a constrained single-function repo diff")
    p.add_argument("snapshot", type=Path)
    p.add_argument("--plan", type=Path, help="EV-07 optimization plan directory")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--rule", action="store_true", help="generate deterministic offline rule patch")
    src.add_argument("--candidate", type=Path, help="manual single-function replacement file")
    src.add_argument("--replay", type=Path, help="offline candidate replay JSON")
    src.add_argument("--verify", type=Path, help="verify an exported patch bundle directory")
    p.add_argument("--reason", help="rationale for manual or replay patch")
    p.add_argument("--target", help="optional target path:function (must be admitted by plan)")
    p.add_argument("--out", type=Path, help="new output directory outside snapshot")


def execute_patch(args):
    import json

    if args.verify is not None:
        bundle, _, _ = verify_patch_bundle(args.verify, args.snapshot)
        print(json.dumps(bundle, ensure_ascii=False, indent=2))
        return 0
    if args.plan is None or args.out is None:
        raise ValueError("repo patch requires --plan and --out")

    if args.rule:
        bundle, patch_text, repl = build_constrained_patch(
            args.snapshot, args.plan, origin="rule", reason=args.reason, target_override=args.target,
        )
    elif args.candidate is not None:
        if not args.candidate.is_file():
            raise ValueError("missing candidate file")
        bundle, patch_text, repl = build_constrained_patch(
            args.snapshot, args.plan, origin="manual",
            replacement=args.candidate.read_bytes(), reason=args.reason, target_override=args.target,
        )
    else:
        from evolab import repo_profile
        plan = repo_profile.verify_plan(args.plan, args.snapshot)
        target = args.target or plan.get("recommended_target")
        if not target:
            raise ValueError("optimization plan has no admitted target")
        repl, rec_sha = load_replay_replacement(args.replay, target)
        bundle, patch_text, repl = build_constrained_patch(
            args.snapshot, args.plan, origin="replay",
            replacement=repl, reason=args.reason, target_override=args.target, recording_sha256=rec_sha,
        )

    save_patch_bundle(bundle, patch_text, repl, args.out, args.snapshot)
    print(json.dumps(bundle, ensure_ascii=False, indent=2))
    return 0

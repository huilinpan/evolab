"""EV-09: Isolated repository test, differential oracle, mutation, and scope verification.

Never executes snapshot or candidate code on the host. Stops cleanly with
`inconclusive` / `runner_unavailable` if Docker is unavailable, rejects out-of-scope
changes, input mutations, all-zero outputs, duplicate-query bugs, and test regressions.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from evolab import repo_isolation, repo_patch, repo_profile, repository
from evolab.contracts import digest
from evolab.evidence import read_json, write_once
from evolab.runner import docker

VERIFY_SCHEMA = "repo-verify-v1"

MUTATING_METHODS = {"append", "clear", "extend", "insert", "pop", "remove", "reverse", "sort"}

_VERIFY_WORKER = r"""
import contextlib, importlib, json, os, sys, tempfile, unittest
from pathlib import Path

def check_tests(project, sink):
    cases = []
    for name in project["tests"]:
        suite = unittest.defaultTestLoader.loadTestsFromName(name)
        succeeded = []
        class RecordingResult(unittest.TextTestResult):
            def addSuccess(self, test):
                super().addSuccess(test)
                succeeded.append(test.id())
        runner = unittest.TextTestRunner(stream=sink, resultclass=RecordingResult)
        result = runner.run(suite)
        passed = (result.wasSuccessful() and not result.skipped and not result.expectedFailures
                  and not result.unexpectedSuccesses and result.testsRun > 0)
        cases.append(dict(module=name, tests=result.testsRun, passed=passed, succeeded=sorted(succeeded)))
    return cases

def evaluate(job, folder, sink):
    project = job["project"]
    for name, text in project["modules"].items():
        if not name.isidentifier():
            raise ValueError("module")
        path = folder / (name + ".py")
        with path.open("x", encoding="utf8", newline="") as file:
            file.write(text)
        path.chmod(0o400)
    folder.chmod(0o500)
    sys.path.insert(0, str(folder))
    action = job["action"]
    if action == "tests":
        return {"status": "ok", "value": check_tests(project, sink)}
    if action == "contract":
        module, name = job["target"]
        fn = getattr(importlib.import_module(module), name)
        rows, previous = [], []
        for idx, (a, b) in enumerate(job["cases"]):
            previous.append((idx, a, b, a.copy(), b.copy()))
            value = fn(a, b)
            if type(value) is not list or len(value) > 4096 or any(type(v) is not int for v in value):
                return {"status": "invalid_type", "case_index": idx, "detail": "expected list[int]"}
            rows.append(value.copy())
            for p_idx, x, y, sx, sy in previous:
                if x != sx or y != sy or any(type(v) is not int for v in x + y):
                    return {"status": "input_mutated", "case_index": p_idx, "detail": "input list modified in place"}
        return {"status": "ok", "value": rows}
    if action == "workload":
        module, name = project["workload"]
        workload = getattr(importlib.import_module(module), name)
        if job.get("memory"):
            import tracemalloc
            tracemalloc.start()
            value = workload()
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            return {"status": "ok", "value": value, "peak": peak}
        return {"status": "ok", "value": workload()}
    return {"status": "error", "error": "unknown_action"}

def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
            and sys.platform == "linux" and os.getuid() == 65534):
        raise SystemExit(2)
    job = json.loads(sys.stdin.buffer.read(4194305))
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, open(os.devnull, "w") as sink:
            folder = Path(tmp)
            try:
                with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                    answer = evaluate(job, folder, sink)
            finally:
                folder.chmod(0o700)
        data = json.dumps(answer, allow_nan=False)
    except BaseException as exc:
        data = json.dumps({"status": "error", "error": type(exc).__name__})
    print(data)

if __name__ == "__main__":
    main()
"""

REASON_LABELS = {
    "out_of_scope_change": "候选试图修改受保护文件或未准入函数，已在静态边界拦截并拒绝。",
    "input_mutated": "候选存在原地修改输入列表（如 sort/pop/下标写入）行为，已拒绝。",
    "static_rejected": "候选未通过静态语法或允许操作检查，已拒绝。",
    "oracle_mismatch": "候选在隔离差分与独立判据用例上返回错误结果，已拒绝。",
    "invalid_type": "候选返回值类型非法（非严格整数列表），已拒绝。",
    "tests_failed": "候选未通过仓库原始单元测试，或测试清单发生变化，已拒绝。",
    "workload_mismatch": "候选导致入口函数返回值偏离独立预期，已拒绝。",
    "baseline_failed": "原版基线未通过隔离验证，无法建立对照，记为无法判定。",
    "worker_error": "隔离容器运行发生异常或协议错误，已拒绝。",
    "runner_unavailable": "本机 Docker 隔离环境不可用，已停止且未在宿主机执行候选。",
    "cleanup_unverified": "容器清理状态未确认，已立即停止后续阶段。",
}


def _detect_static_input_mutation(source: str) -> bool:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        return False
    fn = tree.body[0]
    param_names = {a.arg for a in fn.args.args}
    for node in ast.walk(fn):
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if isinstance(node.value, ast.Name) and node.value.id in param_names:
                return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id in param_names:
                if node.func.attr in MUTATING_METHODS:
                    return True
    return False


def _classify_mismatch(items: list[int], queries: list[int], expected: list[int], actual: list[int]) -> str:
    if actual and all(v == 0 for v in actual) and any(v != 0 for v in expected):
        return "all_zero"
    if (
        len(actual) == len(expected)
        and any(v > 1 for v in expected)
        and all(a == (1 if e > 0 else 0) for a, e in zip(actual, expected))
    ):
        return "duplicate_query_mismatch"
    if len(actual) != len(expected) and len(set(queries)) == len(actual):
        return "duplicate_query_mismatch"
    return "wrong_answer"


def verify_candidate_change(
    root: Path,
    plan_dir: Path,
    target: str,
    replacement: bytes,
) -> dict:
    """Pre-flight boundary & mutation verification for a raw candidate change before Docker."""
    inv, members = repository._snapshot(root)
    plan = repo_profile.verify_plan(plan_dir, root)
    path, _, fn_name = target.partition(":")

    base_record = {
        "schema": VERIFY_SCHEMA,
        "snapshot_sha256": inv["manifest_sha256"],
        "patch_sha256": None,
        "target": target,
        "executed": False,
        "host_fallback_executed": False,
        "cleanup_verified": None,
        "snapshot_unchanged": True,
        "phases": [],
        "counterexample": None,
        "container_receipts": [],
        "verify_command": "python -m evolab repo verify <snapshot> --verify <verify_dir>",
    }

    if path in plan["scope"]["protected_files"] or target not in plan.get("admitted_targets", []):
        return {**base_record, "status": "rejected", "reason": "out_of_scope_change"}

    try:
        text = replacement.decode("utf-8")
    except UnicodeDecodeError:
        return {**base_record, "status": "rejected", "reason": "static_rejected"}

    if _detect_static_input_mutation(text):
        return {**base_record, "status": "rejected", "reason": "input_mutated"}

    try:
        repo_patch._replace(members[path], path, fn_name, replacement)
    except ValueError:
        return {**base_record, "status": "rejected", "reason": "static_rejected"}

    return {**base_record, "status": "static_passed", "reason": None}


PHASES = (("baseline", "tests"), ("baseline", "contract"), ("trial", "contract"),
          ("trial", "tests"), ("trial", "workload"))


def tests_passed(rows, modules):
    if not isinstance(rows, list) or not modules or len(rows) != len(modules):
        return False
    for row, module in zip(rows, modules):
        if not isinstance(row, dict) or row.get("module") != module or row.get("passed") is not True:
            return False
        count, names = row.get("tests"), row.get("succeeded")
        if (type(count) is not int or count <= 0 or not isinstance(names, list) or len(names) != count
                or not all(isinstance(n, str) and n.startswith(module + ".") for n in names)
                or len(set(names)) != count):
            return False
    return True


def check_verified(rec):
    phases, receipts = rec.get("phases"), rec.get("container_receipts")
    if (rec.get("executed") is not True or rec.get("cleanup_verified") is not True
            or rec.get("snapshot_unchanged") is not True or rec.get("host_fallback_executed") is not False
            or rec.get("reason") is not None or rec.get("counterexample") is not None
            or not isinstance(phases, list) or not isinstance(receipts, list)
            or len(phases) != len(PHASES) or len(receipts) != len(PHASES)):
        raise ValueError("incomplete verified bundle")
    names = set()
    for (side, action), ph, receipt in zip(PHASES, phases, receipts):
        if (not isinstance(ph, dict) or not isinstance(receipt, dict) or ph.get("passed") is not True
                or ph.get("reason") is not None or receipt.get("transport") != "ok"
                or type(receipt.get("returncode")) is not int or receipt["returncode"] != 0
                or receipt.get("cleanup_verified") is not True
                or any((r.get("side"), r.get("action")) != (side, action) for r in (ph, receipt))):
            raise ValueError("incorrect phase or cleanup receipt")
        name = receipt.get("container")
        if not isinstance(name, str) or not name or name in names:
            raise ValueError("missing or reused container name")
        names.add(name)


def run_verification(root: Path, patch_dir: Path) -> dict:
    """Run EV-09 isolated verification for an EV-08 constrained patch bundle."""
    bundle, _, replacement = repo_patch.verify_patch_bundle(patch_dir, root)
    inv_before, members_before = repository._snapshot(root)
    path = bundle["target_path"]
    fn_name = bundle["target_function"]

    if _detect_static_input_mutation(replacement.decode("utf-8")):
        return {
            "schema": VERIFY_SCHEMA,
            "snapshot_sha256": inv_before["manifest_sha256"],
            "patch_sha256": digest(bundle),
            "target": bundle["target"],
            "status": "rejected",
            "reason": "input_mutated",
            "executed": False,
            "host_fallback_executed": False,
            "cleanup_verified": None,
            "snapshot_unchanged": True,
            "phases": [],
            "counterexample": {"failure_kind": "input_mutated", "detail": "static input mutation detected"},
            "container_receipts": [],
            "verify_command": "python -m evolab repo verify <snapshot> --verify <verify_dir>",
        }

    baseline_proj = repo_patch._modules(inv_before, members_before)
    updated, _, _ = repo_patch._replace(members_before[path], path, fn_name, replacement)
    trial_proj = repo_patch._modules(inv_before, dict(members_before, **{path: updated}))

    cases = repo_isolation.cases()
    oracle = repo_isolation._oracle(cases)
    projects = {"baseline": baseline_proj, "trial": trial_proj}
    target_pair = [path[:-3], fn_name]

    record = {
        "schema": VERIFY_SCHEMA,
        "snapshot_sha256": inv_before["manifest_sha256"],
        "patch_sha256": digest(bundle),
        "target": bundle["target"],
        "status": "inconclusive",
        "reason": None,
        "executed": False,
        "host_fallback_executed": False,
        "cleanup_verified": None,
        "snapshot_unchanged": True,
        "phases": [],
        "counterexample": None,
        "container_receipts": [],
        "verify_command": "python -m evolab repo verify <snapshot> --verify <verify_dir>",
    }

    probe = docker.DockerRunner().doctor()
    if probe.get("status") != "ready":
        record["status"] = "inconclusive"
        record["reason"] = "runner_unavailable"
        return record

    record["executed"] = True
    baseline_tests = None
    baseline_outputs = None
    all_cleaned = True

    for side, action in PHASES:
        job = {"side": side, "action": action, "project": projects[side]}
        if action == "contract":
            job["target"] = target_pair
            job["cases"] = cases
        wire = json.dumps(job, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        res = docker._container(_VERIFY_WORKER, wire)
        receipt = {
            "side": side,
            "action": action,
            "container": res.container,
            "transport": res.status,
            "returncode": res.returncode,
            "cleanup_verified": res.cleanup_verified,
        }
        record["container_receipts"].append(receipt)
        if not res.cleanup_verified:
            all_cleaned = False
            record["cleanup_verified"] = False
            record["phases"].append({"side": side, "action": action, "passed": False, "reason": "cleanup_unverified"})
            record["status"] = "inconclusive"
            record["reason"] = "cleanup_unverified"
            return record

        if res.status != "ok":
            reason = "runner_unavailable" if res.status == "runner_unavailable" else "worker_error"
            record["cleanup_verified"] = all_cleaned
            record["phases"].append({"side": side, "action": action, "passed": False, "reason": reason})
            record["status"] = "inconclusive"
            record["reason"] = reason
            return record

        try:
            reply = json.loads(res.stdout)
            if not isinstance(reply, dict):
                raise ValueError("invalid reply")
        except ValueError:
            record["cleanup_verified"] = all_cleaned
            record["phases"].append({"side": side, "action": action, "passed": False, "reason": "worker_error"})
            record["status"] = "rejected"
            record["reason"] = "worker_error"
            return record

        r_status = reply.get("status")
        if r_status == "input_mutated":
            idx = reply.get("case_index", 0)
            items_c, queries_c = cases[idx] if isinstance(idx, int) and 0 <= idx < len(cases) else ([], [])
            record["counterexample"] = {
                "case_index": idx,
                "items": items_c[:64],
                "queries": queries_c[:64],
                "failure_kind": "input_mutated",
                "detail": str(reply.get("detail", "input modified in place"))[:160],
            }
            record["phases"].append({"side": side, "action": action, "passed": False, "reason": "input_mutated"})
            record["cleanup_verified"] = all_cleaned
            record["status"] = "inconclusive" if side == "baseline" else "rejected"
            record["reason"] = "baseline_failed" if side == "baseline" else "input_mutated"
            return record

        if r_status == "invalid_type":
            idx = reply.get("case_index", 0)
            record["counterexample"] = {"case_index": idx, "failure_kind": "invalid_type"}
            record["phases"].append({"side": side, "action": action, "passed": False, "reason": "invalid_type"})
            record["cleanup_verified"] = all_cleaned
            record["status"] = "inconclusive" if side == "baseline" else "rejected"
            record["reason"] = "baseline_failed" if side == "baseline" else "invalid_type"
            return record

        if r_status != "ok":
            record["phases"].append({"side": side, "action": action, "passed": False, "reason": "worker_error"})
            record["cleanup_verified"] = all_cleaned
            record["status"] = "inconclusive" if side == "baseline" else "rejected"
            record["reason"] = "baseline_failed" if side == "baseline" else "worker_error"
            return record

        value = reply.get("value")
        if action == "tests":
            ok = tests_passed(value, projects[side]["tests"])
            if side == "baseline":
                if not ok:
                    record["phases"].append({"side": side, "action": action, "passed": False, "reason": "baseline_failed"})
                    record["cleanup_verified"] = all_cleaned
                    record["status"] = "inconclusive"
                    record["reason"] = "baseline_failed"
                    return record
                baseline_tests = value
            else:
                if not ok or digest(value) != digest(baseline_tests):
                    record["phases"].append({"side": side, "action": action, "passed": False, "reason": "tests_failed"})
                    record["cleanup_verified"] = all_cleaned
                    record["status"] = "rejected"
                    record["reason"] = "tests_failed"
                    return record
            record["phases"].append({"side": side, "action": action, "passed": True, "reason": None})

        elif action == "contract":
            expected_rows = oracle["outputs"] if side == "baseline" else baseline_outputs
            if not isinstance(value, list) or len(value) != len(expected_rows):
                record["phases"].append({"side": side, "action": action, "passed": False, "reason": "oracle_mismatch"})
                record["cleanup_verified"] = all_cleaned
                record["status"] = "inconclusive" if side == "baseline" else "rejected"
                record["reason"] = "baseline_failed" if side == "baseline" else "oracle_mismatch"
                return record
            mismatch = None
            for idx, (got, exp) in enumerate(zip(value, expected_rows, strict=True)):
                if digest(got) != digest(exp):
                    items_c, queries_c = cases[idx]
                    kind = _classify_mismatch(items_c, queries_c, exp, got if isinstance(got, list) else [])
                    mismatch = {
                        "case_index": idx,
                        "items": items_c[:64],
                        "queries": queries_c[:64],
                        "expected": exp[:64],
                        "actual": got[:64] if isinstance(got, list) else None,
                        "failure_kind": kind,
                    }
                    break
            if mismatch is not None:
                record["counterexample"] = mismatch
                record["phases"].append({"side": side, "action": action, "passed": False, "reason": "oracle_mismatch"})
                record["cleanup_verified"] = all_cleaned
                record["status"] = "inconclusive" if side == "baseline" else "rejected"
                record["reason"] = "baseline_failed" if side == "baseline" else "oracle_mismatch"
                return record
            if side == "baseline":
                baseline_outputs = value
            record["phases"].append({"side": side, "action": action, "passed": True, "reason": None})

        elif action == "workload":
            if digest(value) != digest(oracle["workload"]):
                record["counterexample"] = {
                    "failure_kind": "workload_mismatch",
                    "expected": oracle["workload"],
                    "actual": value if type(value) is int else None,
                }
                record["phases"].append({"side": side, "action": action, "passed": False, "reason": "workload_mismatch"})
                record["cleanup_verified"] = all_cleaned
                record["status"] = "rejected"
                record["reason"] = "workload_mismatch"
                return record
            record["phases"].append({"side": side, "action": action, "passed": True, "reason": None})

    inv_after, members_after = repository._snapshot(root)
    record["snapshot_unchanged"] = (inv_after == inv_before and members_after == members_before)
    record["cleanup_verified"] = all_cleaned
    record["status"] = "verified" if record["snapshot_unchanged"] else "inconclusive"
    record["reason"] = None if record["snapshot_unchanged"] else "snapshot_changed"
    return record


def render_verify_md(record: dict) -> str:
    lines = [
        "# EvoLab · 仓库补丁隔离测试与复验报告",
        "",
        f"**结论：`{record['status']}`" + (f"（原因：`{record['reason']}`）**" if record.get("reason") else "**"),
        "",
        REASON_LABELS.get(record["reason"], "全部隔离测试、差分判据、输入不可变与入口结果均通过复验。") if record.get("reason") else "全部隔离测试、差分判据、输入不可变与入口结果均通过复验。",
        "",
        f"- 目标：`{record['target']}` · 快照摘要：`{record['snapshot_sha256'][:16]}`",
        f"- 容器执行：`{record['executed']}` · 宿主机回退：`{record['host_fallback_executed']}` · 清理确认：`{record['cleanup_verified']}` · 原快照未改动：`{record['snapshot_unchanged']}`",
        "",
        "## 隔离验证阶段",
        "",
        "| 阶段 | 版本 | 通过 | 说明 |",
        "| --- | --- | --- | --- |",
    ]
    for ph in record["phases"]:
        lines.append(f"| `{ph['action']}` | `{ph['side']}` | {'是' if ph['passed'] else '否'} | `{ph['reason'] or 'ok'}` |")
    if not record["phases"]:
        lines.append("| （未启动容器阶段） | — | — | 见上方原因 |")

    if record.get("counterexample"):
        ce = record["counterexample"]
        lines.extend([
            "",
            "## 最小公开反例",
            "",
            f"- 失败类别：`{ce.get('failure_kind')}` · 用例索引：`{ce.get('case_index')}`",
            f"- 预期：`{ce.get('expected')}` · 实测：`{ce.get('actual')}`",
        ])
    return "\n".join(lines) + "\n"


def save_verification(record: dict, out_dir: Path, snapshot_root: Path | None = None) -> Path:
    out = out_dir.absolute()
    for part in (*out.parents, out):
        repository._check_path(part)
    if snapshot_root is not None and out.resolve().is_relative_to(snapshot_root.resolve()):
        raise ValueError("output must be outside snapshot")
    if out.exists():
        raise ValueError("output directory already exists")
    out.mkdir(parents=True, exist_ok=False)
    write_once(out / "verify.json", record)
    (out / "checksum.txt").write_text(digest(record) + "\n", encoding="ascii", newline="\n")
    (out / "report.md").write_text(render_verify_md(record), encoding="utf-8", newline="\n")
    return out


def verify_verification_bundle(verify_dir: Path, snapshot_root: Path) -> dict:
    v_file = verify_dir / "verify.json"
    c_file = verify_dir / "checksum.txt"
    if not (v_file.is_file() and c_file.is_file()):
        raise ValueError("missing verification bundle files")
    rec = read_json(v_file)
    if digest(rec) != c_file.read_text(encoding="ascii").strip():
        raise ValueError("verification bundle checksum mismatch")
    if not isinstance(rec, dict) or rec.get("schema") != VERIFY_SCHEMA:
        raise ValueError("invalid verification bundle schema")
    if rec.get("host_fallback_executed") is not False:
        raise ValueError("verification bundle violates isolation invariant")
    inv = repository.inspect(snapshot_root)
    if rec.get("snapshot_sha256") != inv["manifest_sha256"]:
        raise ValueError("verification bundle belongs to another snapshot")
    if not re.fullmatch(r"[0-9a-f]{64}", str(rec.get("patch_sha256"))):
        raise ValueError("missing patch binding")
    if rec.get("status") not in ("verified", "rejected", "inconclusive"):
        raise ValueError("invalid verification status")
    if rec["status"] == "verified":
        check_verified(rec)
    return rec


def configure(actions):
    p = actions.add_parser("verify", allow_abbrev=False, help="isolated repository tests, contract, and mutation verification")
    p.add_argument("snapshot", type=Path)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--patch", type=Path, help="EV-08 patch bundle directory")
    mode.add_argument("--verify", dest="verify_dir", type=Path, help="verify an exported verification directory")
    p.add_argument("--out", type=Path, help="new output directory outside snapshot")


def execute(args):
    if args.verify_dir is not None:
        rec = verify_verification_bundle(args.verify_dir, args.snapshot)
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return 0
    rec = run_verification(args.snapshot, args.patch)
    if args.out is not None:
        save_verification(rec, args.out, args.snapshot)
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    if rec["status"] == "verified":
        return 0
    if rec["status"] == "rejected":
        return 1
    return 2

"""EV-G07: Add a testable pure feature to a pinned orders repository copy.

Inspects real orders repository fields (product item IDs only; no refund/status fields),
locks editable scope and protected files, verifies baseline passes legacy tests and fails
the new feature check (red -> green), enforces legacy behavior regression + new feature
contract inside isolated Docker containers, and exports a minimal reversible diff.
"""
from __future__ import annotations

import ast
from collections import Counter
from difflib import unified_diff
from hashlib import sha256
import json
from pathlib import Path
import random

from evolab import repo_isolation, repo_patch, repo_verify, repository
from evolab.contracts import digest
from evolab.repo_verify import tests_passed
from evolab.evidence import read_json, write_once
from evolab.runner import docker

FEATURE_SCHEMA = "repo-feature-v1"
FEATURE_ID = "orders_top_items_v1"
TARGET_FILE = "inventory_counts.py"
TARGET_FUNCTION = "top_ordered_items"
ALLOWED_ORIGINS = ("rule", "manual", "replay")

_FEATURE_BUILTINS = {
    "abs", "dict", "enumerate", "int", "len", "list", "max", "min",
    "range", "reversed", "set", "sorted", "sum", "tuple", "zip",
}
_FEATURE_METHODS = {"get", "items", "keys", "values", "sort", "append", "copy"}
_MUTATING_METHODS = {"append", "clear", "extend", "insert", "pop", "remove", "reverse", "sort"}

_FEATURE_WORKER = r"""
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
    if action == "legacy_tests":
        return {"status": "ok", "value": check_tests(project, sink)}
    if action == "legacy_behavior":
        mod = importlib.import_module("inventory_counts")
        count_fn = getattr(mod, "count_orders")
        rows = []
        for a, b in job["legacy_cases"]:
            sa, sb = a.copy(), b.copy()
            val = count_fn(a, b)
            if type(val) is not list or any(type(v) is not int for v in val) or a != sa or b != sb:
                return {"status": "error", "error": "legacy_contract_broken"}
            rows.append(val)
        w_mod, w_fn = project["workload"]
        w_val = getattr(importlib.import_module(w_mod), w_fn)()
        return {"status": "ok", "value": {"contract": rows, "workload": w_val}}
    if action == "new_feature":
        mod = importlib.import_module("inventory_counts")
        fn = getattr(mod, job["function"], None)
        if not callable(fn):
            return {"status": "missing_feature", "detail": f"AttributeError: {job['function']}"}
        rows = []
        for idx, case in enumerate(job["cases"]):
            items = list(case["items"])
            snap = items.copy()
            val = fn(items, case["k"])
            if type(val) is not list or len(val) > 4096 or any(type(v) is not int for v in val):
                return {"status": "invalid_type", "case_index": idx, "detail": "expected list[int]"}
            if items != snap or any(type(x) is not int for x in items):
                return {"status": "input_mutated", "case_index": idx, "detail": "items modified in place"}
            rows.append(val.copy())
        return {"status": "ok", "value": rows}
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


def feature_contract(root: Path) -> dict:
    """Inspect orders snapshot fields and freeze the pure feature addition contract."""
    inv, _ = repository._snapshot(root)
    if inv["manifest_sha256"] != repo_isolation.MANIFEST_SHA256:
        raise ValueError("EV-G07 feature contract currently supports only the pinned orders snapshot")
    protected = [r["path"] for r in inv["files"] if r["role"] != "source"] + [repository.MANIFEST]
    return {
        "feature_id": FEATURE_ID,
        "snapshot_sha256": inv["manifest_sha256"],
        "uses_refund_or_status": False,
        "data_basis": "inventory_counts.py 仅包含整数商品编号列表 items: list[int]，无退款或订单状态字段，按商品下单次数降序、同次数按编号升序取前 k 项。",
        "target_file": TARGET_FILE,
        "function": TARGET_FUNCTION,
        "signature": "def top_ordered_items(items: list[int], k: int) -> list[int]:",
        "allowed_files": [TARGET_FILE],
        "protected_files": protected,
        "preserve_existing_functions": ["count_orders", "append_log"],
    }


def rule_feature_source() -> str:
    """Deterministic offline pure implementation for top_ordered_items."""
    return (
        "def top_ordered_items(items: list[int], k: int) -> list[int]:\n"
        "    if k <= 0 or not items:\n"
        "        return []\n"
        "    counts = {}\n"
        "    for item in items:\n"
        "        counts[item] = counts[item] + 1 if item in counts else 1\n"
        "    pairs = [(-count, item) for item, count in counts.items()]\n"
        "    pairs.sort()\n"
        "    return [item for _, item in pairs[:k]]\n"
    )


def _reference_top_items(items: list[int], k: int) -> list[int]:
    if k <= 0 or not items:
        return []
    counts = Counter(items)
    ranked = sorted(counts, key=lambda x: (-counts[x], x))
    return ranked[:k]


def feature_cases() -> dict:
    """Controller-owned public, metamorphic property, and holdout test suites."""
    public_raw = [
        ("P1-basic", [5, 2, 5, 3, 2, 5], 2),
        ("P2-tie-asc", [8, 2, 5, 2, 8, 5], 2),
        ("P3-k-zero", [1, 1, 2], 0),
        ("P4-k-neg", [1, 1, 2], -3),
        ("P5-empty", [], 3),
        ("P6-k-exceeds", [9, 4, 9], 10),
        ("P7-neg-large", [-5, 2**50, -5, 0, 2**50, 2**50], 2),
        ("P8-orders-dist", [i % 300 for i in range(4096)], 5),
    ]
    public = [
        {"id": cid, "items": items, "k": k, "expected": _reference_top_items(items, k)}
        for cid, items, k in public_raw
    ]
    properties = []
    for cid, items, k in public_raw[:6]:
        shuffled = list(items)
        random.Random("evg07-shuf-" + cid).shuffle(shuffled)
        doubled = list(items) + list(items)
        properties.append({"id": f"{cid}-shuffle", "items": shuffled, "k": k, "expected": _reference_top_items(shuffled, k)})
        properties.append({"id": f"{cid}-doubled", "items": doubled, "k": k, "expected": _reference_top_items(doubled, k)})

    rng = random.Random(20261227)
    holdout = []
    for i in range(32):
        n = rng.randrange(0, 80)
        span = rng.choice((1, 4, 12, 50))
        items = [rng.randrange(-span, span + 1) for _ in range(n)]
        k = rng.choice((-1, 0, 1, 2, 5, 20))
        holdout.append({"id": f"H-{i:02d}", "items": items, "k": k, "expected": _reference_top_items(items, k)})

    return {"public": public, "properties": properties, "holdout": holdout}


def _check_addition_ast(source: str) -> ast.FunctionDef:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(f"invalid feature syntax: {exc.msg}") from exc
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise ValueError("feature addition must contain exactly one top-level function")
    fn = tree.body[0]
    if fn.name != TARGET_FUNCTION or fn.decorator_list or fn.type_params:
        raise ValueError("unexpected feature function name or decorator")
    args = fn.args
    if args.vararg or args.kwarg or args.kwonlyargs or args.defaults or args.posonlyargs or len(args.args) != 2:
        raise ValueError("feature signature must be (items: list[int], k: int) -> list[int]")
    a0, a1 = args.args
    if a0.arg != "items" or a1.arg != "k":
        raise ValueError("feature parameter names must be (items, k)")
    if a0.annotation is not None and ast.unparse(a0.annotation) != "list[int]":
        raise ValueError("invalid items annotation")
    if a1.annotation is not None and ast.unparse(a1.annotation) != "int":
        raise ValueError("invalid k annotation")
    if fn.returns is not None and ast.unparse(fn.returns) != "list[int]":
        raise ValueError("invalid return annotation")

    for node in ast.walk(fn):
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.With, ast.AsyncWith,
                             ast.AsyncFunctionDef, ast.Yield, ast.YieldFrom, ast.Await, ast.ClassDef,
                             ast.Delete, ast.Raise)) or (isinstance(node, ast.FunctionDef) and node is not fn):
            raise ValueError("unsupported operation in feature function")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise ValueError("dunder access forbidden in feature function")
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if isinstance(node.value, ast.Name) and node.value.id == "items":
                raise ValueError("input_mutated: cannot mutate items parameter")
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "items" and node.attr in _MUTATING_METHODS:
                raise ValueError("input_mutated: cannot mutate items parameter")
            if node.attr not in _FEATURE_METHODS:
                raise ValueError(f"unsupported method in feature function: {node.attr}")
        if isinstance(node, ast.Call) and not (
            isinstance(node.func, ast.Attribute)
            or (isinstance(node.func, ast.Name) and node.func.id in _FEATURE_BUILTINS)
        ):
            raise ValueError("unsupported call in feature function")
    compile(source, TARGET_FILE, "exec", dont_inherit=True, optimize=0)
    return fn


def _append_feature(original: bytes, addition_bytes: bytes) -> tuple[bytes, dict, str]:
    if not addition_bytes or len(addition_bytes) > 12_000 or b"\x00" in addition_bytes:
        raise ValueError("invalid feature addition size or encoding")
    old_text = original.decode("utf-8")
    add_text = addition_bytes.decode("utf-8").replace("\r\n", "\n").strip("\n") + "\n"
    _check_addition_ast(add_text)

    base_tree = ast.parse(old_text)
    if any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == TARGET_FUNCTION for n in base_tree.body):
        raise ValueError("feature function already exists in baseline")

    prefix = old_text.rstrip("\n")
    sep = "\n\n\n" if prefix else ""
    updated_text = prefix + sep + add_text
    updated = updated_text.encode("utf-8")
    if len(updated) > repository.MAX_BYTES:
        raise ValueError("updated module exceeds size limit")

    # Verify every pre-existing AST node is completely unchanged!
    new_tree = ast.parse(updated_text)
    if len(new_tree.body) != len(base_tree.body) + 1:
        raise ValueError("feature addition changed top-level structure unexpectedly")
    for old_node, new_node in zip(base_tree.body, new_tree.body[:-1], strict=True):
        if ast.dump(old_node) != ast.dump(new_node):
            raise ValueError("existing_behavior_modified: pre-existing function was altered")
    compile(updated, TARGET_FILE, "exec", dont_inherit=True, optimize=0)

    # Byte-exact rollback proof
    restored = updated[: len(original)] if updated.startswith(original) else (prefix + ("\n" if old_text.endswith("\n") else "")).encode("utf-8")
    if restored != original:
        raise ValueError("feature rollback mismatch")

    diff_lines = unified_diff(
        old_text.splitlines(True), updated_text.splitlines(True),
        "a/" + TARGET_FILE, "b/" + TARGET_FILE,
    )
    patch_text = "".join(ln if ln.endswith("\n") else ln + "\n\\ No newline at end of file\n" for ln in diff_lines)
    added_lines = sum(1 for ln in patch_text.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
    removed_lines = sum(1 for ln in patch_text.splitlines() if ln.startswith("-") and not ln.startswith("---"))
    meta = {
        "path": TARGET_FILE,
        "function": TARGET_FUNCTION,
        "before": sha256(original).hexdigest(),
        "after": sha256(updated).hexdigest(),
        "restored": sha256(restored).hexdigest(),
        "reversible": restored == original,
        "unified_sha256": sha256(patch_text.encode("utf-8")).hexdigest(),
        "change_stats": {
            "changed_files": 1,
            "added_functions": 1,
            "modified_existing_functions": 0,
            "added_lines": added_lines,
            "removed_lines": removed_lines,
            "diff_bytes": len(patch_text.encode("utf-8")),
        },
    }
    return updated, meta, patch_text


def run_feature(
    root: Path,
    *,
    origin: str,
    addition_bytes: bytes | None = None,
    reason: str | None = None,
    target_file: str | None = None,
    recording_sha256: str | None = None,
) -> tuple[dict, str, bytes]:
    """Build minimal feature addition diff and verify red -> green + legacy preservation inside Docker."""
    if origin not in ALLOWED_ORIGINS:
        raise ValueError(f"unsupported feature origin: {origin!r}")
    contract = feature_contract(root)
    if target_file is not None and target_file != TARGET_FILE:
        raise ValueError(f"out_of_scope_change: only {TARGET_FILE} is editable, not {target_file}")

    inv_before, members_before = repository._snapshot(root)
    if origin == "rule":
        addition = rule_feature_source().encode("utf-8")
        if addition_bytes is not None and addition_bytes != addition:
            raise ValueError("manual addition cannot be attributed to rule")
        reason_text = (reason or "离线规则：基于现有商品编号计数新增纯函数 top_ordered_items，不改旧函数与原测试。").strip()
    else:
        if addition_bytes is None:
            raise ValueError("addition bytes required for manual/replay feature")
        reason_text = (reason or "").strip()
        if not reason_text or len(reason_text) > 300:
            raise ValueError("non-empty rationale (<= 300 chars) required")
        if origin == "replay" and (type(recording_sha256) is not str or len(recording_sha256) != 64):
            raise ValueError("replay feature requires recording_sha256")
        addition = addition_bytes

    updated_bytes, diff_meta, patch_text = _append_feature(members_before[TARGET_FILE], addition)
    baseline_proj = repo_patch._modules(inv_before, members_before)
    trial_proj = repo_patch._modules(inv_before, dict(members_before, **{TARGET_FILE: updated_bytes}))

    cases_bundle = feature_cases()
    all_feat_cases = cases_bundle["public"] + cases_bundle["properties"] + cases_bundle["holdout"]
    public_and_prop_count = len(cases_bundle["public"]) + len(cases_bundle["properties"])
    legacy_cases = repo_isolation.cases()
    legacy_oracle = repo_isolation._oracle(legacy_cases)

    record = {
        "schema": FEATURE_SCHEMA,
        "contract": contract,
        "origin": origin,
        "reason": reason_text,
        "recording_sha256": recording_sha256,
        "addition_sha256": sha256(addition).hexdigest(),
        "diff": diff_meta,
        "rollback": {
            "before": diff_meta["before"],
            "after": diff_meta["after"],
            "restored": diff_meta["restored"],
            "reversible": diff_meta["reversible"],
        },
        "applied_to_source": False,
        "snapshot_unchanged": True,
        "executed": False,
        "host_fallback_executed": False,
        "cleanup_verified": None,
        "baseline_passed_legacy_tests": False,
        "baseline_failed_new_feature": False,
        "trial_passed_legacy": False,
        "trial_passed_new_feature": False,
        "phases": [],
        "counterexample": None,
        "status": "inconclusive",
        "reason_code": None,
        "verify_command": "python -m evolab repo feature <snapshot> --verify <feature_dir>",
    }

    probe = docker.DockerRunner().doctor()
    if probe.get("status") != "ready":
        record["status"] = "inconclusive"
        record["reason"] = "runner_unavailable"
        record["reason_code"] = "runner_unavailable"
        return record, patch_text, addition

    record["executed"] = True
    projects = {"baseline": baseline_proj, "trial": trial_proj}
    baseline_tests = None
    all_cleaned = True

    def _run_phase(side: str, action: str) -> tuple[dict | None, str | None]:
        nonlocal all_cleaned
        job = {"side": side, "action": action, "project": projects[side]}
        if action == "legacy_behavior":
            job["legacy_cases"] = legacy_cases
        elif action == "new_feature":
            job["function"] = TARGET_FUNCTION
            job["cases"] = [{"items": c["items"], "k": c["k"]} for c in all_feat_cases]
        wire = json.dumps(job, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        res = docker._container(_FEATURE_WORKER, wire)
        if not res.cleanup_verified:
            all_cleaned = False
            return None, "cleanup_unverified"
        if res.status != "ok":
            return None, "runner_unavailable" if res.status == "runner_unavailable" else "worker_error"
        try:
            reply = json.loads(res.stdout)
            return (reply, None) if isinstance(reply, dict) else (None, "worker_error")
        except ValueError:
            return None, "worker_error"

    # Phase 1: Baseline passes original tests
    rep1, err1 = _run_phase("baseline", "legacy_tests")
    if err1 or not rep1 or rep1.get("status") != "ok" or not tests_passed(rep1.get("value"), baseline_proj["tests"]):
        record["phases"].append({"side": "baseline", "action": "legacy_tests", "passed": False, "detail": err1 or "baseline_tests_failed"})
        record["cleanup_verified"] = all_cleaned
        record["status"] = "inconclusive"
        record["reason"] = err1 or "baseline_tests_failed"
        record["reason_code"] = record["reason"]
        return record, patch_text, addition
    baseline_tests = rep1["value"]
    record["baseline_passed_legacy_tests"] = True
    record["phases"].append({"side": "baseline", "action": "legacy_tests", "passed": True, "detail": "ok"})

    # Phase 2: Baseline MUST fail new feature (red before green, excluding env error)
    rep2, err2 = _run_phase("baseline", "new_feature")
    if err2 or not rep2 or rep2.get("status") != "missing_feature":
        record["phases"].append({"side": "baseline", "action": "new_feature", "passed": False, "detail": err2 or "baseline_did_not_fail_as_expected"})
        record["cleanup_verified"] = all_cleaned
        record["status"] = "inconclusive"
        record["reason"] = err2 or "baseline_unexpected_pass"
        record["reason_code"] = record["reason"]
        return record, patch_text, addition
    record["baseline_failed_new_feature"] = True
    record["phases"].append({"side": "baseline", "action": "new_feature", "passed": True, "detail": rep2.get("detail", "missing_feature")})

    # Phase 3: Trial passes original tests with identical inventory
    rep3, err3 = _run_phase("trial", "legacy_tests")
    if err3 or not rep3 or rep3.get("status") != "ok" or digest(rep3.get("value")) != digest(baseline_tests):
        record["phases"].append({"side": "trial", "action": "legacy_tests", "passed": False, "detail": err3 or "legacy_tests_failed"})
        record["cleanup_verified"] = all_cleaned
        record["status"] = "inconclusive" if err3 else "rejected"
        record["reason"] = err3 or "legacy_tests_failed"
        record["reason_code"] = record["reason"]
        return record, patch_text, addition
    record["phases"].append({"side": "trial", "action": "legacy_tests", "passed": True, "detail": "ok"})

    # Phase 4: Trial preserves legacy count_orders & render_report behavior
    rep4, err4 = _run_phase("trial", "legacy_behavior")
    val4 = rep4.get("value") if isinstance(rep4, dict) else None
    legacy_ok = (
        not err4
        and isinstance(rep4, dict)
        and rep4.get("status") == "ok"
        and isinstance(val4, dict)
        and digest(val4.get("contract")) == digest(legacy_oracle["outputs"])
        and digest(val4.get("workload")) == digest(legacy_oracle["workload"])
    )
    if not legacy_ok:
        record["phases"].append({"side": "trial", "action": "legacy_behavior", "passed": False, "detail": err4 or "legacy_behavior_regressed"})
        record["cleanup_verified"] = all_cleaned
        record["status"] = "inconclusive" if err4 else "rejected"
        record["reason"] = err4 or "legacy_behavior_regressed"
        record["reason_code"] = record["reason"]
        return record, patch_text, addition
    record["trial_passed_legacy"] = True
    record["phases"].append({"side": "trial", "action": "legacy_behavior", "passed": True, "detail": "ok"})

    # Phase 5: Trial passes new feature acceptance cases (public + properties + holdout)
    rep5, err5 = _run_phase("trial", "new_feature")
    if err5 or not rep5:
        record["phases"].append({"side": "trial", "action": "new_feature", "passed": False, "detail": err5 or "worker_error"})
        record["cleanup_verified"] = all_cleaned
        record["status"] = "inconclusive" if err5 else "rejected"
        record["reason"] = err5 or "worker_error"
        record["reason_code"] = record["reason"]
        return record, patch_text, addition

    if rep5.get("status") in ("input_mutated", "invalid_type"):
        idx = rep5.get("case_index", 0)
        ce = {"case_index": idx, "failure_kind": rep5["status"]}
        if isinstance(idx, int) and 0 <= idx < public_and_prop_count:
            ce["case_id"] = all_feat_cases[idx]["id"]
        else:
            ce["hidden_redacted"] = True
        record["counterexample"] = ce
        record["phases"].append({"side": "trial", "action": "new_feature", "passed": False, "detail": rep5["status"]})
        record["cleanup_verified"] = all_cleaned
        record["status"] = "rejected"
        record["reason"] = rep5["status"]
        record["reason_code"] = rep5["status"]
        return record, patch_text, addition

    vals5 = rep5.get("value")
    if rep5.get("status") != "ok" or not isinstance(vals5, list) or len(vals5) != len(all_feat_cases):
        record["phases"].append({"side": "trial", "action": "new_feature", "passed": False, "detail": "new_feature_failed"})
        record["cleanup_verified"] = all_cleaned
        record["status"] = "rejected"
        record["reason"] = "new_feature_failed"
        record["reason_code"] = "new_feature_failed"
        return record, patch_text, addition

    for idx, (got, case) in enumerate(zip(vals5, all_feat_cases, strict=True)):
        if digest(got) != digest(case["expected"]):
            if idx < public_and_prop_count:
                record["counterexample"] = {
                    "case_id": case["id"],
                    "case_index": idx,
                    "items": case["items"][:64],
                    "k": case["k"],
                    "expected": case["expected"],
                    "actual": got[:64] if isinstance(got, list) else None,
                    "failure_kind": "wrong_answer",
                }
            else:
                record["counterexample"] = {"failure_kind": "holdout_wrong_answer", "hidden_redacted": True}
            record["phases"].append({"side": "trial", "action": "new_feature", "passed": False, "detail": "new_feature_failed"})
            record["cleanup_verified"] = all_cleaned
            record["status"] = "rejected"
            record["reason"] = "new_feature_failed"
            record["reason_code"] = "new_feature_failed"
            return record, patch_text, addition

    inv_after, members_after = repository._snapshot(root)
    record["snapshot_unchanged"] = (inv_after == inv_before and members_after == members_before)
    record["trial_passed_new_feature"] = True
    record["phases"].append({"side": "trial", "action": "new_feature", "passed": True, "detail": f"passed {len(all_feat_cases)} cases"})
    record["cleanup_verified"] = all_cleaned
    record["status"] = "verified" if record["snapshot_unchanged"] else "inconclusive"
    record["reason"] = None if record["snapshot_unchanged"] else "snapshot_changed"
    record["reason_code"] = record["reason"]
    return record, patch_text, addition


def render_feature_md(record: dict, patch_text: str) -> str:
    c = record["contract"]
    st = record["diff"]["change_stats"]
    lines = [
        "# EvoLab · 固定仓库新增功能验收报告（EV-G07）",
        "",
        f"**状态：`{record['status']}`" + (f"（原因：`{record['reason']}`）**" if record.get("reason") else "**"),
        "",
        f"- 功能编号：`{c['feature_id']}` · 新增函数：`{c['target_file']}:{c['function']}`",
        f"- 数据核查：{c['data_basis']}（`uses_refund_or_status={c['uses_refund_or_status']}`）",
        f"- 来源：`{record['origin']}` · 未写回原仓库（`applied_to_source={record['applied_to_source']}`） · 原快照未改（`snapshot_unchanged={record['snapshot_unchanged']}`）",
        f"- 改动规模：`{st['changed_files']}` 文件、新增 `{st['added_functions']}` 函数、改动既有函数 `{st['modified_existing_functions']}` 个、`+{st['added_lines']} / -{st['removed_lines']}` 行",
        f"- 先红后绿校验：旧版通过原测试=`{record['baseline_passed_legacy_tests']}` · 旧版新功能先失败=`{record['baseline_failed_new_feature']}` · 副本旧行为通过=`{record['trial_passed_legacy']}` · 副本新功能通过=`{record['trial_passed_new_feature']}`",
        "",
        "## 隔离验证阶段",
        "",
        "| 阶段 | 版本 | 通过 | 详情 |",
        "| --- | --- | --- | --- |",
    ]
    for ph in record["phases"]:
        lines.append(f"| `{ph['action']}` | `{ph['side']}` | {'是' if ph['passed'] else '否'} | {ph['detail']} |")
    if not record["phases"]:
        lines.append("| （未执行容器阶段） | — | — | 见状态原因 |")

    if record.get("counterexample"):
        ce = record["counterexample"]
        lines.extend(["", "## 失败反例", "", f"- `{ce}`"])

    lines.extend([
        "",
        "## 最小差异 (`patch.diff`)",
        "",
        "```diff",
        patch_text.rstrip("\n"),
        "```",
        "",
        "## 受保护文件（未修改）",
        "",
        *[f"- `{f}`" for f in c["protected_files"]],
        "",
        "## 复验命令",
        "",
        "```powershell",
        record["verify_command"],
        "```",
    ])
    return "\n".join(lines) + "\n"


def save_feature(record: dict, patch_text: str, addition: bytes, out_dir: Path, snapshot_root: Path | None = None) -> Path:
    out = out_dir.absolute()
    for part in (*out.parents, out):
        repository._check_path(part)
    if snapshot_root is not None and out.resolve().is_relative_to(snapshot_root.resolve()):
        raise ValueError("output must be outside snapshot")
    if out.exists():
        raise ValueError("output directory already exists")
    out.mkdir(parents=True, exist_ok=False)
    write_once(out / "feature.json", record)
    (out / "patch.diff").write_bytes(patch_text.encode("utf-8"))
    (out / "addition.txt").write_bytes(addition)
    (out / "checksum.txt").write_text(digest(record) + "\n", encoding="ascii", newline="\n")
    (out / "report.md").write_text(render_feature_md(record, patch_text), encoding="utf-8", newline="\n")
    return out


def verify_feature_bundle(feature_dir: Path, snapshot_root: Path) -> dict:
    f_file = feature_dir / "feature.json"
    d_file = feature_dir / "patch.diff"
    a_file = feature_dir / "addition.txt"
    c_file = feature_dir / "checksum.txt"
    if not all(p.is_file() for p in (f_file, d_file, a_file, c_file)):
        raise ValueError("missing feature bundle files")
    rec = read_json(f_file)
    if digest(rec) != c_file.read_text(encoding="ascii").strip():
        raise ValueError("feature bundle checksum mismatch")
    if not isinstance(rec, dict) or rec.get("schema") != FEATURE_SCHEMA:
        raise ValueError("invalid feature bundle schema")
    if rec.get("applied_to_source") is not False or rec.get("host_fallback_executed") is not False:
        raise ValueError("feature bundle violates safety invariant")

    inv, members = repository._snapshot(snapshot_root)
    if rec["contract"]["snapshot_sha256"] != inv["manifest_sha256"]:
        raise ValueError("feature bundle belongs to another snapshot")

    addition = a_file.read_bytes()
    if (rec.get("origin") not in ALLOWED_ORIGINS
            or rec["origin"] == "rule" and addition != rule_feature_source().encode("utf8")
            or rec["origin"] == "replay" and len(str(rec.get("recording_sha256"))) != 64):
        raise ValueError("invalid feature origin")
    if sha256(addition).hexdigest() != rec.get("addition_sha256"):
        raise ValueError("addition.txt sha256 mismatch")
    _, meta, patch_text = _append_feature(members[TARGET_FILE], addition)
    if d_file.read_bytes().decode("utf-8") != patch_text or digest(meta) != digest(rec.get("diff")):
        raise ValueError("feature patch.diff mismatch")
    if digest(rec["contract"]) != digest(feature_contract(snapshot_root)):
        raise ValueError("feature contract mismatch")
    if rec.get("status") not in ("verified", "rejected", "inconclusive"):
        raise ValueError("unknown feature status")
    if rec.get("status") == "verified":
        sequence = [("baseline", "legacy_tests"), ("baseline", "new_feature"), ("trial", "legacy_tests"),
                    ("trial", "legacy_behavior"), ("trial", "new_feature")]
        if (rec.get("executed") is not True or rec.get("snapshot_unchanged") is not True
                or [(p.get("side"), p.get("action")) for p in rec["phases"]] != sequence
                or any(p.get("passed") is not True for p in rec["phases"])):
            raise ValueError("invalid feature phases")
        if not (
            rec.get("baseline_passed_legacy_tests") is True
            and rec.get("baseline_failed_new_feature") is True
            and rec.get("trial_passed_legacy") is True
            and rec.get("trial_passed_new_feature") is True
            and rec.get("cleanup_verified") is True
            and len(rec.get("phases", [])) == 5
        ):
            raise ValueError("verified feature bundle missing red-to-green or cleanup proof")
    return rec


def configure(actions):
    p = actions.add_parser("feature", allow_abbrev=False, help="add and verify a testable pure feature in orders copy")
    p.add_argument("snapshot", type=Path)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--rule", action="store_true", help="use deterministic offline pure feature implementation")
    src.add_argument("--candidate", type=Path, help="manual feature function file")
    src.add_argument("--replay", type=Path, help="offline candidate replay JSON")
    src.add_argument("--verify", type=Path, help="verify an exported feature bundle directory")
    p.add_argument("--reason", help="rationale for manual or replay feature")
    p.add_argument("--target-file", help="target source file (only inventory_counts.py is allowed)")
    p.add_argument("--out", type=Path, help="new output directory outside snapshot")


def execute(args):
    if args.verify is not None:
        rec = verify_feature_bundle(args.verify, args.snapshot)
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return 0
    if args.out is None:
        raise ValueError("repo feature requires --out")

    if args.rule:
        rec, patch_text, addition = run_feature(
            args.snapshot, origin="rule", reason=args.reason, target_file=args.target_file,
        )
    elif args.candidate is not None:
        if not args.candidate.is_file():
            raise ValueError("missing feature candidate file")
        rec, patch_text, addition = run_feature(
            args.snapshot, origin="manual", addition_bytes=args.candidate.read_bytes(),
            reason=args.reason, target_file=args.target_file,
        )
    else:
        repl, rec_sha = repo_patch.load_replay_replacement(args.replay, f"{TARGET_FILE}:{TARGET_FUNCTION}")
        rec, patch_text, addition = run_feature(
            args.snapshot, origin="replay", addition_bytes=repl,
            reason=args.reason, target_file=args.target_file, recording_sha256=rec_sha,
        )

    save_feature(rec, patch_text, addition, args.out, args.snapshot)
    print(json.dumps({"status": rec["status"], "reason": rec.get("reason"), "report": str(args.out / "report.md")}, ensure_ascii=False, indent=2))
    if rec["status"] == "verified":
        return 0
    if rec["status"] == "rejected":
        return 1
    return 2

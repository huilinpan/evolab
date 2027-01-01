"""Run and replay an offline D01 comparison of built-in, hand-written fixtures."""
import json
import math
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4

from evolab.benchmarks.d01 import load_cases
from evolab.benchmarks.fixtures import FIXTURES
from evolab.contracts import Candidate, ExecutionResult, digest
from evolab.evaluator.judge import judge
from evolab.evaluator.paired import (
    LOADS, PROTOCOL, decide, fingerprints, repeats, statistics, workloads,
)
from evolab.evaluator.timing import (
    binding, check_legacy, check_trial, claim, collect, duration, failure_record, phases, retryable,
)
from evolab.runner.docker import DockerRunner, IMAGE, OPTIONS, WORKER, Unavailable, validate_probe
from evolab.runner.session import CleanupFailure, Rejected, session
from evolab.verification import RUN_ID

NAMES = ("baseline", "identical", "extra_work", "counts", "lossy_set")
OLD_WORKERS = {
    1: "93869336c26bd7283cf2fedf69da9a4cb3c94e539aec97439d92ea17f4d0f356",
    2: "2523fbc9325a14cbe29a8dbfa447375803eec383d50cebe0cc3a659d6ce122f0",
}
FAILURES = (Rejected, Unavailable, OSError)


def _candidate(name):
    return Candidate(id=name, source=FIXTURES[name][0])


def _signature():
    return {"sources": {n: _candidate(n).sha256 for n in NAMES},
            "worker": digest(WORKER), "image": IMAGE, "options": OPTIONS}


def timing_lock():
    source = Path(__file__).resolve()
    root = source.parents[2] if source.parents[1].name == "src" else Path.cwd()
    return root / "runs" / ".timing-lock"


@contextmanager
def exclusive(*, reclaim=False):
    # One local benchmark at a time for this checkout, regardless of output root.
    lock = timing_lock()
    lock.parent.mkdir(exist_ok=True)
    # Only resume can reclaim a marked directory after the OS lease expires.
    with (lock.parent / ".timing-owner").open("a+b") as lease:
        try:
            if os.name == "nt":
                import msvcrt
                lease.seek(0)
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Unavailable(f"timing lock exists: {lock}") from exc
        marker = lock / "managed-v1"
        try:
            lock.mkdir()
            marker.touch(exist_ok=False)
        except FileExistsError as exc:
            if (not reclaim or lock.is_symlink() or lock.is_junction()
                    or not marker.is_file() or marker.is_symlink() or list(lock.iterdir()) != [marker]):
                raise Unavailable(f"timing lock exists: {lock}") from exc
        try:
            yield
        finally:
            marker.unlink()
            lock.rmdir()


class MeasurementStopped(Unavailable):
    """Search controller stopped dispatching work at an RPC boundary."""


def _failure(trial, exc, side, stage):
    if isinstance(exc, MeasurementStopped):
        code = "controller_stop"
    elif isinstance(exc, CleanupFailure) or str(exc) == "cleanup unverified":
        code = "cleanup_unverified"
        trial["cleanup_verified"][0 if side == "base" else 1] = False
    elif isinstance(exc, Rejected):
        code = exc.code
    else:
        code = "transport_interrupted"
    detail = str(exc) or type(exc).__name__
    record = failure_record(side, stage, code, detail, search=isinstance(exc, MeasurementStopped))
    if "failure" not in trial:
        trial.update(record)
        return
    # The cumulative stderr flag can be observed both by the RPC/finish
    # and during teardown. There is only one such event per session.
    if code == "output_limit" and any(
        fault["side"] == side and fault["code"] == code
        for fault in (trial["failure"], *trial.get("secondary", ()))
    ):
        return
    # The primary fault fixes the completed sample prefix. Closing a session
    # cannot move that boundary or turn a rejection into a retryable disconnect.
    trial.setdefault("secondary", []).append(record["failure"])
    trial["state"] = "interrupted"
    trial["error"] += " | " + record["error"]


@contextmanager
def _side(trial, side, name, *, source=None, checkpoint=None, task="D01"):
    stage = "load"
    propagated = None
    try:
        if checkpoint:
            checkpoint()
        code = FIXTURES[name][0] if source is None else source
        with (session(code) if task == "D01" else session(code, task=task)) as client:
            trial["sessions"].append(client.name)
            trial["cleanup_verified"].append(True)
            stage = "close"
            try:
                yield client
            except FAILURES as exc:
                propagated = exc
                raise
    except FAILURES as exc:
        if exc is not propagated:
            if stage == "load" and hasattr(exc, "container"):
                trial["sessions"].append(exc.container)
                trial["cleanup_verified"].append(True)
            for prior_stage, prior in getattr(exc, "prior_faults", ()):
                _failure(trial, prior, side, prior_stage)
                stage = "close"
            _failure(trial, exc, side, stage)
        raise


def _measure(entry, groups, pilots, *, baseline=None, candidate=None, checkpoint=None, task="D01",
             before_retry=None):
    name = entry["name"]
    for _ in range(len(entry["attempts"]), 2):
        trial = dict(raw={}, warmups={}, sessions=[], cleanup_verified=[], samples=[])
        entry["attempts"].append(trial)

        def read(side, stage, phase, load, index, count):
            try:
                if checkpoint:
                    checkpoint()
                ns = sides[side].measure(groups[load] * count)
            except FAILURES as exc:
                _failure(trial, exc, side, stage)
                raise
            trial["samples"].append(dict(step=[side, stage, phase, load, index, count], ns=ns))
            return ns

        try:
            with (
                _side(trial, "base", "baseline", source=baseline, checkpoint=checkpoint, task=task) as base,
                _side(trial, "test", name, source=candidate, checkpoint=checkpoint, task=task) as test,
            ):
                sides = {"base": base, "test": test}
                trial["raw"], trial["warmups"] = collect(name, pilots, read)
            trial["state"] = "complete"
            return
        except FAILURES:
            if not retryable(trial) or len(entry["attempts"]) == 2:
                return
            if before_retry:
                before_retry(trial)


def analyze(entry, pilots, *, candidate=None, baseline=None, interrupted_first=False):
    name, gate, attempts = entry["name"], entry["gate"], entry["attempts"]
    expected = FIXTURES[name][1] if candidate is None else "eligible"
    if not isinstance(attempts, list):
        raise ValueError("invalid attempt array")
    if gate != expected or gate != "eligible":
        if attempts:
            raise ValueError("timing before expected correctness verdict")
        if gate != expected:
            return {"decision": "inconclusive", "reason": f"expected {expected}, received {gate}"}
        return {"decision": "rejected", "reason": gate}
    if not 1 <= len(attempts) <= 2 or any(not retryable(t) for t in attempts[:-1]):
        raise ValueError("invalid attempt history")
    trial = attempts[-1]
    if trial["state"] in ("rejected", "interrupted"):
        if retryable(trial) and len(attempts) < 2 and not interrupted_first:
            raise ValueError("missing transport retry")
        return {"decision": "rejected" if trial["state"] == "rejected" else "inconclusive",
                "reason": trial["error"]}
    steps = phases(name)
    if (trial["state"] != "complete" or len(trial["sessions"]) != 2
            or set(trial["raw"]) != set(steps) or set(trial["warmups"]) != set(steps)
            or set(pilots) != set(LOADS)):
        raise ValueError("invalid timing evidence")
    result = {}
    for phase in steps:
        if set(trial["warmups"][phase]) != set(LOADS):
            raise ValueError("unexpected warmup load")
        for load in LOADS:
            repeats(pilots[load])
            warm = trial["warmups"][phase][load]
            if not isinstance(warm, list) or len(warm) != PROTOCOL["warmups"]:
                raise ValueError("missing warmup")
            for pair in warm:
                duration(pair["base_ns"])
                duration(pair["test_ns"])
        result[phase] = statistics(trial["raw"][phase], phase)
    final = steps[-1]
    identical = (FIXTURES[name][0] == FIXTURES["baseline"][0] if candidate is None
                 else candidate == baseline)
    result["decision"] = decide(result[final], final, identical)
    return result


def _gate_status(execution, cases):
    if not execution.cleanup_verified:
        return "runner_unavailable"
    return judge(execution, cases).status


def _gate(runner, name, cases, batch=None):
    candidate = _candidate(name)
    execution = runner.execute(candidate, cases)
    if batch is not None:
        batch["gates"][name] = dict(candidate=candidate.model_dump(), task_hash=batch["task_hash"],
                                    execution=execution.model_dump())
    return _gate_status(execution, cases)


def _task_hash(spec, cases):
    return digest([spec.model_dump(), [c.model_dump() for c in cases]])


def run():
    start = perf_counter_ns()
    runner = DockerRunner()
    env = runner.doctor()
    spec, cases = load_cases()
    groups = dict(workloads())
    batch = {
        "id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ-") + uuid4().hex[:8],
        "task": spec.id, "environment": env, "protocol": PROTOCOL,
        "signature": _signature(), "inputs": fingerprints(groups),
        "task_hash": _task_hash(spec, cases), "gates": {}, "baseline": None,
        "pilots": {}, "entries": [],
    }
    if env["status"] == "ready":
        batch["baseline"] = _gate(runner, "baseline", cases, batch)
    if batch["baseline"] == "eligible":
        for name in NAMES[1:]:
            entry = {"name": name, "gate": _gate(runner, name, cases, batch), "attempts": []}
            batch["entries"].append(entry)
            if entry["gate"] == FIXTURES[name][1] == "eligible":
                _measure(entry, groups, batch["pilots"])
                for trial in entry["attempts"]:
                    trial["binding"] = binding(batch, name, trial)
            entry["summary"] = analyze(entry, batch["pilots"])
            if _stop(entry):
                break
    batch["elapsed_ns"] = perf_counter_ns() - start
    return batch


def _stop(entry):
    decision = entry["summary"]["decision"]
    return decision == "inconclusive" or (entry["name"] == "identical" and decision != "keep_baseline")


def finished(batch):
    return (len(batch["entries"]) == len(NAMES) - 1
            and all(e["summary"]["decision"] != "inconclusive" for e in batch["entries"]))


def _elapsed_seconds(ns):
    try:
        seconds = duration(ns) / 1e9
    except OverflowError as exc:
        raise ValueError("unrenderable elapsed time") from exc
    if not math.isfinite(seconds):
        raise ValueError("unrenderable elapsed time")
    return seconds


def render(batch):
    lines = ["# EvoLab · D01 配对性能实验", "", f"运行编号 " + batch["id"], "",
             "两个独立常驻容器交替执行，控制端测量每批往返时间。包含编解码，排除容器启动和答案核对。",
             "本地手写候选，仅限开发复测。比值大于 1 表示候选更快。区间仅描述本机计时波动。",
             "", f"全流程耗时 {_elapsed_seconds(batch['elapsed_ns']):.2f} 秒。"
             "每份组合包含 128、1,024、4,096 条事件三组输入。", "",
             "[原始配对和测量参数](bench.json)", ""]
    if batch["environment"]["status"] != "ready":
        lines.append("环境阻断　" + batch["environment"]["error"])
    elif batch["baseline"] != "eligible":
        lines.append("基线门禁阻断　" + batch["baseline"])
    for name, evidence in batch.get("gates", {}).items():
        ex = evidence["execution"]
        if not ex["cleanup_verified"] or ex["status"] == "runner_unavailable":
            lines.append(f"{name}　{ex['container']}　回收确认 {ex['cleanup_verified']}　{ex['stderr'][:240]}")
    for entry in batch["entries"]:
        s = entry["summary"]
        lines.extend([f"## {entry['name']} · {s['decision']}", ""])
        if "reason" in s:
            lines.extend([s["reason"], ""])
            continue
        series = s.get("retest", s.get("calibration"))
        if "screen" in s:
            lines.append(f"初筛几何平均 {s['screen']['G']:.3f}×。")
        lines.append(f"10 对测量的几何平均 {series['G']:.3f}×，最差一组 {series['worst']:.3f}×。")
        if "interval" in series:
            low, high = series["interval"]
            lines.append(f"95% 分层重采样区间 [{low:.3f}, {high:.3f}]。")
        lines += ["", "| 负载 | 每批组合数 | 中位比 | 四分位距 |", "|---|---:|---:|---:|"]
        for load, stats in series["loads"].items():
            lines.append(f"| {load} | {repeats(batch['pilots'][load])} | "
                         f"{stats['median']:.3f} | {stats['iqr']:.3f} |")
        lines.append("")
    if not finished(batch):
        lines.append("证据不足，停止本次实验。请核对同版对照波动或运行错误。")
    return "\n".join(lines) + "\n"


def save(batch, root):
    folder = root / batch["id"]
    folder.mkdir(parents=True)
    (folder / "bench.json").write_text(json.dumps(batch, indent=2, allow_nan=False), "utf8")
    (folder / "report.md").write_text(render(batch), encoding="utf8", newline="\n")
    (folder / "checksum.txt").write_text(digest(batch) + "\n", "ascii")
    return folder


def replay(root, key):
    if key == "latest":
        key = max((p.parent.name for p in root.glob("*/checksum.txt")
                   if RUN_ID.fullmatch(p.parent.name)), default="")
    if not RUN_ID.fullmatch(key):
        raise ValueError("missing benchmark")
    folder = root / key
    b = json.loads((folder / "bench.json").read_text("utf8"))
    if digest(b) != (folder / "checksum.txt").read_text("ascii").strip():
        raise ValueError("benchmark checksum mismatch")
    try:
        _validate(b, key)
    except (KeyError, TypeError, IndexError, AttributeError, ArithmeticError) as exc:
        raise ValueError("invalid benchmark evidence") from exc
    return b


def _validate(b, key):
    version = b["protocol"]["version"]
    legacy = version == 1
    fields = {"id", "task", "environment", "protocol", "signature", "inputs",
              "pilots", "entries", "baseline", "elapsed_ns"}
    if not legacy:
        fields.update(("task_hash", "gates"))
    if set(b) != fields:
        raise ValueError("unexpected benchmark fields")
    protocol, signature = dict(PROTOCOL), _signature()
    if type(version) is not int:
        raise ValueError("invalid timing version")
    if version in OLD_WORKERS:
        protocol.update(version=version)
        signature.update(worker=OLD_WORKERS[version])
    if (b["id"] != key or b["task"] != "D01" or digest(b["protocol"]) != digest(protocol)
            or b["signature"] != signature or b["inputs"] != fingerprints(dict(workloads()))):
        raise ValueError("benchmark task, input or version mismatch")
    env, entries, pilots = b["environment"], b["entries"], b["pilots"]
    _elapsed_seconds(b["elapsed_ns"])
    validate_probe(env)
    seen = set()
    if "probe_container" in env:
        claim(seen, env["probe_container"])
    if (not isinstance(entries, list) or not isinstance(pilots, dict)
            or [r["name"] for r in entries] != list(NAMES[1:1+len(entries)])):
        raise ValueError("unexpected candidate order")
    if legacy:
        if b["baseline"] != "eligible" or env["status"] != "ready" or not entries:
            raise ValueError("invalid legacy baseline")
        total = sum(duration(t) for t in pilots.values())
    else:
        spec, cases = load_cases()
        task_hash = _task_hash(spec, cases)
        if b["task_hash"] != task_hash or not isinstance(b["gates"], dict):
            raise ValueError("wrong gate inputs")
        if env["status"] != "ready":
            if b["baseline"] is not None or entries or b["gates"] or pilots:
                raise ValueError("continued without ready environment")
            return
        statuses = {"baseline": b["baseline"], **{e["name"]: e["gate"] for e in entries}}
        if set(b["gates"]) != set(statuses):
            raise ValueError("missing or extra gate")
        for name, status in statuses.items():
            gate = b["gates"][name]
            if gate["task_hash"] != task_hash or gate["candidate"] != _candidate(name).model_dump():
                raise ValueError("gate candidate or input mismatch")
            execution = ExecutionResult.from_archive(gate["execution"])
            if execution.container:
                claim(seen, execution.container)
            if _gate_status(execution, cases) != status:
                raise ValueError("gate verdict differs from response")
        if b["baseline"] != "eligible":
            if entries or pilots:
                raise ValueError("continued after baseline failure")
            return
        total = 0
    observed = {}
    if not entries:
        raise ValueError("missing calibration")
    for i, row in enumerate(entries):
        name = row["name"]
        if set(row) != {"name", "gate", "attempts", "summary"}:
            raise ValueError("unexpected candidate fields")
        if legacy and row["gate"] != FIXTURES[name][1]:
            raise ValueError("unexpected legacy fixture verdict")
        for trial in row["attempts"]:
            if legacy:
                total += check_legacy(trial, seen)
            else:
                total += check_trial(name, trial, observed, seen, version)
                if trial["binding"] != binding(b, name, trial):
                    raise ValueError("measurement binding mismatch")
        computed = analyze(row, pilots)
        if digest(computed) != digest(row["summary"]):
            raise ValueError("decision differs from recorded result")
        if _stop(row) and i != len(entries) - 1:
            raise ValueError("continued after a failed control or interruption")
    if not _stop(entries[-1]) and len(entries) != len(NAMES) - 1:
        raise ValueError("invalid stopping point")
    if not legacy and digest(observed) != digest(pilots):
        raise ValueError("pilot evidence mismatch")
    if total > b["elapsed_ns"]:
        raise ValueError("elapsed time shorter than measured work")

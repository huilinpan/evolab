"""Batch gate and a portable evidence bundle. No model or external services."""
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from evolab.benchmarks.d01 import load_cases
from evolab.benchmarks.fixtures import FIXTURES, candidates
from evolab.contracts import Candidate, Case, ExecutionResult, TaskSpec, digest, validate_environment
from evolab.evaluator.judge import judge
from evolab.runner.docker import validate_probe

RUN_ID = re.compile(r"\d{8}T\d{12}Z-[a-f0-9]{8}")

# Schema 3 certifies this exact fixture suite and task, independently of the
# archive's self-description. New suites must register a new version.
SUITE_V3 = "79839601dcf18982b06fb7c1f47a62a7f07bf649fb3c07b5bf325b6a7378cca2"
TASK_V3 = "9d2e1b1cfd7c9ad14161e5fd6d429561f86a6f99d8c00a85cce221caa4d4a0ad"


def _outcome(batch: dict) -> str:
    records = batch["records"]
    if batch["environment"]["status"] != "ready" or not records:
        return "blocked"
    if any(r["execution"]["status"] == "runner_unavailable"
           or r["execution"]["cleanup_verified"] is not True for r in records):
        return "blocked"
    if records[0]["verdict"]["status"] != "eligible":
        return "baseline_failed"
    if len(records) != len(batch["manifest"]):
        return "blocked"
    return "passed" if all(r["matched"] for r in records) else "failed"


def _manifest() -> list[dict]:
    return [{"id": c.id, "sha256": c.sha256, "expected": FIXTURES[c.id][1]}
            for c in candidates()]


def verify(runner) -> dict:
    spec, cases = load_cases()
    env = runner.doctor()
    records = []
    batch = {
        "schema": 3,
        "run_id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ-") + uuid4().hex[:8],
        "task": spec.model_dump(mode="json"),
        "environment": env,
        "cases": [c.model_dump(mode="json") for c in cases],
        "manifest": _manifest(),
        "records": records,
        "status": "blocked",
    }
    batch["task_hash"] = digest([batch["task"], batch["cases"]])
    if env["status"] != "ready":
        return batch
    for candidate in candidates():
        execution = runner.execute(candidate, cases)
        verdict = judge(execution, cases)
        expected = FIXTURES[candidate.id][1]
        records.append({
            "candidate": candidate.model_dump(),
            "execution": execution.model_dump(),
            "verdict": verdict.model_dump(),
            "expected_status": expected,
            "matched": expected == verdict.status,
        })
        if (execution.status == "runner_unavailable" or not execution.cleanup_verified
                or (candidate.id == "baseline" and verdict.status != "eligible")):
            break
    batch["status"] = _outcome(batch)
    return batch


def render(batch: dict) -> str:
    records = batch["records"]
    env, task = batch["environment"], batch["task"]
    cases = {c["id"]: c for c in batch["cases"]}
    n_matches = sum(r["matched"] for r in records)
    n_ok = sum(r["verdict"]["status"] == "eligible" for r in records)
    lines = [
        f"# EvoLab · {task['id']} 离线验证",
        "",
        f"**{batch['status']}**　执行 {len(records)} 个手写候选，"
        f"{n_matches} 个分类符合预期，{n_ok} 个可进入计时（含基线与重复对照）。",
        "",
        "本批只检查正确性和执行边界。没有调用模型或测量加速比。",
        "",
        f"- 运行编号 `{batch['run_id']}`",
        f"- 任务 v{task['version']}，种子 {task['seed']}，输入 {len(cases)} 组",
        f"- 任务与输入摘要 `{batch['task_hash']}`",
        f"- 运行环境 `{env['status']}`，控制端 Python {env.get('python', 'unknown')}",
        f"- 固定镜像 `{env.get('image', 'unavailable')}`",
    ]
    if "protocol_bytes" in env:
        lines.append(f"- 通道上限：候选日志（stdout/stderr）{env['stream_bytes']} 字节，"
                     f"结果协议响应 {env['protocol_bytes']} 字节")
    lines.extend([
        "- 完整源码、原始响应、容器信息和裁决见 [run.json](run.json)。",
        "",
    ])
    if "error" in env:
        lines.extend([f"执行阻断原因　{env['error']}", ""])
    if records:
        lines.extend(["| 候选 | 源码 SHA-256 前 12 位 | 预期 | 实际 | 一致 | 已回收 |",
                      "|---|---|---|---|---|---|"])
    for row in records:
        candidate = row["candidate"]
        lines.append(f"| {candidate['id']} | `{candidate['sha256'][:12]}` | "
                     f"{row['expected_status']} | {row['verdict']['status']} | "
                     f"{'是' if row['matched'] else '否'} | "
                     f"{'是' if row['execution']['cleanup_verified'] is True else '未确认'} |")
    for row in records:
        v = row["verdict"]
        if v["status"] == "eligible":
            continue
        lines.extend(["", f"### {row['candidate']['id']} · {v['status']}", ""])
        if v["case_id"]:
            case = cases[v["case_id"]]
            lines.append(f"首个反例 `{case['id']}`，窗口 {case['window']} 秒。")
            if v["status"] == "runtime_error":
                lines.append(f"输入 `{case['events']}`，预期 `{case['expected']}`，执行抛出异常。")
            else:
                lines.append(f"输入 `{case['events']}`，预期 `{case['expected']}`，"
                             f"实得 `{json.dumps(v['actual'])}`。")
            if v["index"] is not None:
                lines.append(f"首个差异索引为 {v['index']}，从 0 开始。")
        if v["status"] == "timeout":
            lines.append(f"候选运行超出 {env.get('wall_seconds', '预设')} 秒上限，已停止。")
        elif v["status"] == "memory_limit":
            lines.append("候选运行超出容器内存上限，已被内核 OOM 终止。")
        elif v["status"] == "output_limit":
            limit_bytes = env.get("stream_bytes", 65536)
            if "protocol_bytes" in env:
                lines.append(f"候选日志输出超过 {limit_bytes} 字节，仅保存上限内数据。")
            else:
                lines.append(f"单路输出超过 {limit_bytes} 字节，仅保存上限内数据。")
        elif (v["status"] == "protocol_error" and "protocol_bytes" in env
              and len(row["execution"].get("stdout", "")) >= env["protocol_bytes"]):
            lines.append(f"结果协议响应超过 {env['protocol_bytes']} 字节上限，已停止读取。")
        if v["detail"]:
            safe = v["detail"].replace("\r", " ").replace("\n", " ")
            lines.append(f"记录　`{safe}`")
    return "\n".join(lines) + "\n"


def save(batch: dict, root: Path) -> Path:
    path = root / batch["run_id"]
    path.mkdir(parents=True, exist_ok=False)
    raw = json.dumps(batch, ensure_ascii=False, indent=2, allow_nan=False)
    (path / "run.json").write_text(raw + "\n", encoding="utf-8", newline="\n")
    (path / "report.md").write_text(render(batch), encoding="utf-8", newline="\n")
    # Write the completion marker last. Incomplete runs are not selected by latest.
    (path / "checksum.txt").write_text(digest(batch) + "\n", encoding="ascii")
    return path


def replay(root: Path, run: str) -> dict:
    if run == "latest":
        run = max((f.parent.name for f in root.glob("*/checksum.txt")
                   if RUN_ID.fullmatch(f.parent.name)), default="")
    if not RUN_ID.fullmatch(run):
        raise ValueError("no such completed run")
    path = root / run
    batch = json.loads((path / "run.json").read_text(encoding="utf-8"))
    if not isinstance(batch, dict):
        raise ValueError("run record must be a JSON object")
    if (batch.get("run_id") != run or type(batch.get("schema")) is not int
            or batch["schema"] not in (1, 2, 3)
            or digest(batch) != (path / "checksum.txt").read_text(encoding="ascii").strip()):
        raise ValueError("record checksum or version mismatch")
    try:
        task, raw_cases = batch["task"], batch["cases"]
        task_hash = batch["task_hash"]
        env, records, status = batch["environment"], batch["records"], batch["status"]
        if (not isinstance(task, dict) or not isinstance(raw_cases, list)
                or not isinstance(task_hash, str) or not isinstance(env, dict)
                or not isinstance(env.get("status"), str)
                or not isinstance(records, list) or not isinstance(status, str)):
            raise ValueError("invalid run record structure")
        if batch["schema"] == 3:
            validate_probe(env)
            if digest(batch["manifest"]) != SUITE_V3 or task_hash != TASK_V3:
                raise ValueError("unexpected schema 3 suite or task")
        else:
            validate_environment(env, dual=False)
        TaskSpec.model_validate(task)
        if digest([task, raw_cases]) != task_hash:
            raise ValueError("task digest mismatch")
        cases = [Case.model_validate(c) for c in raw_cases]
        if batch["schema"] == 1:
            # The first development run predates the embedded fixture manifest.
            batch["manifest"] = _manifest()
        manifest = batch["manifest"]
        if (not isinstance(manifest, list) or not manifest
                or not all(isinstance(m, dict) for m in manifest)
                or manifest[0]["id"] != "baseline"
                or len(records) > len(manifest)
                or len({m["id"] for m in manifest}) != len(manifest)):
            raise ValueError("invalid fixture manifest")
        for row, item in zip(records, manifest):
            if not isinstance(row, dict) or not isinstance(row["verdict"], dict):
                raise ValueError("invalid candidate record")
            c = row["candidate"]
            if not isinstance(c, dict):
                raise ValueError("invalid candidate metadata")
            if Candidate(id=c["id"], source=c["source"]).sha256 != c["sha256"]:
                raise ValueError("source digest mismatch")
            if (c["id"], c["sha256"], row["expected_status"]) != (
                    item["id"], item["sha256"], item["expected"]):
                raise ValueError("unexpected fixture or ordering")
            execution = ExecutionResult.from_archive(row["execution"])
            row["execution"] = execution.model_dump()
            actual = judge(execution, cases)
            recomputed = actual.model_dump()
            if batch["schema"] == 1 and actual.status == "invalid_type":
                # The old type diagnostic did not identify the first invalid list element.
                recomputed.update(index=None, detail=row["verdict"]["detail"])
            if (digest(recomputed) != digest(row["verdict"])
                    or type(row["matched"]) is not bool
                    or row["matched"] is not (actual.status == item["expected"])):
                raise ValueError("recorded decision differs from current judge")
        if _outcome(batch) != status:
            raise ValueError("inconsistent batch status")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"malformed run record: {exc}") from exc
    return batch

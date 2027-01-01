"""One isolated execution per cell. Recompute judgments from the wire offline."""
from hashlib import sha256
import json

from evolab import benchmark
from evolab.contracts import ExecutionResult, digest
from evolab.evidence import decode_json, write_once
from evolab.generation import function_runner
from evolab.interview import manifest, sources
from evolab.runner import docker

FILES = {"manifest.json", "probe.json", "receipts.json", "summary.json", "report.md"}


def _cells(doc):
    for key, candidate in doc["candidates"].items():
        for case in doc["cases"]:
            binding = dict(candidate=key, window=case["id"], source_sha256=candidate["sha256"],
                           inputs_sha256=digest({"words":case["words"]}))
            yield binding, candidate, case


def _difference(expected, actual):
    for i, (a, b) in enumerate(zip(expected, actual), 1):
        if a != b:
            return i
    if len(expected) != len(actual):
        return min(len(expected),len(actual)) + 1
    return None


def _judge(spec, case, result):
    if not result.cleanup_verified:
        raise ValueError("cleanup unverified")
    if result.status != "ok" or result.returncode != 0:
        raise ValueError("transport failed: " + result.status)
    reply = decode_json(result.stdout.encode())
    if (not isinstance(reply, dict) or set(reply) != {"status","rows"} or reply["status"] != "ok"
            or type(reply["rows"]) is not list or len(reply["rows"]) != 1):
        raise ValueError("invalid worker protocol")
    row = reply["rows"][0]
    try:
        status = function_runner._judge(spec, row, case["expected"])
    except (TypeError, KeyError, ValueError) as exc:
        raise ValueError("invalid worker row") from exc
    actual = row.get("value")
    difference = _difference(case["expected"], actual) if status == "wrong_answer" else None
    return dict(actual=actual, expected=case["expected"], first_difference=difference,
                actual_type=type(actual).__name__ if "value" in row else None,
                mutated=row["mutated"], status=status, container=result.container,
                cleanup_verified=result.cleanup_verified, returncode=result.returncode)


def _decision(doc, rows):
    if doc["kind"] == "manual_sample":
        return "sample_" + rows[0]["status"]
    by_id = {(row["candidate"],row["window"]):row for row in rows}
    # Negative controls must fail for the intended reason, not just any reason.
    expected = doc["cases"][0]["expected"]
    for key, wrong in (("n0", sorted(expected)), ("adjacent", expected[:3]+[expected[0],expected[3]])):
        row = by_id[key,"W1"]
        if (row["status"] != "wrong_answer" or row["actual"] != wrong
                or by_id[key,"W2"]["status"] != "passed"):
            return "invalid_controls"
    if any(by_id["n1",w]["status"] != "passed" for w in ("W1","W2")):
        return "candidate_rejected"
    return "controls_passed"


def evaluate(doc, probe, receipts):
    spec = manifest.validate(doc)
    docker.validate_probe(probe)
    if probe["status"] != "ready" or not probe.get("probe_container"):
        raise ValueError("unverified environment")
    if type(receipts) is not list:
        raise ValueError("missing receipts")
    containers = {probe["probe_container"]}
    rows = []
    for (binding, candidate, case), item in zip(_cells(doc), receipts, strict=True):
        if not isinstance(item, dict) or set(item) != {"binding","execution"} or item["binding"] != binding:
            raise ValueError("wrong receipt binding")
        result = ExecutionResult.from_archive(item["execution"])
        if result.container in containers:
            raise ValueError("reused container")
        containers.add(result.container)
        rows.append(dict(**binding, origin=candidate["origin"], **_judge(spec, case, result)))
    return dict(schema="external-replay-v1", kind=doc["kind"], decision=_decision(doc, rows),
                model_calls=0, worker_sha256=sha256(docker.FUNCTION_WORKER.encode()).hexdigest(),
                image_id=probe["image_id"], rows=rows)


def _literal(value):
    # Render arbitrary on-site strings as a single, inert Markdown table cell.
    data = json.dumps(value, ensure_ascii=False)
    for char in ("|", chr(96), "<", ">", "\u2028", "\u2029"):
        data = data.replace(char, "\\u%04x" % ord(char))
    return chr(96) + data + chr(96)


def render(doc, report):
    title = "Python 发布日志上的保序去重" if doc["release"] else "现场输入单独复测"
    lines = ["# " + title, "", "判定 " + report["decision"] + " · 模型调用 0 · 只测行为，未计时", ""]
    if doc["release"]:
        lines += ["来源 [Python 3.12.0 更新日志](" + doc["release"]["url"] + ")。"
                  "按 Windows、macOS、Tools/Demos 顺序取编号，期望由人工标注并按首次出现位置复核。",
                  "n0 来自录制回放，n1 来自本地替身修复，adjacent 是只消除相邻重复的人工错误对照。"
                  "这是已知公开输入上的迁移复测。", ""]
    else:
        lines += ["只评估冻结的 n1。输入和期望由现场提供，结果不计入发布日志实验。", ""]
    for case in doc["cases"]:
        lines += ["## " + case["id"], "", "输入 " + _literal(case["words"]),
                  "", "期望 " + _literal(case["expected"]), "",
                  "| 版本 | 实际返回 | 判定 | 首个差异位置（从 1 开始） |",
                  "|---|---|---|---|"]
        for r in report["rows"]:
            if r["window"] == case["id"]:
                lines.append(f'| {r["candidate"]} | {_literal(r["actual"])} | {r["status"]} | '
                             f'{r["first_difference"] or "—"} |')
        lines.append("")
    lines += ["[冻结规格和代码](manifest.json) · [隔离探针](probe.json) · "
              "[逐格原始回执](receipts.json) · [判定明细](summary.json)", ""]
    return "\n".join(lines).encode()


def run(folder, expected, out):
    raw = sources.pinned(folder, "manifest.json", expected, 262144)
    doc = decode_json(raw)
    spec = manifest.validate(doc)
    out.mkdir(parents=True, exist_ok=False)
    receipts = []
    with (out/"manifest.json").open("xb") as stream:
        stream.write(raw)
    try:
        with benchmark.exclusive():
            runner = docker.DockerRunner()
            runner.confirm_idle()
            probe = runner.doctor()
            write_once(out/"probe.json", probe)
            docker.validate_probe(probe)
            if probe["status"] != "ready":
                raise docker.Unavailable("Docker probe failed")
            for binding, candidate, case in _cells(doc):
                result = runner.execute_function(spec, candidate["source"], [{"words":case["words"]}])
                receipts.append(dict(binding=binding, execution=result.model_dump()))
                _judge(spec, case, result)
            runner.confirm_idle()
        report = evaluate(doc, probe, receipts)
    except (docker.Unavailable, OSError, ValueError, RecursionError) as exc:
        write_once(out/"failure.json", dict(error=str(exc), receipts=receipts))
        raise
    write_once(out/"receipts.json", receipts)
    write_once(out/"summary.json", report)
    with (out/"report.md").open("xb") as stream:
        stream.write(render(doc, report))
    index = {f:sha256(sources.read(out/f, 16*1024*1024)).hexdigest() for f in sorted(FILES)}
    write_once(out/"index.json", index)
    return sha256(sources.read(out/"index.json")).hexdigest()


def verify(folder, expected):
    """Offline only. External pin first, then reconcile every derived field."""
    index = decode_json(sources.pinned(folder, "index.json", expected, 8192))
    if (type(index) is not dict or set(index) != FILES
            or {p.name for p in folder.iterdir()} != FILES | {"index.json"}):
        raise ValueError("unexpected archive contents")
    files = {f:sources.pinned(folder,f,pin) for f,pin in index.items()}
    doc = decode_json(files["manifest.json"])
    try:
        report = evaluate(doc, decode_json(files["probe.json"]), decode_json(files["receipts.json"]))
    except (AttributeError, KeyError, TypeError, RecursionError) as exc:
        raise ValueError("invalid external evidence") from exc
    if (digest(report) != digest(decode_json(files["summary.json"]))
            or files["report.md"] != render(doc, report)):
        raise ValueError("external report differs from receipts")
    return report

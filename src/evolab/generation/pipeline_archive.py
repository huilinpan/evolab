"""Portable pipeline delivery. Read-only verification never starts a provider or container."""
from difflib import unified_diff
from pathlib import Path
import hashlib
import hmac
import json
import os
from uuid import uuid4

from evolab.contracts import digest
from evolab.evidence import read_json
from evolab.generation import function_runner, function_spec, function_workflow, oracle_policy
from evolab.generation import generated_timing as timing
from evolab.generation.generated_tree import sha

INDEX = "index.json"
TRANSIENT = {"state.sqlite","state.sqlite-wal","state.sqlite-shm","state.sqlite-journal","owner.lock"}


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",",":"))+"\n").encode()


def _plain(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("linked pipeline artifact")


def publish(folder, name, data):
    # Only internal simple filenames are used. Resume can complete an interrupted export.
    if len(Path(name).parts)>2 or Path(name).is_absolute() or ".." in Path(name).parts:
        raise ValueError("invalid pipeline path")
    target = folder/name
    _plain(target.parent)
    target.parent.mkdir(exist_ok=True)
    _plain(target)
    if target.exists():
        if target.read_bytes() != data:
            raise ValueError("existing pipeline artifact changed")
        return
    temp = folder/(".writing-"+uuid4().hex)
    with temp.open("xb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temp,target)


def _inventory(folder):
    _plain(folder)
    result = {}
    def walk(path):
        for f in path.iterdir():
            _plain(f)
            if f.is_dir():
                if f.parent != folder or f.name not in ("plan","versions"):
                    raise ValueError("unexpected artifact folder")
                walk(f)
            elif f.parent == folder and (f.name in TRANSIENT or f.name==INDEX or f.name.startswith(".writing-")):
                continue
            else:
                if not f.is_file() or f.stat().st_size>16*1024*1024 or len(result)>=128:
                    raise ValueError("invalid pipeline artifact")
                result[f.relative_to(folder).as_posix()] = hashlib.sha256(f.read_bytes()).hexdigest()
    walk(folder)
    return dict(sorted(result.items()))


def _delta(first, last):
    lines = unified_diff(first.splitlines(),last.splitlines(),fromfile="baseline.py",tofile="solution.py",lineterm="")
    return "\n".join(lines).encode()


def render(report):
    ledger = report["ledger"]
    lines = ["# EvoLab · 生成与优化", "", f"签名 `{report['signature']}`", "",
             f"结果 `{report['status']}` · 停止原因 `{report['stop']}`", "",
             f"共享预算已使用 {ledger['spent']} / {ledger['budget']} 次，"
             f"实际模型请求 {report['requests']} 次，候选回放 {report['replays']} 次。"]
    if "routing" in report:
        from evolab.generation.routing_evidence import lines as route_lines
        lines.extend(route_lines(report["routing"]))
    lines.extend(["","| 版本 | 父版本 | 动作 | 结果 |", "| --- | --- | --- | --- |"])
    for n in report["nodes"]:
        status = n["status"] + (" → "+n["reused"] if "reused" in n else "")
        lines.append(f"| [{n['id']}]({n['path']}) | {n['parent_id'] or '无'} | {n['action']} | {status} |")
    lines.append("")
    for n in report["nodes"]:
        finding = n.get("review",{}).get("finding")
        if finding:
            lines.extend([f"{n['id']} 的公开反例已单独复现。建议检查第 {finding['line_hint']} 行，位置为推测。",
                          "", "    "+json.dumps(finding["case"],ensure_ascii=False), ""])
    if report["deliverable"]:
        lines.extend([f"首个合格版 [{report['baseline']}](baseline.py) · 推荐 [{report['recommended']}](solution.py)",
                      "", "[首个合格版与推荐版的差异](changes.diff)", ""])
    else:
        lines.extend(["尚无独立验收通过的版本。", ""])
    stats = (report["timing"] or {}).get("summary",{}).get("statistics")
    if stats:
        data = stats["retest"]
        low, high = data["interval"]
        lines.extend(["## 同机配对结果", "",
            f"几何平均速度比 {data['G']:.3f}×，95% 重采样区间 [{low:.3f}, {high:.3f}]，"
            f"最差负载 {data['worst']:.3f}×。比值为首个合格版耗时除以挑战者耗时。", "",
            "| 负载 | 同版中位数 | 复测中位数 | 相对四分位距 |", "| --- | ---: | ---: | ---: |"])
        for key,row in data["loads"].items():
            lines.append(f"| {key} | {stats['calibration']['loads'][key]['median']:.3f} | "
                         f"{row['median']:.3f} | {row['relative_iqr']:.3f} |")
        lines.extend(["", "计时不含装载和答案核对。校准噪声、收益不足或任一负载退化时保留首个合格版。", ""])
    else:
        lines.extend(["没有完整的配对测量，不能判断性能收益。", ""])
    lines.extend(["[公开测试](tests.json) · [规格](spec.json) · [调用、隔离回执和读数](report.json) · [事件](events.json)",
                  "", "在本目录复核，使用另行保存的索引摘要。", "",
                  "    python -m evolab pipeline --verify . --expect <SHA256>"])
    if report["deliverable"]:
        lines.extend(["", "    python -m evolab generate --recheck . --out ../retest"])
    return ("\n".join(lines)+"\n").encode()


def deliver(folder, journal, result):
    config = journal.config
    nodes = {node["id"]:node for node in result["nodes"]}
    selected = result["recommended"]
    report = dict(result, schema="typed-pipeline-v1", plan_sha256=result.get("plan_sha256"),
                  acceptance_sha256=config["acceptance"], spec_sha256=digest(config["spec"]),
                  status="verified" if selected else "blocked", deliverable=bool(selected),
                  ledger=journal.summary(), signature=function_spec.parse(config["spec"]).signature)
    costs = [a["cost"] for a in report["ledger"]["attempts"] if "cost" in a]
    report["requests"] = sum(c["requests"] for c in costs)
    report["replays"] = sum(c["replays"] for c in costs)
    if config["provider"]["origin"]=="routed":
        from evolab.generation.routing_evidence import summarize
        report["routing"] = summarize(config,report["ledger"])
    if selected:
        candidate = nodes[selected]
        if selected != f"n{result['nodes'].index(candidate)}":
            raise ValueError("invalid version")
        report["candidate"] = {k:candidate[k] for k in ("id","sha256","action","parent_sha256")}
        first = (folder/"baseline.py").read_bytes().decode()
        source = (folder/f"versions/{selected}.py").read_bytes().decode()
        if sha(source)!=candidate["sha256"] or sha(first)!=nodes[result["baseline"]]["sha256"]:
            raise ValueError("changed delivery source")
        publish(folder,"solution.py",source.encode())
        publish(folder,"changes.diff",_delta(first,source))
    publish(folder,"events.json",encode(journal.events()))
    publish(folder,"report.json",encode(report))
    publish(folder,"report.md",render(report))
    publish(folder,INDEX,encode(_inventory(folder)))
    return hashlib.sha256((folder/INDEX).read_bytes()).hexdigest()


def _require(value):
    if not value:
        raise ValueError("pipeline evidence mismatch")


def verify(folder, expect):
    try:
        path = folder/INDEX
        _plain(path)
        _require(expect and path.stat().st_size<=65536 and
                 hmac.compare_digest(hashlib.sha256(path.read_bytes()).hexdigest(),expect))
        _require(read_json(path)==_inventory(folder))
        config = read_json(folder/"run.json")
        spec = function_spec.parse(read_json(folder/"spec.json"))
        report = read_json(folder/"report.json")
        public, private, policy = oracle_policy.freeze(spec)
        tests = [row.model_dump() for row in public]
        manifest = function_workflow._manifest(spec,tests,private,policy)
        _require(digest(manifest)==digest(read_json(folder/"function_manifest.json"))==
                 report["acceptance_sha256"]==config["acceptance"])
        _require(digest(config["spec"])==digest(spec.model_dump())==report["spec_sha256"])
        _require(digest(read_json(folder/"tests.json"))==digest(tests))
        _require((folder/"report.md").read_bytes()==render(report))
        ledger = report["ledger"]
        rows = ledger["attempts"]
        _require(sum(r["units"] for r in rows)==ledger["spent"]<=ledger["budget"]==config["budget"])
        _require(len({r["generation"] for r in rows})==len(rows))
        _require(not any(r["status"]=="pending" for r in rows))
        seen, sources, accepted = {}, {}, []
        for i,node in enumerate(report["nodes"]):
            key, parent = node["id"], node["parent_id"]
            _require(key==f"n{i}" and node["path"]==f"versions/{key}.py")
            source = (folder/node["path"]).read_bytes().decode()
            _require(sha(source)==node["sha256"] and node["cost"]==report["calls"][i])
            if node["action"]=="generate":
                _require(parent is None and node["parent_sha256"] is None)
            else:
                _require(node["action"] in ("repair","search") and parent in sources
                         and sha(sources[parent])==node["parent_sha256"]==node["cost"]["parent_sha256"])
            sources[key] = source
            try:
                identity = function_runner.check_source(spec,source)
            except (ValueError,SyntaxError,RecursionError,OverflowError):
                _require(node["status"]=="invalid_source" and "development" not in node)
                continue
            _require(identity==node["ast_sha256"])
            if identity in seen:
                _require(node["status"]=="duplicate" and node["reused"]==seen[identity]
                         and "development" not in node)
                continue
            seen[identity] = key
            if node["status"]=="verified":
                gate = node["acceptance"]
                _require(node["development"]["status"]=="examples_passed" and gate["deliverable"]
                         and gate["status"]=="verified" and gate["holdout"]["passed"]==len(private)>0
                         and all(x["cleanup_verified"] for x in gate["executions"]))
                accepted.append(key)
        _require(("routing" in report)==(config["provider"]["origin"]=="routed"))
        if "routing" in report:
            from evolab.generation.routing_evidence import audit
            audit(config,report,spec,tests,sources)
        baseline = report["baseline"]
        _require((accepted[0] if accepted else None)==baseline)
        recommended = baseline
        if report["timing"]:
            other = report["challenger"]
            _require(other in accepted and other!=baseline)
            timing.audit(spec,sources[baseline],sources[other],report["timing"])
            if report["timing"]["summary"]["winner"]=="challenger":
                recommended = other
        _require(report["recommended"]==recommended and report["deliverable"] is bool(recommended))
        if recommended:
            _require((folder/"solution.py").read_bytes()==sources[recommended].encode())
            _require((folder/"baseline.py").read_bytes()==sources[baseline].encode())
            _require((folder/"changes.diff").read_bytes()==_delta(sources[baseline],sources[recommended]))
        return report
    except (OSError, KeyError, TypeError, IndexError, AttributeError, RecursionError, ValueError) as exc:
        raise ValueError("pipeline archive or external digest mismatch") from exc

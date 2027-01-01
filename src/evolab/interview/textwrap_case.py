"""A fixed, reproducible CPython before/after experiment, with an optional third arm."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

from evolab import benchmark
from evolab.contracts import ExecutionResult, digest
from evolab.evidence import decode_json, write_once
from evolab.interview import textwrap_scope as scope
from evolab.interview.sources import pinned, read
from evolab.interview.textwrap_scope import TARGETS, require
from evolab.runner import docker

PAIRS = {(scope.pins(branch)[side], scope.pins(branch)[test]):branch
         for branch in ("main","3.13") for side in ("B0","B1","L") for test in ("T0","T1")}
WORKER = ((docker.HERE / "worker_textwrap.txt").read_text(encoding="utf-8")
          .replace("__PINNED_PAIRS__", repr(PAIRS))
          .replace("__TARGET_IDS__", repr(TARGETS)))
WORKER_SHA = sha256(WORKER.encode()).hexdigest()


def _compare(row, spec, side, test):
    """Check a complete original assertion, including the unchanged tail."""
    key = row["id"]
    require(row["status"] in ("failed","passed"), "test did not finish")
    failed = row["status"] == "failed"
    fields = {"id","status"}
    if failed:
        fields.update(("error","trace"))
        require(row.get("error") == "AssertionError" and isinstance(row.get("trace"),str)
                and "AssertionError" in row["trace"], "not a semantic assertion")
    if key in TARGETS:
        fields.update(("actual","expected"))
        expected = spec["expected"][test][key]
        actual = row["actual"]
        require(row["expected"] == expected and isinstance(actual,list)
                and all(isinstance(s,str) for s in actual)
                and failed == (actual != expected), "inconsistent assertion details")
        if side != "L":
            require(actual == spec["expected"]["T"+side[-1]][key], "wrong control output")
    elif side != "L":
        require(not failed, "unrelated failure on upstream control")
    require(set(row) == fields, "unexpected test details")


def judge(spec, side, test, raw):
    result = ExecutionResult.from_archive(raw)
    require(result.cleanup_verified and result.status == "ok" and result.returncode == 0
            and not result.stderr and re.fullmatch("evolab-d01-[0-9a-f]{32}",result.container),
            "failed execution or cleanup")
    data = decode_json(result.stdout.encode())
    require(isinstance(data,dict) and set(data) == {
        "source","tests","path","test_path","bound","count","rows","regex_aliases"}, "invalid worker response")
    pins = scope.pins(spec["branch"])
    require(type(data["regex_aliases"]) is int
            and data["regex_aliases"] == (2 if spec["branch"]=="main" else 0), "wrong regex profile")
    require(data["source"] == pins[side] and data["tests"] == pins[test]
            and data["path"] == "/tmp/textwrap.py" and data["test_path"] == "/tmp/test_textwrap.py"
            and data["bound"] is True, "wrong module, test binding or suite errors")
    rows = data["rows"]
    require(type(rows) is list and type(data["count"]) is int
            and len(rows) == data["count"] == len(spec["ids"])
            and [r["id"] for r in rows] == spec["ids"], "incomplete or reordered test list")
    for row in rows:
        _compare(row, spec, side, test)
    failures = [r["id"] for r in rows if r["status"] == "failed"]
    if side != "L":
        required = [] if side[-1] == test[-1] else list(TARGETS)
        require(failures == required, "ineffective upstream controls")
    return dict(side=side, test=test, count=len(rows), failures=failures,
                passed=len(rows)-len(failures), container=result.container,
                observed={r["id"]:r["actual"] for r in rows if r["id"] in TARGETS})


def recommend(rows):
    require([r["test"] for r in rows] == ["T0","T1"], "incomplete local assessment")
    if rows[1]["failures"] or set(rows[0]["failures"]) - set(TARGETS):
        return "keep_original"
    return "passed_in_scope"


def schedule(sides):
    return [(side,test,rep) for rep in (1,2) for side in sides for test in ("T0","T1")]


def review(spec, batch, local, seen):
    sides = ("L",) if local else ("B0","B1")
    probe = batch["probe"]
    docker.validate_probe(probe)
    require(probe["status"] == "ready" and probe["probe_container"] not in seen
            and batch["worker_sha256"] == WORKER_SHA, "invalid probe or worker")
    seen.add(probe["probe_container"])
    results, first = [], {}
    for (side,test,rep), item in zip(schedule(sides), batch["runs"], strict=True):
        require(set(item) == {"side","test","iteration","execution"}
                and (item["side"],item["test"],item["iteration"]) == (side,test,rep)
                and type(item["iteration"]) is int, "unexpected run order")
        result = judge(spec,side,test,item["execution"])
        require(result["container"] not in seen, "container reused")
        seen.add(result["container"])
        outcome = (result["failures"],result["observed"])
        require(first.setdefault((side,test),outcome) == outcome, "unstable behavior")
        results.append(dict(iteration=rep, **result))
    return results


def summary(spec, controls, local=None):
    used = set()
    rows = review(spec, controls, False, used)
    decision = "controls_reproduced"
    if local is not None:
        require(local["probe"]["image_id"] == controls["probe"]["image_id"], "image changed")
        local_rows = review(spec, local, True, used)
        decision = recommend(local_rows[:2])
        rows.extend(local_rows)
    return dict(schema="textwrap-comparison-v2", decision=decision, auto_apply=False,
                branch=spec["branch"], commit=spec["commit"], regex_aliases=spec["regex_aliases"],
                rows=rows, model_requests_by_evolab=0, distinct_containers=len(used),
                scope_sha256=digest(spec), worker_sha256=WORKER_SHA)


def render(result):
    local = result["decision"] != "controls_reproduced"
    count = result["rows"][0]["count"]
    profile = ("官方 3.13 回移分支。源码和测试原样执行。" if result["branch"]=="3.13" else
               "主线兼容实验。仅加载实现时，把两处正则结束符 \\z 映射为 3.12 的 \\Z。原文件与测试未改写。")
    lines = ["# CPython 换行缺陷复验", "",
             "[问题 #139065](https://github.com/python/cpython/issues/139065) · "
             "[维护者修复](https://github.com/python/cpython/commit/"+result["commit"]+")", "",
             profile, "",
             "宽度为 12 时，长单词前恰好占满一行的空格是否应保留？下表用 ␠ 标出空格。"
             "判定使用完整列表，不裁剪空白。", "",
             f"| 实现 | 首行 | T0 旧测试 | T1 修订测试 | 其余 {count-2} 项 |",
             "|---|---|---:|---:|---:|"]
    names = {"B0":"上游原版","B1":"上游修复版","L":"本地候选"}
    for side,name in names.items():
        cells = [r for r in result["rows"] if r["side"]==side and r["iteration"]==1]
        if not cells:
            continue
        observed = cells[1]["observed"][TARGETS[0]]
        first = observed[0].rstrip(" ") + "␠"*(len(observed[0])-len(observed[0].rstrip(" "))) if observed else "（空）"
        other = set(cells[0]["failures"]+cells[1]["failures"]) - set(TARGETS)
        lines.append(f'| {name} | {first} | {cells[0]["passed"]}/{count} | {cells[1]["passed"]}/{count} | '
                     f'{count-2-len(other)}/{count-2} |')
    lines += ["", "每格使用两个不同容器复测，表中按单次统计。两项修改位于 "
              "LongWordTestCase.test_break_long 和 test_max_lines_long。"
              "旧断言与修订语义冲突时，T0 仅用于诊断。", ""]
    if local:
        lines += ["本地候选由 Codex 依据已知问题和测试期望在 B0 上单独修改一行。"
                  "无盲测、自动合并或真实模型质量结论。"
                  "范围仅限 Python 3.12.14 隔离环境内的上游 textwrap 测试模块。", "",
                  "[候选来源与差异](candidate.json) · [本地逐例回执](local.json)", ""]
    lines += ["结论 " + result["decision"], "",
              "[来源、许可与清单](scope.json) · [上游逐例回执](controls.json) · [判定明细](summary.json)", ""]
    return "\n".join(lines).encode()


def execute(out, spec, files, local):
    batch = dict(worker_sha256=WORKER_SHA, runs=[])
    try:
        with benchmark.exclusive():
            runner = docker.DockerRunner()
            runner.confirm_idle()
            probe = batch["probe"] = runner.doctor()
            docker.validate_probe(probe)
            require(probe["status"] == "ready" and runner.ready, "Docker unavailable")
            for side,test,rep in schedule(("L",) if local else ("B0","B1")):
                # No other implementation, tests, labels, or filesystem mounts.
                payload = json.dumps(dict(module=files[side], tests=files[test])).encode()
                require(len(payload) <= docker.PROTOCOL_BYTES, "request exceeds limit")
                execution = runner._run(WORKER,payload).model_dump()
                batch["runs"].append(dict(side=side,test=test,iteration=rep,execution=execution))
                judge(spec,side,test,execution)
            runner.confirm_idle()
        review(spec,batch,local,set())
        return batch
    except (ValueError, KeyError, TypeError, OSError, docker.Unavailable) as exc:
        write_once(out/"failure.json", dict(error=str(exc), partial=batch))
        raise


def _hash(path):
    return sha256(read(path,2**22)).hexdigest()


def publish(root, spec, controls, local=None, proposal=None):
    outcome = summary(spec,controls,local)
    files = {"scope.json":spec,"controls.json":controls,"summary.json":outcome}
    if local is not None:
        files.update({"candidate.json":proposal,"local.json":local})
    for filename,value in files.items():
        write_once(root/filename,value)
    with (root/"report.md").open("xb") as stream:
        stream.write(render(outcome))
    index = {name:_hash(root/name) for name in sorted([*files,"report.md"])}
    write_once(root/"index.json",index)
    return _hash(root/"index.json")


def verify(materials, archive, expect, *, controls_only=False):
    """Reconstruct every cell using the pinned source and the actual isolated receipts."""
    try:
        index = decode_json(pinned(archive,"index.json",expect,8192))
        names = {"scope.json","controls.json","summary.json","report.md"}
        local = "local.json" in index
        if local:
            require(not controls_only, "expected upstream controls only")
            names.update({"candidate.json","local.json"})
        require(set(index)==names and {f.name for f in archive.iterdir()}==names|{"index.json"},
                "incomplete or unexpected archive")
        raw = {k:pinned(archive,k,index[k],2**22) for k in names}
        files = {k:decode_json(v) for k,v in raw.items() if k.endswith(".json")}
        spec, inputs = scope.inspect(materials)
        require(digest(files["scope.json"])==digest(spec), "scope changed")
        if local:
            scope.candidate(inputs["B0"], files["candidate.json"],spec["branch"])
        reconstructed = summary(spec,files["controls.json"],files.get("local.json"))
        require(digest(files["summary.json"]) == digest(reconstructed)
                and raw["report.md"]==render(reconstructed), "report mismatch")
        return reconstructed, files["controls.json"]
    except (KeyError, TypeError, AttributeError, IndexError, RecursionError) as exc:
        raise ValueError("invalid comparison archive") from exc


def dispatch(args):
    if args.action == "verify":
        result,_ = verify(args.materials,args.archive,args.expect)
        return result["decision"],args.expect
    spec, files = scope.inspect(args.materials)
    if args.action in ("scope","seal"):
        if args.action == "seal":
            verify(args.materials,args.archive,args.expect,controls_only=True)
            proposal = scope.proposal(spec["branch"])
            scope.candidate(files["B0"],proposal,spec["branch"])
            name, value = "candidate.json", proposal
        else:
            name, value = "scope.json", spec
        args.out.mkdir(parents=True,exist_ok=False)
        write_once(args.out/name,value)
        return name, _hash(args.out/name)
    local = proposal = None
    if args.action == "controls":
        frozen = decode_json(pinned(args.archive,"scope.json",args.expect))
        require(digest(frozen)==digest(spec),"unapproved scope")
        args.out.mkdir(parents=True,exist_ok=False)
        controls = execute(args.out,spec,files,False)
    else:
        _,controls = verify(args.materials,args.archive,args.expect,controls_only=True)
        proposal = decode_json(pinned(args.candidate,"candidate.json",args.candidate_expect,8192))
        files["L"] = scope.candidate(files["B0"],proposal,spec["branch"])
        args.out.mkdir(parents=True,exist_ok=False)
        local = execute(args.out,spec,files,True)
    require(digest(scope.inspect(args.materials)[0])==digest(spec),"materials changed during run")
    pin = publish(args.out,spec,controls,local,proposal)
    result,_ = verify(args.materials,args.out,pin)
    return result["decision"],pin


def main():
    parser = argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    actions = parser.add_subparsers(dest="action",required=True)
    for name in ("scope","controls","seal","assess","verify"):
        cmd = actions.add_parser(name,allow_abbrev=False)
        cmd.add_argument("--materials",type=Path,required=True)
        if name != "scope":
            cmd.add_argument("archive",type=Path)
            cmd.add_argument("--expect",required=True)
        if name != "verify":
            cmd.add_argument("--out",type=Path,required=True)
        if name == "assess":
            cmd.add_argument("--candidate",type=Path,required=True)
            cmd.add_argument("--candidate-expect",required=True)
    try:
        decision,pin = dispatch(parser.parse_args())
        print(decision,pin)
        return int(decision=="keep_original")
    except (ValueError,OSError,docker.Unavailable,RecursionError) as exc:
        print(f"textwrap case: {exc}",file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

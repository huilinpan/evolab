"""Build local views from checked pipeline evidence. Public HTML has a separate allowlist."""
from difflib import unified_diff
from statistics import median

from evolab.evidence import read_json
from evolab.generation import pipeline_archive

REASONS = {
    "small_input_regression":"小输入退化", "load_regression":"部分负载退化",
    "reliable_speedup":"达到替换条件", "calibration_noise_exceeded":"校准噪声过高",
    "retest_noise_exceeded":"复测噪声过高", "unreliable_interval":"区间证据不足",
    "below_practical_threshold":"收益不足", "verified":"已通过独立验证",
    "budget_exhausted":"提案预算用尽", "runner_unavailable":"隔离环境不可用",
    "no_eligible_candidate":"没有合格候选", "measurement_interrupted":"测量中断",
    "cleanup_failed":"未确认容器清理", "holdout_failed":"独立验证未通过",
    "no_challenger":"没有可比较的候选", "screen_rejected":"筛选未通过",
}


def comparison(record):
    if not record or "statistics" not in record["summary"]:
        return None
    phases = record["summary"]["statistics"]
    stats = phases["retest"]
    loads = []
    for name, data in stats["loads"].items():
        rows = [r for r in record["retest"]["raw"] if r["load"] == name]
        loads.append(dict(name=name, ratio=data["median"], noise=data["relative_iqr"],
                          readings=[[r["incumbent_ns"],r["challenger_ns"]] for r in rows],
                          incumbent_ns=median(r["incumbent_ns"] for r in rows),
                          challenger_ns=median(r["challenger_ns"] for r in rows)))
    return dict(ratio=stats["G"], interval=stats["interval"], loads=loads,
                calibration=phases["calibration"]["order_audit"]["total_pairs"],
                pairs=stats["order_audit"]["total_pairs"],
                minimum=record["protocol"]["min_per_load"], target=record["protocol"]["min_geomean"])


def result(folder, task):
    report = pipeline_archive.verify(folder, task["index_sha256"])
    ledger = report["ledger"]
    if (ledger["run_id"] != task["run_id"] or report["plan_sha256"] != task["digest"]
            or report["status"] != task["status"] or report["requests"]):
        raise ValueError("task binding changed")
    nodes = []
    sources = {}
    for n in report["nodes"]:
        key, parent = n["id"], n["parent_id"]
        source = sources[key] = (folder/n["path"]).read_bytes().decode()
        diff = "".join(unified_diff(sources[parent].splitlines(True),source.splitlines(True),
                                    fromfile=parent,tofile=key)) if parent else None
        nodes.append(dict(id=key, parent_id=parent, action=n["action"], status=n["status"],
                          reused=n.get("reused"), source=source, diff=diff,
                          public=n.get("development",{}).get("development"),
                          holdout=n.get("acceptance",{}).get("holdout"),
                          finding=n.get("review",{}).get("finding")))
    attempts = [dict(stage=r["stage"], units=r["units"], status=r["status"],
                     usage_state=r["usage_state"],
                     elapsed_ms=round((r["end_ns"]-r["start_ns"])/1e6,2) if r["end_ns"] else None)
                for r in ledger["attempts"]]
    events = read_json(folder/"events.json")
    return dict(nodes=nodes, baseline=report["baseline"], recommended=report["recommended"],
                elapsed_ms=round((events[-1]["instant"]-events[0]["instant"])/1e6,2),
                resumes=sum(e["kind"]=="resume" for e in events),
                challenger=report["challenger"], timing=comparison(report["timing"]),
                reason=REASONS.get(report["stop"],"未达到交付或替换条件"), stop=report["stop"],
                requests=report["requests"], replays=report["replays"], spent=ledger["spent"],
                budget=ledger["budget"], attempts=attempts, not_started=len(ledger["not_started"]))


def public_html(view):
    # No project/task IDs, filenames, source, free text, examples, model details or embedded data.
    def number(n):
        if type(n) is not int or not 0 <= n < 10000:
            raise ValueError("invalid counter")
        return str(n)

    def label(key):
        return "无" if key is None else "n"+number(int(key[1:]))

    parts = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width,initial-scale=1">',
             '<title>EvoLab · 离线验证摘要</title>',
             '<style>body{font:16px/1.8 system-ui;margin:6% auto;max-width:44em;padding:1em;color:#183d39}'
             'h2{border-top:1px solid #cededb;padding-top:1em}li{padding:.3em}</style>',
             '<h1>EvoLab · 离线验证摘要</h1><p>人工回放 · Docker 隔离验证 · 仅适用于已测样本</p>',
             '<h2>版本记录</h2><ul>']
    for node in view["nodes"]:
        status = {"verified":"独立验证通过","duplicate":"重复，未重测",
                  "wrong_answer":"公开样例失败"}.get(node["status"],"未通过独立验证")
        parts.append(f'<li>{label(node["id"])}　父版本 {label(node["parent_id"])}　{status}</li>')
    parts.append(f'</ul>首个合格版 {label(view["baseline"])}　最终建议 {label(view["recommended"])}')
    parts.append('<h2>配对测试</h2>')
    t = view["timing"]
    if t:
        low, high = map(float,t["interval"])
        parts.append(f'综合比值 {float(t["ratio"]):.3f}×，区间 {low:.3f} 至 {high:.3f}。'
                     f'校准 {number(t["calibration"])} 对，复测 {number(t["pairs"])} 对。'
                     '比值大于 1 表示挑战版更快。<ul>')
        for row in t["loads"]:
            name = {"small_guard":"小输入保护","repeated":"重复输入","distinct":"不同输入"}.get(row["name"],"代表负载")
            parts.append(f'<li>{name}　{float(row["ratio"]):.3f}×</li>')
        parts.append('</ul>')
    else:
        parts.append('未测量，无法判断性能收益。')
    parts.append('<p>'+REASONS.get(view["stop"],"未达到交付或替换条件")+'</p>')
    parts.append(f'<h2>提案预算</h2>{number(view["spent"])} / {number(view["budget"])}'
                 f'　回放 {number(view["replays"])} 次　模型请求 {number(view["requests"])} 次</html>')
    return "".join(parts)

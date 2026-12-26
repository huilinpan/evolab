"""Self-contained UTF-8 review page. No external assets, scripts or executable links."""
from html import escape

from evolab.contracts import digest

VERDICTS = dict(recommend_review="建议人工复核", rejected="拒绝候选",
                inconclusive="证据不足，保留原版", keep_original="保留原版")
REASONS = dict(noise_stop="同版控制超出噪声范围，尚未比较候选速度。",
               guard_regression="至少一组保护负载退化超过 5%。",
               function_insufficient="函数加速或其区间未达标。",
               report_insufficient="已加载入口的加速或其区间未达标。",
               overall_insufficient="四组综合加速或其区间未达标。",
               no_matching_hotspot="指定目标没有形成唯一的首要热点。",
               tests_failed="测试没有全部通过，或测试清单发生变化。",
               oracle_mismatch="返回值与独立预期不一致。",
               edge_behavior_changed="边界行为不一致。",
               workload_mismatch="入口结果偏离预期。", worker_error="隔离执行发生异常。",
               runner_unavailable="本地隔离环境未就绪。请检查引擎、固定镜像和容器状态。",
               cleanup_unverified="无法核实回收，已停止后续派发。",
               measurement_failure="测量中断，已保留当次记录。", timeout="执行超时，已停止派发。")
PHASES = dict(calibration="同版控制", screen="候选初筛", retest="独立复测")
STAGES = dict(tests="项目测试", profile="热点采样", contract="行为核验", workload="入口核验")
CSS = """
*{box-sizing:border-box}body{margin:0;background:#f4f6f8;color:#142e38;font:15px/1.65 system-ui,sans-serif;
font-variant-numeric:tabular-nums;overflow-wrap:anywhere}main{max-width:1020px;margin:auto;padding:26px 4%}
nav,summary,.line{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
nav{margin-bottom:20px}nav b{letter-spacing:.05em;font-size:19px}a{color:#08655c;text-underline-offset:4px}
header,section{border:1px solid #dbe4e7;border-radius:15px;padding:22px 26px;margin-bottom:16px;background:white}
header{background:#123642;color:#fff;border:0}header a,header small{color:#c5ece4}h1,h2,h3,p{margin:6px 0}
h1{color:#b3f1cf;font-size:clamp(24px,4vw,34px)}.stop h1{color:#ffdc9a}h2{font-size:19px}h3{font-size:16px}
small,.muted{color:#526a75;font-size:13px}.line,details{padding:10px 0;border-top:1px solid #e1e9ed}
summary{cursor:pointer;list-style:none}summary::before{content:'+';color:#0d7668}details[open] summary::before{content:'−'}
summary b{margin-right:auto}code,pre{font:13px/1.7 Consolas,monospace}pre{overflow:auto;background:#112e37;
color:#ebf1f2;border-radius:8px;padding:15px;max-height:32em}.plus{color:#98f5c5}.minus{color:#ffb9a6}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}.grid section{min-width:0}
em{font-style:normal;color:#08655c;font-weight:650}.bad{color:#9f3e10}strong{display:block}
article{padding:12px 0}.bar{height:5px;background:#e0eaed;border-radius:3px;margin:5px 0 12px}
.bar div{border-radius:3px;height:100%;background:#188777}
@media(max-width:760px){.grid{display:block}main{padding:16px 3%}section,header{padding:16px}summary small{flex-basis:100%}}
"""


def gates(result):
    rows, rank = [], []
    for step in result["steps"]:
        name = ("原版" if step["side"] == "baseline" else "候选") + " · " + STAGES[step["action"]]
        if "tests_run" in step:
            name += f'　{step["tests_run"] if step["tests_run"] is not None else "?"} 项'
        state = '<em>通过</em>' if not step["reason"] else '<a class="bad" href="#diff">停止 · 查看补丁</a>'
        rows.append(f'<div class="line"><a href="{step["receipt"]}">{name}</a>{state}</div>')
        if step.get("location"):
            rows.append(f'<code>首个差异　{escape(step["location"])}（下标从 0 起）</code>')
        for test in step.get("missing_success", []):
            rows.append(f'<p class="bad">未记录通过　{escape(test)}</p>')
        for i, row in enumerate(step.get("ranking", []), 1):
            width = 100 * row["cumulative_ns"] / max(1, step["ranking"][0]["cumulative_ns"])
            rank.append(f'<strong>{i:02}　{".".join(row["target"])}</strong>'
                        f'<small>{row["calls"]:,} 次　累计 {row["cumulative_ns"]/1e6:.3f} ms　'
                        f'自身 {row["own_ns"]/1e6:.3f} ms</small>'
                        f'<div class="bar"><div style="width:{width:.2f}%"></div></div>')
    return ("".join(rows) or "未派发", "".join(rank) or "没有可用的热点数据。")


def interval(item):
    return "　95% 区间 " + " – ".join(f"{v:.3f}×" for v in item["interval"]) if "interval" in item else ""


def series(plan, result):
    sections = []
    for key, data in result["phases"].items():
        rows = []
        for i, name in enumerate(plan["loads"]):
            load = data["loads"][name]
            raw = " · ".join(f"{v:.4f}×" for v in load["ratios"])
            label = ("主路径" if i < 2 else "保护") + " / " + plan["contract"]["labels"][i]
            rows.append(f'<details><summary><b>{label}</b><em>{load["median"]:.3f}×</em>'
                        f'<small>相对 IQR {load["relative_iqr"]:.1%}{interval(load)}</small></summary>'
                        f'<code>{raw}</code></details>')
        sections.append(f'<article><h3><a href="{key}.json">{PHASES[key]}</a>　几何均值 {data["G"]:.3f}×'
                        f'<small>{interval(data)}</small></h3>{"".join(rows)}</article>')
    if "failed_phase" in result:
        key = result["failed_phase"]
        sections.append(f'<a class="bad" href="{key}.json">{PHASES[key]}中止 · {escape(result["failure"])}</a>')
    return "".join(sections) or "没有配对计时记录。"


def render(plan, result, exports):
    meta, status, reason = plan["contract"], result["status"], result["reason"]
    target = ".".join(meta["target"])
    rows, rank = gates(result)
    method = {"rule": "离线规则", "manual": "手写函数", "historical_model": "历史模型",
              "synthetic": "合成演练"}[plan["origin"]]
    message = REASONS.get(reason, reason) if reason else "正确性和复测均达到本机观察判据，仍需人工审查。"
    cleanup = {True: "已核实回收", False: "回收未核实", None: "没有执行回执"}[result["cleanup_verified"]]
    diff = []
    for line in exports["patch.diff"].decode().splitlines():
        style = {"+": "plus", "-": "minus"}.get(line[:1], "")
        diff.append(f'<span class="{style}">{escape(line)}</span>')
    patch = "\n".join(diff)
    tests = "<br>".join(escape(k) for k in meta["test_ids"])
    if plan["project"] == "orders":
        scope = f'{len(meta["contract_cases"])} 组订单输入，独立计数与完整报表。'
        license_links = ""
    else:
        scope = f'0–4,999 的编码及大小写解析，另比对 {meta["edge_count"]} 次边界行为。'
        license_links = ' · <a href="COPYRIGHT.txt">版权</a> · <a href="LICENSE.txt">ZPL 2.1</a>'
    hashes = "".join(f'<p>{label}　<code>{result["rollback"][k]}</code></p>'
                     for k, label in (("before", "应用前"), ("applied", "应用后"), ("restored", "撤销后")))
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>EvoLab · {meta["version"]} 仓库验证</title><style>{CSS}</style><main>
<nav><b>EvoLab　/　仓库验证</b><span>{meta["version"]}　·　本机工程观察</span></nav>
<header class="{'ok' if not reason else 'stop'}"><small>{method}　·　{target}　→　{".".join(plan["entry"])}</small>
<h1>{VERDICTS[status]}</h1><p>{escape(message)}</p><small>{escape(reason or "recommend_review")}　·　{cleanup}　·　未写回</small>
<p><a href="#diff">查看补丁</a>　<a href="#pairs">配对结果</a>　<a href="result.json">原始判定</a></p></header>
<div class="grid"><section><h2>01　原版热点</h2><p class="muted">按累计耗时排序，限已登记函数。</p>{rank}
<h3>修改理由</h3><p>{escape(plan["reason"])}</p></section>
<section><h2>02　隔离验证</h2><p class="muted">{scope}</p>{rows}
<details><summary>计划测试清单 · {len(meta["test_ids"])} 项</summary><code>{tests}</code></details></section></div>
<section id="pairs"><h2>03　配对结果</h2><p class="muted">展开查看每对原版耗时 ÷ 对照耗时，超过 1 表示对照更快。
同版控制使用两份原版。计时含容器往返和编解码，入口已加载。复测区间来自 2,000 次重采样。</p>{series(plan,result)}
<details><summary>查看判据</summary>同版各组中位数 0.90–1.10，相对 IQR 不超过 25%。复测两条主路径及四组几何均值均须达到 1.10× 且区间下界大于 1，所有负载至少 0.95×。不计入正式研究。</details></section>
<section id="diff"><h2>04　临时副本与撤销</h2><a href="patch.diff" download>导出差异</a> ·
<a href="replacement.txt">原提案</a>{license_links}<pre>{patch}</pre>{hashes}</section>
<footer><a href="plan.json">项目合同</a> · <a href="environment.json">环境回执</a>
<p>结果摘要　<code>{digest(result)}</code></p></footer></main></html>""".encode()

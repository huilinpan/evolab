"""Portable, script-free patch review and optional read-only local downloads."""
from hashlib import sha256
from html import escape

from evolab import multifile_patch as patch, project_import as imp
from evolab.evidence import decode_json
from evolab.project_scope import require

FILES = patch.FILES | {"receipts.json","report.json","plan.json","report.html"}
LABELS = {"recommend_review":"建议人工评审","keep_original":"保留原版","inconclusive":"证据不足，保留原版",
          "rejected":"验证未通过","functional_only":"功能通过，性能未测量"}
REASONS = {
    "reliable_entry_speedup":"函数、业务入口和保护负载均通过预设门槛。",
    "entry_speedup_insufficient":"业务入口未达到可靠收益门槛，函数加速不能代替入口表现。",
    "function_speedup_insufficient":"函数直测未达到可靠收益门槛。",
    "guard_regression":"保护负载退化，未达到替换条件。",
    "overall_speedup_insufficient":"综合比值或置信区间未达标。",
    "no_stable_failure":"旧版未能稳定复现预期偏差。",
    "calibration_noise_exceeded":"同版校准波动过大，无法确认性能收益。",
    "retest_noise_exceeded":"交替复测波动过大，无法确认性能收益。",
    "not_measured":"未提供比较负载，无法判断性能影响。",
    "measurement_failure":"计时或清理失败，未获得完整有效读数。",
    "runner_unavailable":"本机隔离环境未就绪。"}
LOAD_LABELS = {"function":"函数直测","report":"业务入口","sparse_queries":"稀疏查询保护","repeated_queries":"重复查询保护"}

STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f3f7f6;color:#193b39;font:15px/1.65 system-ui,'Microsoft YaHei',sans-serif;overflow-wrap:anywhere}
main{width:min(1080px,93%);margin:auto;padding:22px 0 54px}
header,nav,.row,.metric,.links{display:flex;align-items:center;gap:15px;flex-wrap:wrap}
header,.row,.metric{justify-content:space-between}
header{padding:0 0 20px;font-weight:700}
strong{font-size:23px;letter-spacing:-.7px}strong i{color:#008366;font-style:normal}
h1,h2,p{margin:0 0 9px}h1{font-size:clamp(23px,3.1vw,34px);line-height:1.3}h2{font-size:19px}
article,section{background:white;padding:24px;border:1px solid #d8e3df;border-radius:15px;margin-bottom:16px;min-width:0}
article{background:#113d39;color:white;border:0}article small{color:#b7dcd4}article p{color:#d5eae4}
small,.muted{color:#526c69;font-size:13px}a,summary{color:#096e5a;font-weight:620}
nav{gap:20px}a{text-decoration:none}a:hover{text-decoration:underline}
:focus-visible{outline:3px solid #249dc4;outline-offset:3px}
.links a{background:#e3fff2;color:#103e3a;border-radius:8px;padding:7px 12px;font-size:14px}
.links{gap:8px;margin-top:15px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.row,.metric{padding:10px 0;border-top:1px solid #e4ebe9}
.row{gap:7px} .row span{min-width:0}
.metric b{font-size:18px;font-variant-numeric:tabular-nums}
em{font-size:12px;font-style:normal;font-weight:650;display:inline-block;padding:3px 9px;border-radius:6px}
.ok{background:#dff6ed;color:#086450}.warn{background:#fff0d5;color:#804108}
code,pre{font:14px/1.65 Consolas,monospace}
pre{overflow:auto;background:#0f2e32;color:#c9dbdc;padding:18px;border-radius:11px;white-space:pre-wrap;word-break:break-word}
.plus{color:#92f1bc}.minus{color:#ffb6a8}.marker{color:#91cbee}
summary{cursor:pointer}details{margin:12px 0}
.hash{font-size:12px;color:#526c69;word-break:break-all}
@media(max-width:720px){.grid{display:block}section,article{padding:16px}header{gap:6px}nav{gap:13px}code,pre{font-size:12px}pre{padding:11px}.links a{padding:7px 8px}.row{font-size:14px}}
"""


def code(text):
    def color(line):
        css = "plus" if line.startswith("+") else "minus" if line.startswith("-") else "marker" if line.startswith("@") else ""
        return f'<span class="{css}">{escape(line)}</span>'
    return '<pre tabindex="0">'+"\n".join(color(s) for s in text.splitlines())+'</pre>'


def render(plan,result,bundle,forward,backward,*,online=False):
    verdict = result["decision"]
    reason = REASONS.get(result["reason"],result["reason"])
    html = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width,initial-scale=1">',
            '<title>EvoLab · 补丁评审</title>',f'<style>{STYLE}</style><main>',
            '<header><strong><i>◢</i> EvoLab</strong><nav><a href="#scope">变更范围</a>'
            '<a href="#checks">验证记录</a><a href="#diff">代码差异</a><a href="#undo">撤销</a></nav></header>',
            '<article><small>补丁评审　/　人工提案　·　原件未改写</small>',
            f'<h1>{LABELS[verdict]}</h1><p>{escape(reason)}</p>',
            f'<small>入口　{escape(plan["entry"])}　·　{len(bundle["edit"])} 个修改　·　'
            f'{len(bundle["add"])} 个新增　·　模型请求 0 次</small>']
    if online:
        html.append('<div class="links"><a href="/patch-review/bundle.json" download>补丁清单 ↓</a>'
                    '<a href="/patch-review/forward.diff" download>正向差异 ↓</a>'
                    '<a href="/patch-review/reverse.diff" download>反向差异 ↓</a></div>')
    html.append('</article><div class="grid"><section id="scope"><h2>影响文件</h2>')
    for kind,tag in (("edit","修改"),("add","新增")):
        for name in bundle[kind]:
            html.append(f'<div class="row"><code>{escape(name)}</code><em class="ok">{tag}</em></div>')
    html.append('<details><summary>受保护文件与原测试</summary>')
    for item in plan["protected"]+plan["tests"]:
        html.append(f'<div><code>{escape(item)}</code></div>')
    html.append('</details></section><section><h2>风险与边界</h2>'
                '<p>新增调用可能改变边界输入和运行成本。检查新模块名、重复输入、空值和调用方兼容性。</p>'
                '<p>验证只覆盖指定样本和原测试。计时包含容器通信和结果传输。未测量峰值内存。</p>'
                '<small>仅限本地评审。差异包含源代码，请勿公开原始材料。</small></section></div>'
                '<div class="grid"><section id="checks"><h2>隔离验证</h2>')
    actions = {"tests":"原测试","issue":"新增验收","repeat":"独立复现","control":"正常对照"}
    for step in result["checks"]:
        name = actions.get(step["action"],step["action"].replace("extra-","额外验收 "))
        side = "原版" if step["side"]=="baseline" else "候选"
        status = {"expected_failure":"预期失败","passed":"通过","failed":"失败"}[step["status"]]
        css = "ok" if status=="通过" else "warn"
        html.append(f'<div class="row"><span>{side} · {escape(name)}</span>'
                    f'<small>{step["elapsed_ns"]/1e6:.1f} ms</small><em class="{css}">{status}</em></div>')
    clean = "清理已确认" if result["cleanup_verified"] else "清理未确认"
    html.append(f'<p class="muted">{result["containers"]} 个工作容器 · {clean} · {result["unstarted"]} 步未启动</p>'
                '<small>禁用网络 · 根文件系统只读 · 1 CPU · 512 MiB · 32 个进程 · 单次请求上限 10 秒</small>'
                '</section><section id="timing"><h2>配对复测</h2>')
    timing = result["timing"]
    if not timing:
        html.append("<p>未测量或缺少完整记录。</p>")
    else:
        html.append('<p>原版耗时 ÷ 候选耗时。低于 1 表示变慢。</p>')
        for key,label in LOAD_LABELS.items():
            data = timing["retest"]["loads"][key]
            lo,hi = timing["intervals"][key]
            html.append(f'<div class="metric"><span>{label}</span><b>{data["median"]:.3f}×</b></div>'
                        f'<small>95% 区间 {lo:.3f} – {hi:.3f} · 相对四分位距 {data["relative_iqr"]:.1%}</small>')
        html.append('<p class="muted">同版校准与交替复测各 40 对。函数与入口各需达到 1.10×，保护负载不低于 0.95×。</p>')
    html.append('</section></div><section id="diff"><h2>正向差异</h2>'+code(forward))
    html.append('<details id="undo"><summary>查看反向差异与撤销方式</summary>'
                '<p>在干净副本上使用 apply-copy。使用 undo-copy 从应用后的副本生成还原目录，'
                '核对每个文件的原始摘要。发现快照变化即停止，不覆盖已有目录。</p>'+code(backward)+'</details></section>')
    html.append('<section><h2>核对交付材料</h2>')
    for key,label in (("inventory_sha256","原始快照清单"),("bundle_sha256","补丁清单"),("cases_sha256","验收样本")):
        html.append(f'<div>{label}</div><code class="hash">{escape(plan[key])}</code>')
    html.append('</section></main></html>')
    return "".join(html).encode()


def export(plan,report,receipt,bundle,files,trial):
    data = patch.artifacts(bundle,files,trial)
    data.update({"plan.json":patch.encode(plan),"report.json":patch.encode(report),
                 "receipts.json":patch.encode(receipt)})
    data["report.html"] = render(plan,report,bundle,data["forward.diff"].decode(),data["reverse.diff"].decode())
    return data


def load(path,token):
    path = imp.checked(path)
    require({p.name for p in path.iterdir()}==FILES|{"index.json"},"unexpected review files")
    index = imp.read(path/"index.json")
    require(sha256(index).hexdigest()==token,"review index changed")
    data = {key:imp.read(path/key,64*1024*1024 if key=="receipts.json" else 4*1024*1024) for key in FILES}
    require(index==patch.encode(patch.hashes(data)),"review files changed")
    return data


def online(data):
    try:
        plan,report,bundle = [decode_json(data[k+".json"]) for k in ("plan","report","bundle")]
        return render(plan,report,bundle,data["forward.diff"].decode(),data["reverse.diff"].decode(),online=True)
    except (TypeError,KeyError,AttributeError,IndexError,OverflowError) as exc:
        raise ValueError("invalid patch review") from exc


def mount(app,path,token):
    from fastapi import HTTPException
    from fastapi.responses import HTMLResponse,Response
    path = imp.checked(path)
    online(load(path,token))

    def verified():
        try:
            return load(path,token)
        except (ValueError,OSError,RecursionError) as exc:
            raise HTTPException(409,"评审材料已变化，已停止展示和下载") from exc

    @app.get("/patch-review")
    def page():
        return HTMLResponse(online(verified()))

    @app.get("/patch-review/{filename}")
    def download(filename: str):
        if filename not in patch.FILES:
            raise HTTPException(404,"未知文件")
        return Response(verified()[filename],media_type="application/octet-stream",
                        headers={"Content-Disposition":f'attachment; filename="{filename}"'})

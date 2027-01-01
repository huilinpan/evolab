"use strict";
const $=s=>document.querySelector(s);
const safe=x=>String(x).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const json=x=>safe(JSON.stringify(x));
const statuses={needs_clarification:"待补充",unsupported:"已拒绝",awaiting_confirmation:"待确认",running:"执行中",
    verified:"验证通过",blocked:"未通过",paused:"已暂停",cancelled:"已取消",failed:"启动失败",interrupted:"已中断",
    timeout:"已超时",duplicate:"重复版本",wrong_answer:"结果错误",development_passed:"仅公开样例通过",
    holdout_failed:"独立验证失败",invalid_source:"静态检查未通过",runner_unavailable:"隔离环境不可用"};
const label=s=>statuses[s]||safe(s);
const stages={plan:"规划",confirm:"确认",generate:"生成",repair:"修复",search:"派生",development:"公开样例",
    accept:"独立验证",screen:"筛选",review:"审查",selection:"选择",comparison:"配对测试",delivery:"交付"};
const examples=[
    ["连续计数","按原顺序统计每段连续相同的整数，返回编号与次数。","runs"],
    ["字符串去重","按首次出现顺序对字符串去重。","unique"],
    ["合并区间","合并闭区间，按左端点升序返回。","intervals"],
    ["补充条件","字符串去重","question"]
];
let catalog,project="",current=null,epoch=0,timer,busy=false;
const route=()=>"/projects/"+project+"/tasks";
const url=()=>route()+"/"+current.id;
const can=()=>catalog.allow_run?"":"disabled";
const error=e=>{ $("#notice").hidden=false;$("#notice").textContent=e.message };
async function api(path="",body){
    const r=await fetch("/api/workspace"+path,body===undefined?{}:{
        method:"POST",headers:{"Content-Type":"application/json","X-EvoLab":"offline"},body:JSON.stringify(body)});
    const x=await r.json();
    if(!r.ok)throw Error(typeof x.detail==="string"?x.detail:"请检查输入内容或本地服务。");
    return x;
}
function sidebar(){
    const p=catalog.projects.find(p=>p.id===project);
    $("#mode").textContent=catalog.allow_run?"本机执行 · 离线":"本机只读";
    $("#project").innerHTML=catalog.projects.map(x=>`<option value="${x.id}">${safe(x.name)}</option>`).join("")||
        '<option value="">我的实验</option>';
    $("#project").value=project;
    $("#newProject").disabled=!catalog.allow_run;
    $("#tasks").innerHTML=(p?.tasks||[]).map(t=>`<button data-task="${t.id}" aria-pressed="${t.id===current?.id}">
        <span>${safe(t.requirement)}</span><small>${label(t.status)} · 第 ${Number(t.revision)} 版</small></button>`).join("")||
        '<p class="muted">暂无任务。提交需求后，你可以从这里继续查看进度。</p>';
}
function compose(){
    $("#main").innerHTML=`<div class="kicker">PYTHON　/　离线回放</div>
    <h1>用中文描述一个函数</h1>
    <p>先核对函数签名、边界条件和样例。确认后，在 Docker 中检查生成的代码。</p>
    ${catalog.allow_run?"":'<p class="note">当前为只读模式。可查看已有任务和下载报告。要创建任务，请在本机用 <code>evolab serve --allow-run</code> 启动。</p>'}
    <section class="compose"><label for="requirement">函数需求</label>
    <textarea id="requirement" rows="4" maxlength="1024" placeholder="例如，按首次出现顺序对字符串去重。" ${can()}></textarea>
    <div class="row"><span class="muted">只使用本地规则和人工回放</span><button class="primary" id="draft" ${can()}>生成规格　→</button></div></section>
    <h2>从示例开始</h2><div class="samples">${examples.map(([name,text,kind],i)=>
    `<button data-sample="${i}" ${can()}><b>${name}</b><small>${safe(text)}</small><span aria-hidden="true">↗</span></button>`).join("")}</div>
    <p class="muted">仅识别以上三条完整需求。试试“补充条件”查看澄清流程。自定义条件、文件和网络操作会被拒绝。</p>`;
}
function preview(t){
    return `<section><h2>核对规格</h2><pre>${safe(t.signature)}</pre>
    <ul>${t.assumptions.map(a=>`<li>${safe(a)}</li>`).join("")}<li>不修改输入，不访问外部资源。</li></ul>
    <h3>公开样例</h3>${t.examples.map(x=>`<pre class="light">${json(x.inputs)} → ${json(x.expected)}</pre>`).join("")}
    <details><summary>规格摘要 · SHA-256</summary><code>${safe(t.digest)}</code></details></section>`;
}
function confirmation(t){
    return preview(t)+`<section><h2>执行设置</h2>
    <label class="option"><input type="checkbox" id="repair" checked ${can()}>审查后按公开反例自动修复</label>
    ${t.kind==="unique"?`<label class="option"><input type="checkbox" id="optimize" ${can()}>采样、派生与配对实测（需开启修复，至少 5 份额度）</label>`:""}
    <label class="option"><input type="checkbox" id="pause" ${can()}>规划登记后暂停，稍后继续</label>
    <div class="row"><label for="budget">提案预算 <input type="number" id="budget" min="1" max="64" value="16" ${can()}></label>
    <button class="primary" id="start" ${can()}>确认规格并运行</button></div>
    <p class="muted">回放固定候选。未运行时，正确性与性能均未验证。</p></section>`;
}
function taskBody(t){
    if(t.result)return results(t);
    if(t.status==="awaiting_confirmation")return confirmation(t);
    if(t.reason||t.question)return `<section><h2>${t.reason?"需求超出当前范围":"还需补充一个条件"}</h2>
        <p>${safe(t.reason||t.question)}</p><p class="muted">未生成代码，未启动验证。</p>
        <label for="answer">修订后的完整需求</label><textarea rows="3" id="answer" maxlength="1024" ${can()}>${safe(t.suggestion||"")}</textarea>
        <button class="primary" id="revise" ${can()}>重新生成规格</button></section>`;
    const live=t.status==="running", retry=["interrupted","timeout"].includes(t.status);
    const msg=live?"正在执行本地流水线。取消后会在安全检查点停止。":retry?
        "执行未完成。重试可能再次占用提案预算，请检查本机 Docker 状态。":t.status==="paused"?
        "规划已登记，恢复将沿用原有预算和配置。":"未完成交付，请新建任务。";
    return `<section role="status"><h2>${label(t.status)}</h2><p>${msg}</p>
        ${live?`<button id="cancel" ${can()}>取消运行</button>`:retry||t.status==="paused"?
        `<button class="primary" id="resume" ${can()}>${retry?"同意重试并恢复":"继续运行"}</button>`:""}</section>`+preview(t);
}
function render(){
    sidebar();
    if(!current){compose();return}
    const t=current;
    $("#main").innerHTML=`<div data-status="${safe(t.status)}" class="kicker">规则规划 · 离线回放　/　第 ${Number(t.revision)} 版　/　${label(t.status)}</div>
    <h1>${safe(t.requirement)}</h1>
    ${t.history.length?`<details><summary>需求修订记录</summary>${t.history.map(h=>`<p>${label(h.status)} · ${safe(h.requirement)}<br>${safe(h.question||h.reason||"")}</p>`).join("")}</details>`:""}
    ${t.run_id?`<p class="muted">运行 ID　<code>${safe(t.run_id)}</code></p>`:""}${taskBody(t)}`;
    if(t.result?.nodes.length)selectVersion(t.result.recommended||"n0");
}
function measurements(v){
    const t=v.timing;
    if(!t)return '<p>未测量，无法判断性能收益。</p>';
    const names={small_guard:"小输入保护",repeated:"重复输入",distinct:"不同输入"};
    return `<p>${safe(v.baseline)} 对比 ${safe(v.challenger)} · 校准 ${t.calibration} 对，交替复测 ${t.pairs} 对</p>
    <div class="metric">${t.ratio.toFixed(3)}× <small>综合比值 · 区间 ${t.interval.map(x=>x.toFixed(3)).join(" – ")}</small></div>
    <p>首个合格版耗时 ÷ 挑战版耗时。大于 1 表示挑战版更快。综合门槛 ${t.target}，单项下限 ${t.minimum}。</p>
    ${t.loads.map(x=>`<div class="load"><div class="row"><b>${names[x.name]||safe(x.name)}</b>
    <strong class="${x.ratio<t.minimum?"bad":""}">${x.ratio.toFixed(3)}×</strong></div>
    <div class="bar"><i style="width:${100*x.ratio/Math.max(1,...t.loads.map(x=>x.ratio))}%"></i></div>
    <small>批次耗时中位数　${(x.incumbent_ns/1000).toFixed(1)} → ${(x.challenger_ns/1000).toFixed(1)} µs　相对四分位距 ${(100*x.noise).toFixed(1)}%</small>
    <details><summary>查看配对耗时（µs）</summary><pre class="light">合格版　　挑战版\n${x.readings.map(row=>row.map(ns=>(ns/1000).toFixed(2).padStart(9)).join(" ")).join("\n")}</pre></details></div>`).join("")}`;
}
function results(t){
    const v=t.result,endpoint="/api/workspace"+url();
    const tree=parent=>v.nodes.filter(n=>n.parent_id===parent).map(n=>
        `<li><button data-node="${n.id}" aria-pressed="false">
        <b>${n.id} · ${stages[n.action]}</b>
        <small>${n.id==="n0"?"首稿 · ":""}${n.parent_id?"来自 "+n.parent_id+" · ":""}${label(n.status)}
        ${n.reused?" · 复用 "+safe(n.reused):""}</small>
        ${n.id===v.baseline?"<em>首个合格</em>":""}${n.id===v.recommended?"<em>最终建议</em>":""}</button>
        ${v.nodes.some(c=>c.parent_id===n.id)?"<ul>"+tree(n.id)+"</ul>":""}</li>`).join("");
    return `<section class="decision"><div class="row"><div><h2>${v.recommended?"建议采用 "+v.recommended:"没有可交付版本"}</h2>
    <p>${safe(v.reason)} · 结论仅适用于已测范围</p></div><div class="actions">
    <a class="btn" id="report" download href="${endpoint}/report">导出公开报告</a>
    ${v.recommended?`<a class="btn primary" id="solution" download href="${endpoint}/solution">下载代码 ↓</a>`:""}</div></div></section>
    <section><h2>版本与审查</h2><div class="versions">
    <ul id="versions" data-recommended="${v.recommended||""}">${tree(null)}</ul>
    <div id="selected" aria-live="polite"></div></div></section>
    <div class="pair"><section id="timing"><h2>性能比较</h2>${measurements(v)}</section>
    <section id="cost"><h2>提案预算</h2><div class="metric">${v.spent} / ${v.budget}</div>
    <p>回放 ${v.replays} 次 · 模型请求 ${v.requests} 次 · 未启动 ${v.not_started} 次</p>
    <p>执行至封存 ${(v.elapsed_ms/1000).toFixed(2)} 秒（含暂停） · 恢复 ${v.resumes} 次</p>
    <small>人工回放无模型费用，Token 用量不适用。各阶段记录墙钟耗时，验证和计时不占提案额度。</small>
    <details><summary>查看 ${v.attempts.length} 条结算明细</summary>
    ${v.attempts.map(a=>`<div class="row ledger"><span>${stages[a.stage]||safe(a.stage)} · ${a.status==="done"?"完成":safe(a.status)}</span>
    <span>${a.elapsed_ms===null?"未结算":a.elapsed_ms+" ms"} · ${a.units} 份</span></div>`).join("")}</details></section></div>
    <details><summary>查看确认过的规格</summary>${preview(t)}</details>`;
}
function selectVersion(id){
    const n=current.result.nodes.find(x=>x.id===id);
    document.querySelectorAll("[data-node]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.node===id)));
    const cases=t=>t?.total?t.passed+"/"+t.total:"未验证";
    const f=n.finding;
    const diff=n.diff?.split("\n").map(l=>`<span class="${l.startsWith("+")?"add":l.startsWith("-")?"del":""}">${safe(l)}</span>`).join("\n");
    $("#selected").innerHTML=`<h3>${n.id}　${label(n.status)}</h3>
    <p>公开样例 ${cases(n.public)}　独立样本 ${cases(n.holdout)}</p>
    ${f?`<div class="note" id="finding"><b>公开反例已复现 · 第 ${Number(f.line_hint)} 行附近</b>
    <pre class="light">输入　${json(f.case.inputs)}\n期望　${json(f.case.expected)}\n实际　${json(f.case.actual)}</pre></div>`:""}
    <pre tabindex="0">${safe(n.source)}</pre>
    ${n.parent_id?`<h3>相对 ${n.parent_id} 的差异</h3><pre tabindex="0" id="diff">${diff||"无变化"}</pre>`:""}`;
}
async function refresh(id=""){
    const token=++epoch;
    clearTimeout(timer);
    const data=await api();
    if(token!==epoch)return;
    catalog=data;
    if(!data.projects.some(p=>p.id===project))project=data.projects[0]?.id||"";
    const next=id?await api(route()+"/"+id):null;
    if(token!==epoch)return;
    const polling=current?.id===id&&current?.status==="running"&&next?.status==="running";
    current=next;
    if(!polling)render();
    if(current)document.querySelector('#tasks [aria-pressed="true"]')?.scrollIntoView({block:"nearest",inline:"nearest"});
    if(current?.status==="running")timer=setTimeout(()=>refresh(id).catch(error),850);
}
async function action(b){
    const d=b.dataset;
    if(d.task)return refresh(d.task);
    if(d.node)return selectVersion(d.node);
    if(d.sample){
        $("#requirement").value=examples[d.sample][1];
        $("#requirement").focus();
        return;
    }
    const value=id=>{
        const v=$(id).value.trim();
        if(!v||v.includes("\n"))throw Error("请填写单行文字。");
        return v;
    };
    switch(b.id){
        case "newProject": $("#create").showModal();return;
        case "dismiss": $("#create").close();return;
        case "newTask": return refresh();
        case "draft":{
            const requirement=value("#requirement");
            if(!project)project=(await api("/projects",{name:"我的实验"})).id;
            return refresh((await api(route(),{requirement})).id);
        }
        case "revise": await api(url()+"/revise",{previous:current.digest,answer:value("#answer")});break;
        case "start":{
            if(!$("#budget").reportValidity())return;
            const optimize=!!$("#optimize")?.checked;
            const budget=Number($("#budget").value);
            if(optimize&&budget<5)throw Error("请为完整比较预留至少 5 份额度。");
            await api(url()+"/start",{confirm:current.digest,repair:$("#repair").checked,optimize,budget,pause:$("#pause").checked});
            break;
        }
        case "cancel": await api(url()+"/cancel",{});break;
        case "resume": await api(url()+"/resume",{retry:current.status!=="paused"});break;
        default:return;
    }
    return refresh(current.id);
}
async function handle(fn){
    if(busy)return;
    busy=true;
    $("#notice").hidden=true;
    try{await fn()}catch(e){error(e)}finally{busy=false}
}
document.addEventListener("click",event=>{
    const b=event.target.closest("button");
    if(b&&!b.disabled&&!(b.form&&b.type==="submit"))handle(()=>action(b));
});
$("#projectForm").onsubmit=e=>{
    e.preventDefault();
    handle(async()=>{
        const p=await api("/projects",{name:$("#name").value});
        project=p.id;
        $("#create").close();
        $("#name").value="";
        await refresh();
    });
};
$("#project").onchange=e=>handle(()=>{project=e.target.value;return refresh()});
document.addEventListener("change",e=>{
    if(e.target.id==="optimize"&&e.target.checked)$("#repair").checked=true;
    if(e.target.id==="repair"&&!e.target.checked&&$("#optimize"))$("#optimize").checked=false;
});
refresh().catch(error);

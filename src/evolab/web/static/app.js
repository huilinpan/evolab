const $=s=>document.querySelector(s);
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const paths={
 plus:'M12 5v14M5 12h14',x:'M6 6l12 12M18 6L6 18',check:'M5 12l4 4L19 6',
 shield:'M12 2L3 6v6q1 7 9 10 8-3 9-10V6z M8 12l3 3 5-6',
 download:'M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5',copy:'M8 8h12v12H8zM5 16H3V3h13v2',
 trend:'M3 18l7-7 4 4 7-9m-6 0h6v6',next:'M9 6l6 6-6 6',branch:'M6 3v18M6 9q0 8 11 8v-5M14 9a3 3 0 1 0 6 0 3 3 0 1 0-6 0M3 5a3 3 0 1 0 6 0 3 3 0 1 0-6 0',
 clock:'M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0M12 6v6l4 2',
 list:'M4 6h2m4 0h10M4 12h2m4 0h10M4 18h2m4 0h10',
 trophy:'M6 3h12v6a6 6 0 0 1-12 0zM6 5H2q0 7 5 7m11-7h4q0 7-5 7M12 15v5m-5 1h10',
 baseline:'M4 8l8-4 8 4-8 4zM4 12l8 4 8-4M4 16l8 4 8-4',
 info:'M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0M12 11v6m0-10v.5',
 play:'M7 4l12 8-12 8z',pause:'M8 5v14m8-14v14',skip:'M5 5l10 7-10 7zM19 5v14'
};
const icon=(name,size=17)=>`<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="${name==='play'?'currentColor':'none'}" stroke="currentColor" stroke-width="${name==='pause'?3:1.8}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[name]}"/></svg>`;
document.querySelectorAll('[data-icon]').forEach(e=>e.innerHTML=icon(e.dataset.icon));
const tasks={D01:'滑动窗口去重',D02:'客户净销售额',D03:'文档词频'};
const state={completed:'已完成',inconclusive:'无定论',paused_unknown:'用量待核对',cancelled:'已取消',baselining:'校准中',exploring:'搜索中',time_limit:'预算耗尽',noise_stop:'噪声停批',runner_unavailable:'环境不可用',keep_baseline:'保留基线',wrong_answer:'反例未通过',qualified_local:'开发集达标',baseline:'原始基线',duplicate:'重复候选',rejected:'未达标',finish:'结束搜索',single_shot:'单次提案',request_limit:'请求达限',proposal_limit:'提案达限',token_limit:'用量达限',usage_unknown:'用量未知',evaluation_interrupted:'评测中断',control_failed:'校准失败',baseline_failed:'基线未通过'};
const kinds={started:'创建运行',probe:'环境检查',clock:'时钟检查',gate_started:'启动正确性检查',gate:'收到检查结果',timing_started:'开始配对计时',timing:'采样完成',route_started:'开始路线',model_intent:'请求预扣',model:'响应结算',proposed:'生成候选',decision:'控制器裁决',route_closed:'路线结束',finished:'运行封存'};
const text=s=>esc(state[s]||s||'—');
const sec=n=>n==null?'—':(n/1e9).toFixed(3).replace(/0+$/,'').replace(/\.$/,'');
const num=n=>Number(n).toLocaleString('en-US');
const btn=(a,title,path)=>`<button data-action="${a}" class="btn">${icon(path)}${title}</button>`;
const pair=(k,v)=>`<div class="between detail"><span>${k}</span><b>${v}</b></div>`;
let inventory,view,route,source,playTimer,noticeTimer,generation=0,position=0,rate=1,launchToken;
const main=$('#main');
const packed = document.getElementById('replay-data');
let offline, appliedHash;
function note(msg){
 const target=$('dialog[open]')||document.body;
 const n=$('#notice');target.appendChild(n);n.textContent=msg;n.hidden=false;
 clearTimeout(noticeTimer);noticeTimer=setTimeout(()=>n.hidden=true,3200);
}
async function api(path,payload,headers={}){
 if(packed){
  if(!offline || payload!==undefined || !Object.hasOwn(offline,path))throw Error('离线包中没有该记录');
  return offline[path];
 }
 const res=await fetch(path,payload===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-EvoLab':'offline',...headers},body:JSON.stringify(payload)});
 if(!res.ok){const err=await res.json().catch(()=>({}));throw Error(typeof err.detail==='string'?err.detail:'操作未完成，请检查输入和本地服务')}
 return res.json();
}
const here=()=>'/runs/'+encodeURIComponent(view.id);
function remember(){
 if(!view)return;
 // A playback tick can run between a history traversal and hashchange.
 if(offline && location.hash!==appliedHash)return;
 const p=new URLSearchParams({run:view.id});
 if(route)p.set('strategy',route.strategy);
 if(treeSelection){p.set('node',treeSelection.id);p.set('base',treeSelection.base)}
 if(!view.active && position<view.events.length-1)p.set('at',position);
 history.replaceState(null,'',(offline?'#':'?')+p);
 if(offline)appliedHash=location.hash;
}
function pause(){clearInterval(playTimer);playTimer=null}
function dismiss(){document.querySelectorAll('dialog[open]').forEach(d=>d.close())}
function show(title,content){$('#moreTitle').textContent=title;$('#moreBody').innerHTML=content;$('#more').showModal()}
async function list(){
 inventory=await api('/runs');
 $('#new').hidden=!inventory.allow_run;
 $('#new').style.display=inventory.allow_run?'inline-flex':'none';
 $('.offline').textContent='';
 $('.offline').innerHTML='<i></i>'+(offline?'历史回放':inventory.allow_run?'离线模式':'离线只读');
}
async function openRun(id,strategy,at,node,base){
 const epoch=++generation;pause();source?.close();dismiss();
 treeSelection=null;
 main.innerHTML='<div class="loading">'+(offline?'正在读取离线记录…':'正在复算本地记录…')+'</div>';
 const fresh=await api('/runs/'+encodeURIComponent(id));
 if(epoch!==generation)return;
 view=fresh;
 const initial=view.origin==='provider'?view.routes.find(r=>r.strategy==='B'):null;
 route=strategy==null?(initial||view.routes.at(-1)):view.routes.find(r=>r.strategy===strategy);
 position=Number.isInteger(at)&&at>=0&&!view.active?Math.min(at,view.events.length-1):view.events.length-1;
 if(strategy!=null && !route && view.routes.length){
  main.innerHTML=`<section class="panel missing"><h2>指定策略不可用</h2>
   <p>此记录中没有策略 ${esc(strategy)}。请从现有路线中选择。</p>
   <p class="mono">${esc(view.id)}</p><div class="actions">
   ${view.routes.map(r=>btnRoute(r.strategy)).join('')}
   <button class="link" data-action="library">选择其他记录</button></div></section>
   ${view.certification==='prefix'?hero():''}`;
  return;
 }
 if(node && route?.nodes.some(n=>n.id===node))selectTree(node,base);
 render();remember();
 if(view.active)follow(epoch);
}
function btnRoute(strategy){
 return `<button class="btn" data-strategy="${esc(strategy)}">策略 ${esc(strategy)}</button>`;
}
function follow(epoch){
 source=new EventSource(here()+'/events?after='+position);
 source.addEventListener('observation',e=>{
  if(epoch!==generation)return;
  const row=JSON.parse(e.data);
  if(row.seq!==position+1)return;
  view.events.push(row);position=row.seq;
  render();
 });
 source.addEventListener('end',async()=>{
  if(epoch!==generation)return;
  source.close();await openRun(view.id);
 });
 source.addEventListener('invalid',()=>{source.close();note('事件校验失败，已停止订阅')});
}
function libraryRows(){
 const query=$('#filter').value.trim().toLowerCase();
 $('#items').innerHTML=inventory.runs.filter(r=>[r.id,r.task,tasks[r.task],r.strategy,r.original_state,r.original_stop,text(r.original_stop)].join(' ').toLowerCase().includes(query)).map(r=>
 `<button class="item ${r.id===view?.id?'current':''}" data-key="${esc(r.id)}"><div class="between"><b>${esc(r.task)} · ${tasks[r.task]}　${esc(r.strategy)}</b><span class="muted">原始 · ${text(r.original_stop||r.original_state)}</span></div><span class="mono">${esc(r.id)}</span></button>`).join('')||'<p class="muted">没有匹配的运行记录</p>';
}
$('#filter').oninput=libraryRows;
function plot(ret){
 const sets=Object.values(ret.loads).map(l=>l.ratios);
 const points=sets[0].map((_,i)=>Math.exp(sets.reduce((s,series)=>s+Math.log(series[i]),0)/sets.length));
 const max=Math.max(...points),unit=Math.max(.25,Math.ceil(max/4*2)/2),top=unit*4;
 const w=Math.max(260,Math.min(720,window.innerWidth*(window.innerWidth<=680?.92:.60)-62)),h=166;
 const x=i=>37+i*(w-55)/(points.length-1), y=v=>138-v/top*126;
 const line=points.map((v,i)=>(i?'L':'M')+x(i)+' '+y(v)).join(' ');
 const grid=Array.from({length:5},(_,i)=>`<path d="M37 ${y(i*unit)}H${w-18}" stroke="#ffffff21" stroke-dasharray="4 5"/><text x="27" y="${y(i*unit)+4}" text-anchor="end">${Number((i*unit).toFixed(2))}×</text>`).join('');
 return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="各轮四组加速比几何平均值"><defs><linearGradient id="area" x2="0" y2="1"><stop stop-color="#58e8bd" stop-opacity=".32"/><stop offset="1" stop-color="#58e8bd" stop-opacity=".015"/></linearGradient></defs>
 ${grid}<path d="${line}V138H37Z" fill="url(#area)"/><path d="${line}" stroke="#60e7bc" stroke-width="2.6" fill="none" stroke-linejoin="round"/>
 ${points.map((v,i)=>`<g tabindex="0" data-tip="第 ${i+1} 轮 · ${v.toFixed(3)}×" aria-label="第 ${i+1} 轮 ${v.toFixed(3)} 倍"><circle cx="${x(i)}" cy="${y(v)}" r="4" fill="#102d2c" stroke="#67ebc3" stroke-width="2.5"/><text x="${x(i)}" y="160" text-anchor="middle">${String(i+1).padStart(2,'0')}</text><rect x="${x(i)-13}" y="3" width="26" height="139" fill="transparent"/></g>`).join('')}</svg><div class="tip" hidden></div>`;
}
function hero(){
 const best=route?.nodes.find(n=>n.id===route.selected);
 const ret=best?.retest;
 if(!ret){
  const msg=view.certification==='rejected'?(offline?'导出时复算未通过':'当前复算未通过'):view.active?'实验进行中':view.recovery?.status==='paused_unknown'?'用量待核对':view.certification==='prefix'?'未封存的运行':route?.decision==='keep_baseline'?'保留基线':text(route?.stop||view.original_stop);
  const detail=view.certification==='rejected'?'原始状态仅供追溯。该记录不显示胜者、性能数据或可下载成绩。':view.active?'后台正在执行本地离线任务。刷新后可继续查看进度。':view.recovery?.status==='paused_unknown'?'保留预扣，不自动重发。待核对 '+num(view.recovery.unsettled.reduce((s,t)=>s+t.reserved,0))+' 个模拟单位。':view.certification==='prefix'?'仅显示已提交的进度，未确认操作不会自动重新派发。':route?.selected?'本路线选择 '+esc(route.selected)+'，没有入选的优化候选。':'未选出候选。原始停止原因 · '+esc(route?.stop||view.original_stop);
  return `<section class="hero empty"><div><h2>${msg}</h2><p>${detail}</p></div>${icon('info',30)}</section>`;
 }
 return `<section class="hero"><div class="summary"><div class="kicker">${icon('trend',19)} 复测加速比</div>
 <div class="metric">${ret.G.toFixed(2)}<em>×</em></div>
 <p>95% 置信区间 <b>${ret.interval.map(v=>v.toFixed(2)).join(' – ')}×</b></p>
 <div class="winner">${icon('trophy')} 入选节点 <span>${esc(best.id)}</span></div></div>
 <div class="chart"><div class="between"><div class="kicker">逐轮复测</div><small><i class="legend"></i>四组加速比的几何平均</small></div>${plot(ret)}</div></section>`;
}
function usage(){
 const clock=route?.clock,used=route?.used,cap=route?.limits;
 const total=view.active?view.events.findLast(e=>e.kind==='clock')?.time_ns:view.total_ns;
 const time=(k,v)=>`<div><small>${k}</small><strong>${sec(v)}<small> s</small></strong></div>`;
 const bar=(name,n,limit,suffix='')=>`<div class="between amount"><span>${name}</span><span><b>${num(n)}${suffix}</b><span class="muted">/ ${num(limit)}${suffix}</span></span></div>
 <div class="bar ${n>=limit?'warn':''}"><i style="width:${Math.min(100,100*n/limit)}%"></i></div>`;
 return `<section class="panel"><div class="between"><h2 class="row">${icon('clock',19)}时间与预算</h2>${clock?'<button class="link" data-action="account">查看明细</button>':''}</div>
 <div class="counter">${time('运行总耗时',total)}${time('路线自身',clock?.elapsed_ns)}${time('预算消耗',clock?.charged_ns??(view.active?null:total))}</div>
 ${clock?bar('墙钟时间',clock.charged_ns/1e9,cap.seconds,' s')+bar(view.origin==='provider'?'API Token':'模拟 Token',used.tokens,cap.tokens)+bar('模型请求',used.requests,cap.requests)+bar('候选提案',used.proposals,cap.proposals):total!=null&&!view.active?bar('共享准备',total/1e9,view.limits.seconds,' s'):''}
 <p class="note">${view.active?'实时事件已接入。用量为最近查询快照，结束后自动核对。':clock?'时间预算计入共享准备和交接等待。剩余 '+sec(clock.remaining_ns)+' 秒。':'无可核对的路线额度。'}</p></section>`;
}
function describe(e){
 return [e.strategy,e.node,kinds[e.kind]||e.kind,state[e.outcome]||e.outcome].filter(Boolean).join(' · ');
}
function trace(){
 const nodes=route?.nodes||[];
 const rows=nodes.map((n,i)=>{
  const winner=n.id===route.selected;
  const error=n.status==='wrong_answer';
  return `<button class="eventrow ${error?'error':n.retest?'success':''}" data-node="${i}">
  <span class="step">${icon(error?'x':i===0?'baseline':winner?'trophy':'check')}</span>
  <div class="eventbody"><div class="row"><b><span class="id">${esc(n.id)}</span>${i===0?'原始基线':text(n.status)}</b>
  ${winner?'<span class="badge">入选</span>':''}
  ${n.retest?`<span class="score">${n.retest.G.toFixed(2)}×</span>`:''}</div>
  <p>${esc(n.idea||view.entry)}${n.example?' · '+esc(n.example.id):''}</p></div><span class="arrow">${icon('next',16)}</span></button>`;
 }).join('');
 return `<section class="panel"><div class="between"><h2 class="row">${icon('branch',19)}搜索轨迹</h2><button class="link" data-action="events">${icon('list',16)}全部事件</button></div>
 <div id="transport"></div><div id="eventlog"></div><div id="nodes">${rows}</div></section>`;
}
function transport(){
 const events=view.events;
 if(!events.length||!$('#transport'))return;
 const last=events.length-1, active=view.active;
 $('#transport').innerHTML=`<div class="controls">
 <button class="play" data-action="play" aria-label="${playTimer?'暂停回放':'播放回放'}" ${active?'disabled':''}>${icon(playTimer?'pause':'play',15)}</button>
 <button data-action="step" aria-label="下一步" ${active?'disabled':''}>${icon('skip',15)}</button>
 <input type="range" min="0" max="${last}" value="${position}" id="slider" aria-label="事件进度" ${active?'disabled':''}>
 <span class="mono">${position+1} / ${last+1}</span>
 <select aria-label="回放速度" id="rate">${[1,2,4,8].map(n=>`<option value="${n}" ${n===rate?'selected':''}>${n}×</option>`).join('')}</select></div>`;
 const log=active||position<last||!route?.nodes.length;
 $('#nodes').hidden=log;
 $('#eventlog').innerHTML=log?`<p class="muted">${active?'实时事件':'事件回放 · 上方保留归档结论'}　${sec(events.slice(0,position+1).findLast(e=>e.kind==='clock')?.time_ns)} 秒</p>${eventRows(events.slice(Math.max(0,position-5),position+1))}`:'';
 $('#slider').oninput=e=>{pause();position=Number(e.target.value);remember();$('.controls .mono').textContent=(position+1)+' / '+events.length};
 $('#slider').onchange=()=>transport();
 $('#rate').onchange=e=>{rate=Number(e.target.value);if(playTimer)play()};
}
function play(){
 pause();
 if(position===view.events.length-1)position=0;
 playTimer=setInterval(()=>{position++;if(position>=view.events.length-1)pause();transport();remember()},650/rate);
 transport();remember();
}
function eventRows(rows){
 return rows.map(e=>`<div class="logline ${e.seq===position?'active':''}"><span class="id">#${e.seq}</span>${esc(describe(e))}<span class="spacer"></span><span class="muted">${e.time_ns==null?'':sec(e.time_ns)+' s'}</span></div>`).join('');
}
function pilotComparison(){
 if(view.origin!=='provider'||view.certification!=='verified')return '';
 const choices={A:'单次提案',B:'线性修订',C:'分支搜索'};
 const rows=Object.entries(choices).map(([key,label])=>{
  const item=view.routes.find(r=>r.strategy===key);
  const selected=item?.nodes.find(n=>n.id===item.selected);
  const score=selected?.retest?.G;
  const result=!item?'未启动':score?score.toFixed(3)+'×':text(item.decision);
  const cost=item?.upper_micro_cny;
  const note=item?num(item.used.requests)+' 次请求 · '+(cost==null?'用量待核对':'≤ ¥'+(cost/1e6).toFixed(6)):text(view.original_stop);
  return `<button data-strategy="${key}" aria-pressed="${item!=null&&item===route}" ${item?'':'disabled'}>
   <span>${key} · ${label}</span><b>${result}</b><small>${note}</small></button>`;
 }).join('');
 return `<section class="pilot"><div class="pilot-grid">${rows}</div>
 <p>开发集单次试跑 · 费用按高峰未命中价估算上界 · 加速比相对原始基线</p></section>`;
}
function render(){
 $('footer span:last-child').textContent=view.origin==='provider'?'开发集 · DeepSeek 试跑 · 回放无新增费用':'开发集 · 离线模拟响应 · 无 API 费用';
 const ok=view.certification==='verified',prefix=view.certification==='prefix';
 const status=(offline?'导出时 · ':'')+(ok?'复算通过':prefix?'已核对前缀':'复算未通过');
 const switches=view.routes.length?`<div class="switch">${view.routes.map(r=>`<button data-strategy="${esc(r.strategy)}" class="${r===route?'chosen':''}">策略 ${esc(r.strategy)}</button>`).join('')}</div>`:'';
 const controls=view.active?btn('cancel','取消运行','x'):view.can_resume&&['ready','review_gate','review_probe','review_timing'].includes(view.recovery?.status)?btn('resume','核对恢复','play'):'';
 main.innerHTML=`<div class="heading"><div><div class="row"><span class="code">${esc(view.task)}</span><h1>${tasks[view.task]}</h1><span class="badge ${ok?'':prefix?'warn':'bad'}">${icon(ok?'shield':'info',14)}${status}</span></div>
 <div class="meta"><button class="mono" data-action="copy" title="复制运行 ID">${esc(view.id)}${icon('copy',13)}</button><span>原始状态　${text(view.original_state)}</span> · <span>${esc(view.model)}</span>${view.probe==='test-probe'?' · 模拟评测':''}${view.restarts?' · 已恢复 '+view.restarts+' 次':''}</div></div>
 <div class="actions">${switches}${controls}
 ${!view.active&&ok&&route?.nodes.length?btn('tree',treeSelection?'返回概览':'实验树',treeSelection?'list':'branch'):''}
 ${ok&&offline?`<div class="report"><a class="btn" href="records/${view.id}/report.md" target="_blank" rel="noopener">查看报告</a>
 <a class="link" href="records/${view.id}/search.json" target="_blank" rel="noopener">原始记录 · 含源码</a></div>`:ok?`<div class="report"><a class="btn" href="${here()}/report" download>${icon('download',16)}下载报告</a>
 <button class="link" data-action="exportInfo">仅 Markdown · 说明</button></div>`:''}</div></div>
 ${view.failed?'<div class="alert">后台操作未完成。请检查环境、剩余时间和恢复记录。</div>':''}
 ${treeSelection?experimentTree():pilotComparison()+hero()+(ok||prefix?`<div class="columns">${trace()}${usage()}</div>`:'')}`;
 if(treeSelection){loadComparison();return}
 transport();
 document.querySelectorAll('[data-tip]').forEach(g=>{
  const showTip=()=>{const tip=$('.tip');tip.hidden=false;tip.textContent=g.dataset.tip;tip.style.left=Math.min(g.getBoundingClientRect().left-$('.chart').getBoundingClientRect().left,$('.chart').clientWidth-145)+'px'};
  g.onmouseenter=g.onfocus=showTip;g.onmouseleave=g.onblur=()=>$('.tip').hidden=true;
 });
}
function nodeInfo(index){
 const n=route.nodes[index];
 let content=pair('裁决',text(n.status))+pair('父节点',esc(n.parent||'无'))+pair('各次采样条数',n.samples.join(' / ')||'未计时');
 if(n.idea)content+=`<p>${esc(n.idea)}</p>`;
 if(n.example)content+='<h3>公开反例</h3><pre>'+esc(JSON.stringify(n.example,null,2))+'</pre>';
 if(n.retest)content+='<h3>各负载复测中位比</h3>'+Object.entries(n.retest.loads).map(([k,v])=>pair(esc(k),v.median.toFixed(3)+'×')).join('')+'<p class="muted">复测加速比取四组中位比的几何平均。图表逐轮展示每轮四组比值的几何平均。</p>';
 show('节点 '+n.id,content+`<button class="solid" data-tree="${esc(n.id)}">在实验树中查看</button>`);
}
async function action(a){
 switch(a){
 case 'close':dismiss();break;
 case 'home':dismiss();if(view){pause();treeSelection=null;position=view.events.length-1;render();remember()}break;
 case 'exportInfo':show('报告下载说明','<p>此处仅下载原版 Markdown。报告里的 search.json 相对链接需与同一实验的原始归档放在一起才能打开。</p><p>完整材料包含源码，可在原本机归档查看，或用 history export 导出。</p>');break;
 case 'tree':pause();if(treeSelection)treeSelection=null;else selectTree();render();remember();break;
 case 'library':await list();$('#filter').value='';libraryRows();$('#library').showModal();break;
 case 'copy':await navigator.clipboard.writeText(view.id);note('已复制运行 ID');break;
 case 'new':launchToken=crypto.randomUUID();$('#launch').showModal();break;
 case 'play':if(playTimer){pause();transport()}else play();break;
 case 'step':pause();position=(position+1)%view.events.length;transport();remember();break;
 case 'events':show('事件记录 · '+view.events.length,'<div class="events">'+eventRows(view.events)+'</div>');break;
 case 'account':{
  const c=route.clock;
  show('策略 '+route.strategy+' · 墙钟预算',[
    ['运行总耗时',view.total_ns],['共享准备',c.setup_ns],['交接时刻',c.handoff_ns],['路线开始',c.start_ns],['交接等待',c.start_ns-c.handoff_ns],['路线自身',c.elapsed_ns],['预算消耗',c.charged_ns],['限额',c.limit_ns],['截止时刻',c.deadline_ns],['剩余时间',c.remaining_ns]
  ].map(([k,v])=>pair(k,sec(v)+' 秒')).join('')+'<p class="muted">时刻从运行开始计算。预算消耗包含共享准备、交接等待和路线自身耗时。上条路线的独立耗时不计入本条路线。</p>');break;
 }
 case 'cancel':await api(here()+'/cancel',{});note('已请求取消，等待当前操作回收');break;
 case 'resume':show('核对中断位置',pair('末事件','#'+view.recovery.seq)+pair('状态',esc(view.recovery.status))+pair('节点',esc(view.recovery.node||'—'))+'<p>确认原进程已结束、容器已回收，并核对本次中断原因。继续运行将使用本机 Docker，沿用原预算，未确认的计时将占用一次重测机会。</p><button class="solid" data-action="confirm">已核对，继续运行</button>');break;
 case 'confirm':await api(here()+'/resume',{review:view.recovery.review});await openRun(view.id);break;
 }
}
document.addEventListener('click',e=>{
 const el=e.target.closest('button');if(!el)return;
 const d=el.dataset;
 if(d.key)openRun(d.key).catch(err=>note(err.message));
 else if(d.tree){dismiss();pause();selectTree(d.tree,d.base);render();remember()}
 else if(d.strategy && $('.missing'))openRun(view.id,d.strategy,position).catch(err=>note(err.message));
 else if(d.strategy){route=view.routes.find(r=>r.strategy===d.strategy);if(treeSelection)selectTree();render();remember()}
 else if(d.node!=null)nodeInfo(Number(d.node));
 else if(d.action)action(d.action).catch(err=>note(err.message));
});
$('#config').oninput=()=>launchToken=crypto.randomUUID();
$('#config').onsubmit=async e=>{
 e.preventDefault();const {task,strategy,...fields}=Object.fromEntries(new FormData(e.target));
 const budget=Object.fromEntries(Object.entries(fields).map(([k,v])=>[k,Number(v)]));
 const submit=e.target.querySelector('button');submit.disabled=true;
 try{const res=await api('/runs',{task,strategy,budget},{'Idempotency-Key':launchToken});await openRun(res.id)}
 catch(err){note(err.message)}finally{submit.disabled=false}
};
window.addEventListener('resize',()=>{if($('.chart'))render()});
async function init(){
 if(packed){
  const bytes=new TextEncoder().encode(packed.textContent);
  const sum=await crypto.subtle.digest('SHA-256',bytes);
  const hash=Array.from(new Uint8Array(sum),v=>v.toString(16).padStart(2,'0')).join('');
  if(hash!==packed.dataset.sha256)throw Error('离线数据校验失败，请重新解压原包');
  offline=JSON.parse(packed.textContent);
 }
 await list();
 if(offline)window.addEventListener('hashchange',()=>navigate().catch(showLoadError));
 await navigate();
}
async function navigate(){
 if(offline){
  appliedHash=location.hash;
  pause();dismiss();view=route=treeSelection=null;
  main.replaceChildren();
  $('#moreBody').replaceChildren();
  $('#notice').hidden=true;
 }
 const url=new URLSearchParams(offline && location.hash ? location.hash.slice(1) : location.search);
 if(offline && url.has('run') && !inventory.runs.some(r=>r.id===url.get('run')))throw Error('离线包中没有该记录');
 const pilot=offline&&inventory.runs.find(r=>r.task==='D01'&&offline['/runs/'+r.id]?.origin==='provider');
 const key=url.get('run')||inventory.active||pilot?.id||inventory.runs.find(r=>r.task==='D01'&&r.strategy==='BC'&&r.original_stop==='completed')?.id||inventory.runs[0]?.id;
 if(key)await openRun(key,url.get('strategy'),url.has('at')?Number(url.get('at')):null,url.get('node'),url.get('base'));
 else main.innerHTML='<div class="loading"><h2>还没有运行记录</h2>'+(inventory.allow_run?'新建一次离线实验，或用 --archive 加载已有记录。':'启动服务时通过 --archive 指定 SQLite 历史库。')+'</div>';
}
function showLoadError(err){
 main.innerHTML='<div class="loading">'+esc(err.message)+'<br><button class="link" data-action="library">选择其他记录</button></div>';
}
init().catch(showLoadError);

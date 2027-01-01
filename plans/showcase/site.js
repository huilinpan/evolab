
// Only render the frozen examples. The browser never executes a candidate.
const demo=JSON.parse($('#evidence').textContent);
const esc=value=>String(value).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const listOf=xs=>'['+xs.join(', ')+']';
const linesOf=(id,i)=>demo.cases[id].items[i].raw.split('\n').map(line=>JSON.parse(line));
const hashLine=sha=>`<details><summary>原文件 SHA-256</summary><code>${esc(sha)}</code></details>`;
let currentPrompt='N2',topic='wrap';
const selections={wrap:1,issues:0,stock:1,roman:1};
function choose(key,value){
  $$('[data-'+key+']').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset[key]===value)));
}
function syntax(line){
  const parts=line.split(/("[^"]*"|\b(?:def|for|in|if|and|return|lambda|rank_customers|sorted|list|int|\d+)\b)/g);
  return parts.map((t,i)=>i%2?`<span class="${t.startsWith('"')?'str':/^(rank|sorted|list|int|\d)/.test(t)?'fn':'kw'}">${esc(t)}</span>`:esc(t)).join('');
}
function generation(id){
  const r=demo.generation[id];
  currentPrompt=id;choose('prompt',id);
  const prompt=`<p class="request">“${esc(r.prompt)}”</p>`;
  if(r.questions){
    $('#promptView').innerHTML=prompt+`<div class="clarify"><strong>先确认两个条件</strong>${r.questions.map(q=>`<p>${esc(q)}</p>`).join('')}</div>`;
    $('#codeView').innerHTML=`<div class="ask"><span class="questionMark">?</span><h3>等待澄清</h3><p>缺少排名口径和人数。此时不生成函数，也不启动容器。</p><button class="pill" data-resolve>补充条件，扣退款取前两名 ${icon('next')}</button></div>`;
    $('#genSource').textContent='查看追问记录 ›';
    return;
  }
  const net=r.metric==='net', result=r.samples[0].actual;
  const totals=demo.customers.map(customer=>[customer,demo.orders.reduce((sum,[owner,amount,status])=>
    owner===customer && (net?status!=='cancelled':status==='paid') ? sum+amount : sum,0)]).sort((a,b)=>b[1]-a[1]||a[0]-b[0]);
  const highlight=id==='N4'?6:3;
  $('#promptView').innerHTML=prompt+
    `<div class="rankTitle"><b>实际返回</b><output id="ranking">${listOf(result)}</output></div>
    <div class="rankRows">${totals.map(([n,value])=>`<div class="rankRow ${result.includes(n)?'inResult':''}">
      <span>客户 ${n}</span><div class="rankTrack"><i style="width:${100*value/totals[0][1]}%"></i></div><b>${value} 分</b>
      <em>${result.includes(n)?'第 '+(result.indexOf(n)+1)+' 名':'未入选'}</em></div>`).join('')}</div>
    <p class="explain">${id==='N4'?'客户 4 只有一笔取消订单，计为 0 分。扩大到前四名后，他也进入结果。':
      net?'客户 2 实付 600 分，退款 350 分后还剩 250 分。客户 3 以 400 分排第二。':'忽略退款后，客户 2 的 600 分超过客户 3 的 400 分，升到第二名。'}</p>`;
  const checks=[['公开样本',r.public_summary],['变换与探针',r.properties],['独立随机',r.holdout]];
  $('#codeView').innerHTML=`<div class="codeHeader"><span>${icon('mark')} solution.py</span><span>Python 3.12</span></div>
   <pre aria-label="生成的 Python 函数"><code>${r.code.trimEnd().split('\n').map((line,i)=>`<span class="codeLine ${i===highlight?'focusLine':''}"><i aria-hidden="true">${i+1}</i><span>${syntax(line)}</span></span>`).join('')}</code></pre>
   <div class="codeNote">${id==='N4'?'第 7 行决定截取排名的人数。':net?'第 4 行只排除取消订单，退款按负数计入。':'第 4 行只统计已支付订单，退款行被跳过。'}</div>
   <div class="checks">${checks.map(([label,c])=>`<div><b>${c.passed}<span> / ${c.total}</span></b><small>${label}</small></div>`).join('')}</div>
   <div class="verified"><span>✓</span> AST 检查通过 · Docker 隔离验证通过</div>`;
  $('#genSource').innerHTML='查看代码与验证记录 '+icon('next');
}
function inspectGeneration(){
  const r=demo.generation[currentPrompt];
  let body=`<p>${esc(r.prompt)}</p>`;
  if(r.code){
    body+=`<h4>任务规格</h4><p>${r.metric==='net'?'消费净额':'实付总额'}前 ${r.k} 名。只查询指定客户，忽略取消订单，同额按客户编号升序。金额使用有符号整数分。</p>
    <h4>完整函数 · 规则生成</h4><pre>${esc(r.code)}</pre>
    <h4>样本 A 的原始输入</h4><p>每行依次为客户编号、金额和订单状态。客户 9 不在查询范围。</p><pre>customers = ${listOf(demo.customers)}\norders = [\n${demo.orders.map(v=>'    '+esc(JSON.stringify(v))).join(',\n')}\n]</pre>
    <h4>公开样本 · 期望与实际返回</h4>${r.samples.map(s=>row(s.id,listOf(s.expected)+'　→　'+listOf(s.actual))).join('')}
    <p>控制端对每位客户单独扫描订单，生成函数则先遍历订单并汇总。两边采用不同的实现。</p>
    <h4>验证结果</h4><pre>${esc(JSON.stringify({static:r.static,oracle_version:r.oracle_version,public:r.public_summary,properties:r.properties,holdout:r.holdout,candidate:r.candidate},null,2))}</pre>`;
  }else body+=`<h4>缺少必要条件</h4><pre>${esc(JSON.stringify({status:r.status,questions:r.questions},null,2))}</pre>`;
  sheets.prompt=['需求与验证记录',body+`<p class="filePath">${esc(r.file)}</p>${hashLine(r.sha)}`];
  showSheet('prompt');
}
function viewProof(){
  const r=demo.cases[topic];
  sheets.proof=[r.title,`<p>${esc(r.intro)}</p><p class="sourceHint">下列内容摘自本地历史归档，日期取原文件修改日。完整复核还需原件和另存的摘要。</p>`+
    r.items.map(v=>`<article class="proofItem"><h4>${esc(v.label)}</h4><small class="filePath">${esc(v.file)} · ${esc(v.date)}<br>${esc(v.field)}</small><pre>${esc(v.raw)}</pre>${hashLine(v.sha)}</article>`).join('')];
  showSheet('proof');
}
const introCases={
 wrap:['CPython  ·  #139065','66 项全过，为什么还要修？','宽度设为 12 时，第一行文字占 11 格。长单词换到下一行，留在第 12 格的空格算错吗？',['旧测试','修订测试'],'官方 3.13 回移版 · Python 3.12.14 容器 · 仅覆盖 textwrap 模块'],
 issues:['Python 3.12.0  ·  更新日志','去重后，谁排第一？','从 Windows、macOS 和 Tools/Demos 三个栏目按顺序取出工单编号。每张工单只保留第一次出现的位置。',['有重复项','全都相同'],'公开日志 · 人工标注期望 · 历史候选与人工错误对照'],
 stock:['库存查询  ·  人工反例','函数更快，用户却等得更久。','候选用计数表替代反复扫描。一次批量查询只需建一次表，接上业务入口后，程序却为每个查询重新建表。',['只测函数','测完整入口'],'合成对照 · 历史配对复测 · 两组负载各自对照原版'],
 roman:['roman 5.1  ·  开源项目','加速之前，先保住原来的行为。','小写 n 默认读作零，关闭特殊处理时必须抛出异常。规则补丁通过这两项检查后，才有资格比较速度。',['核对行为','比较速度'],'真实发布包 · 本地规则补丁 · 固定负载的历史复测，含容器往返']
};
function showCase(id,choice=selections[id]){
  topic=id;selections[id]=choice;choose('topic',id);
  const [eyebrow,head,intro,options,scope]=introCases[id],updated=Boolean(choice);
  let chart='',conclusion='',caption='',details='';
  if(id==='wrap'){
    const faults=linesOf('wrap',0),rows=linesOf('wrap',1).filter(r=>r.test==='T'+choice);
    const display=t=>esc(t.trimEnd())+(t.endsWith(' ')?'<mark>空格</mark>':'');
    chart=`<div class="exampleLine"><small>原版实际首行</small><code>${display(faults[0].actual)}</code></div>
       <div class="exampleLine"><small>${updated?'修订':'旧'}断言期望</small><code>${display(updated?faults[0].expected:faults[0].actual)}</code></div>
       <div class="matrixList">${rows.map(r=>`<div class="resultLine"><span>${({B0:'CPython 原版',B1:'上游修复版',L:'本地候选'})[r.side]}</span>
         <b>${r.passed} / ${r.count}</b><span class="${r.passed===r.count?'okay':'bad'}">${r.passed===r.count?'全部通过':'失败 '+(r.count-r.passed)+' 项'}</span></div>`).join('')}</div>`;
    conclusion=updated?'修订后，原版暴露了两处错误。':'旧断言接受行尾空格，原版全过。';
    details=updated?'维护者改了两处断言。上游补丁与本地候选都通过修订测试，其余 64 项表现一致。':'修复后的两个版本反而各失败两项。切换到修订测试，看看判定会发生什么变化。';
    caption='本地候选由 Codex 参照已知期望修改一行。每格复测两轮，按单轮统计。';
  }else if(id==='issues'){
    const w=linesOf('issues',2)[choice],actual=Object.assign({},...linesOf('issues',updated?4:1));
    const values=w=>w.map(n=>esc(n)).join('  ');
    chart=`<div class="seq"><small>原始输入 · ${updated?'正式版':'RC2'}</small><code>${values(Object.values(w.sections).flat())}</code></div>
      <div class="seq"><small>人工期望</small><code>${values(w.expected)}</code></div>
      <div class="matrixList">${[['n0','排序去重 · 回放'],['adjacent','相邻去重 · 人工反例'],['n1','保序去重 · 测试替身修复']].map(([key,label])=>{
        const out=actual[key], pos=out.findIndex((v,i)=>v!==w.expected[i]);
        return `<div class="seq"><div class="spread"><small>${label}</small><b class="${pos<0?'okay':'bad'}">${pos<0?'通过':'第 '+(pos+1)+' 项出错'}</b></div><code>${out.map((v,i)=>i===pos?'<mark>'+esc(v)+'</mark>':esc(v)).join('  ')}</code></div>`;
      }).join('')}</div>`;
    conclusion=updated?'三种实现全过，这组输入区分不了它们。':'排序版第一项就错了。';
    details=updated?'三个栏目都只列出 109991。尝试左边的输入，可以同时发现顺序错误和遗漏的重复项。':'107565 首次出现得最早，排序后却让 106242 排在前面。相邻去重又漏掉了隔开的重复项。';
    caption='首个差异用橙色标出。只复查已冻结的代码，没有重新请求模型。';
  }else if(id==='stock'){
    const [f,r]=linesOf('stock',0);
    const factor=(updated?r.report:f.function).median,ratio=1/factor;
    chart=`<div class="metric ${updated?'bad':'good'}">${(updated?ratio:factor).toFixed(2)}<span> 倍</span></div>
      <p>${updated?'候选完成整批查询所需时间，相比原版':'原版耗时除以候选耗时，即函数加速比'}</p>
      <div class="measureHead">相对耗时 · 越短越好</div>
      ${[1,ratio].map((v,i)=>`<div class="timeRow"><span>${i?'候选':'原版'}</span><div><i style="width:${v*100/Math.max(1,ratio)}%" class="${i?(updated?'regress':'improve'):'base'}"></i></div><b>${v.toFixed(2)}×</b></div>`).join('')}`;
    conclusion=updated?'保留原版，拒绝这次优化。':'函数提速了，但还不能决定合入。';
    details=updated?'当查询数超过 300，入口会逐条调用计数函数。320 个查询触发了 320 次建表。功能测试全部通过，体验仍然变差。':'同一张表能复用，才有这次加速。切换到完整入口，看看调用方式带来的影响。';
    caption='每组各取配对比值的中位数。耗时图以该组原版为 1。';
  }else{
    const [stats,medians]=linesOf('roman',0);
    const observed=[1,2].map(i=>linesOf('roman',i)[0]);
    chart=updated?`<div class="metric good">${stats.G.toFixed(3)}<span> 倍</span></div><p>四组加速比的几何平均值</p>
       <div class="speedRows">${Object.values(medians).map((v,i)=>`<div class="timeRow"><span>${['批量解析','编码再解析','小数值','重复数值'][i]}</span><div><i class="improve" style="width:${100*v/2}%"></i></div><b>${v.toFixed(3)}×</b></div>`).join('')}</div>`:
       `<div class="contract"><h4>fromRoman("n")</h4>${observed.map((o,i)=>row(i?'规则补丁':'原版',String(o.enabled[1]))).join('')}
       <h4>special_case=False</h4>${observed.map((o,i)=>row(i?'规则补丁':'原版',esc(o.disabled[0]))).join('')}</div>`;
    conclusion=updated?'建议人工复核，未自动合入。':'两版都通过了 8 项上游测试。';
    details=updated?'每组先取配对加速比中位数。95% 重采样区间约为 '+stats.interval.map(x=>x.toFixed(3)).join(' 至 ')+' 倍。固定环境下的测量不能直接外推到生产。':'计时前还会对照边界行为，排除“跑得很快但不再按约定抛错”的实现。';
    caption=updated?'加速比为原版耗时除以候选耗时，越大越快。':'上游已明确约定。EvoLab 评估补丁是否保留原有行为。';
  }
  const focusChoice=document.activeElement?.hasAttribute('data-choice');
  $('#scenario').innerHTML=`<div class="scenarioCopy">
    <div class="caseType">${eyebrow}</div><h3>${head}</h3><p>${intro}</p>
    <div class="switcher" role="group" aria-label="对照条件">${options.map((o,i)=>`<button data-choice="${i}" aria-pressed="${choice===i}">${o}</button>`).join('')}</div>
    <div class="verdict" aria-live="polite"><h4>${conclusion}</h4><p>${details}</p></div></div>
    <div class="visual">${chart}<div class="caption">${caption}</div></div>`;
  $('#scope').textContent=scope;
  if(focusChoice)$('#scenario [aria-pressed=true]').focus({preventScroll:true});
}

const layers=[
 ['接收任务','FastAPI · Pydantic · SSE','接口先检查任务字段和预算，再用事件流持续发送进度。遇到长任务，页面可以按事件位置续读。','web/app.py','查看事件回放','lab'],
 ['理解需求','Python 3.12 · AST','受支持的中文句式先转换为函数规格。规则可直接生成函数，也可以接入候选回放。执行前检查签名、调用和语法树。','generation/codegen.py','切换退款规则','generate'],
 ['隔离验证','Linux · Docker','禁网容器以非特权用户执行，限制时间、内存和进程数。保序去重任务的正确答案留在控制端，返回值逐项对照。','interview/replay.py','查看真实输入','issues'],
 ['搜索与复测','版本树 · 配对计时','搜索可以从更早的版本分支。通过独立检查后，让原版和候选交替运行，观察不同负载下的收益与退化。','agent/search.py','探索版本树','lab'],
 ['恢复任务','SQLite · SHA-256','账本保存进度、版本与调用记录。恢复前核对已有结果，遇到未确认的执行要显式处理。归档摘要可供独立复查。','agent/pipeline_journal.py','查看模拟中断','recovery']
];
function showLayer(i){
  const focusInside=$('#layers').contains(document.activeElement);
  $('#layers').innerHTML=layers.map(([name,stack,description,path,label,to],j)=>`<div class="layer">
    <button data-layer="${j}" aria-expanded="${i===j}"><span>0${j+1}</span><b>${name}</b><span>${stack}</span><em>${i===j?'−':'+'}</em></button>
    ${i===j?`<div id="stackText"><p>${description}</p><code>src/evolab/${path}</code>
     <a href="#${to}" class="link">${label} ${icon('next')}</a></div>`:''}</div>`).join('');
  if(focusInside && i>=0)$('[data-layer="'+i+'"]').focus({preventScroll:true});
}
sheets.generation=['从需求到函数',`<h4>确认含义</h4><p>先确定金额口径、人数、并列顺序和输入约束。缺少条件时返回问题，避免擅自替用户选择规则。</p>
<h4>生成完整函数</h4><p>这里的订单任务只需提供中文需求。规则解析出 metric 和 k，由模板生成 Python 函数。更开放的任务可接入回放或本地模型接口，真实推理质量还待验证。</p>
<h4>做独立检查</h4><p>检查语法树和签名，再在受限容器里验证公开样本、变换和独立随机输入。失败的候选保留错误原因，可以用作后续修复的反馈。</p>
<h4>这个页面能做什么？</h4><p>四个选项分别对应已归档的需求，点击会切换当时生成的源码、结果或追问。这里没有实时运行后端。</p>`];
sheets.origins=['这些实验来自哪里？',`<p>外部案例来自 CPython 和 roman 两个项目。库存查询是人为构造的退化对照，客户排行使用公开验收样本。</p>
<h4>CPython · 换行</h4><p>问题 #139065，官方 3.13 回移提交 b1bc743。原版与修订版的 textwrap 模块及测试在 Python 3.12.14 容器中运行。Codex 参照已知期望在原版上单独改了一行。只验证这个范围。</p>
<h4>Python · 工单去重</h4><p>取自 Python 3.12.0 RC2 和正式版更新日志。先按栏目和原文位置人工标注答案，再对照历史回放、历史测试替身修复和人工错误样例。</p>
<h4>roman 5.1 · 规则补丁</h4><p>真实发布包及上游测试。四组负载由项目自行定义。使用历史验收的最后一次复测，与旧版画廊中另一批配对记录分开统计。</p>
<h4>库存查询 · 合成对照</h4><p>人为设置重复建表的调用路径，展示为什么要在完整入口测量。</p>
<h4>版本搜索 · 历史回放</h4><p>0.2.0 开发集确有历史模型请求，页面只重放记录。模型调用数与正确率是不同指标。订单任务的规则生成、历史替身、已知题编辑均不能证明真实模型对新需求的生成质量。</p>`];
const sections=['top','method','generate','cases','lab','architecture'];
function navigate(target){
  if(target==='clarify'){generation('Q1');target='generate'}
  if(Object.hasOwn(introCases,target))showCase(target);
  const id=Object.hasOwn(introCases,target)?'cases':target;
  if(sections.includes(id))$('#'+id).scrollIntoView({block:'start'});
}
searchItems.unshift(
 ['代码生成 · Python 规则与退款排行',()=>navigate('generate')],
 ['CPython · textwrap 换行缺陷 #139065',()=>navigate('wrap')],
 ['Python 更新日志 · 工单去重',()=>navigate('issues')],
 ['库存查询 · 性能退化',()=>navigate('stock')],
 ['roman 5.1 · 配对复测',()=>navigate('roman')],
 ...layers.map(([name,stack],i)=>['技术架构 · '+name+' · '+stack,()=>{showLayer(i);navigate('architecture')}])
);
document.addEventListener('click',e=>{
  const button=e.target.closest('button');
  if(!button)return;
  const d=button.dataset;
  if(Object.keys(d).some(k=>['topic','choice','layer','prompt','resolve'].includes(k)))pause();
  if(d.prompt)generation(d.prompt);
  if('resolve' in d){generation('N2');$('[data-prompt=N2]').focus({preventScroll:true})}
  if(d.topic)showCase(d.topic);
  if('choice' in d)showCase(topic,+d.choice);
  if('layer' in d){
    const idx=+d.layer;
    showLayer(button.getAttribute('aria-expanded')==='true'?-1:idx);
    const current=$('[data-layer="'+idx+'"]');
    current.focus({preventScroll:true});
    if(narrow.matches)current.scrollIntoView({block:'nearest'});
  }
});
$('#genSource').addEventListener('click',inspectGeneration);
$('#inspect').addEventListener('click',viewProof);
$('#full').onclick=async()=>{
  try{
    if(document.fullscreenElement)await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  }catch{
    sheets.full=['全屏浏览','<p>浏览器未允许网页直接进入全屏。在桌面浏览器中可以按 F11 或从菜单进入全屏。</p>'];
    showSheet('full');
  }
};
document.addEventListener('fullscreenchange',()=>$('#full').setAttribute('aria-pressed',Boolean(document.fullscreenElement)));
function loadSiteLink(){
  const tag=location.hash.slice(1);
  if(Object.hasOwn(introCases,tag)||tag==='clarify')navigate(tag);
}
// A repeated link must reset the demo even when the hash has not changed.
document.addEventListener('click',e=>{
  const a=e.target.closest('a[href^="#"]');
  if(!a || a.hash!==location.hash)return;
  const id=a.hash.slice(1);
  if(Object.hasOwn(views,id))go(id);
  else loadSiteLink();
});
window.addEventListener('hashchange',loadSiteLink);
function activeSection(){
  const current=sections.filter(id=>$('#'+id).getBoundingClientRect().top<window.innerHeight*.35).at(-1)||'top';
  $$('#navLinks a').forEach(a=>{if(a.hash==='#'+current)a.setAttribute('aria-current','location');else a.removeAttribute('aria-current')});
}
let scheduled=false;
window.addEventListener('scroll',()=>{
  if(scheduled)return;
  scheduled=true;
  requestAnimationFrame(()=>{activeSection();scheduled=false});
},{passive:true});
generation('N2');
showCase('wrap');
showLayer(2);
loadSiteLink();
activeSection();

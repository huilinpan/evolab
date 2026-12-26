// Loaded before app.js. Only an explicit node selection requests code.
let treeSelection = null;

function selectTree(id, base) {
  const selected = route.nodes.find(n => n.id === (id || route.selected)) || route.nodes.at(-1);
  treeSelection = {
    id:selected.id,
    base:base === 'baseline' && selected.parent && selected.parent !== 'n0' ? 'baseline' : 'parent'
  };
}

function treeBranch(n) {
  const children = route.nodes.filter(child => child.parent === n.id);
  const active = n.id === treeSelection.id;
  const winner = n.id === route.selected;
  const price = n.retest ? n.retest.G.toFixed(2)+'×' : '';
  const kind = n.status === 'wrong_answer' ? 'bad' : winner ? 'win' : '';
  return `<li>
    <button class="branch ${kind}" data-tree="${esc(n.id)}" aria-pressed="${active}">
      <span class="between"><b class="mono">${esc(n.id)}</b>${winner?'<strong>入选</strong>':''}<em>${price}</em></span>
      <span class="verdict">${text(n.status)}</span>
      <span class="idea">${esc(n.idea || view.entry)}</span>
    </button>
    ${children.length ? '<ul>'+children.map(treeBranch).join('')+'</ul>' : ''}
  </li>`;
}

function costs(n) {
  const lines = route.ledger;
  const step = lines.find(s => s.node === n.id);
  const held = lines.reduce((sum,s) => sum+s.held,0);
  const charged = route.used.input_tokens + route.used.output_tokens;
  const rows = lines.map(s => `<tr class="${s === step ? 'focus' : ''}">
    <td>${s.turn}</td><td>${s.node ? '<button class="link mono" data-tree="'+esc(s.node)+'">'+esc(s.node)+'</button>' : text(s.outcome)}</td>
    <td>${sec(s.elapsed_ns)}</td><td>${s.held ? '预扣 ' : ''}${num(s.delta.tokens)}</td><td>${num(s.cumulative)}</td></tr>`).join('');
  return `<section class="panel cost">
    <h2>策略 ${esc(route.strategy)} · 请求成本</h2>
    <div class="bill"><b>${num(charged)}</b> 已结算${view.origin==='provider'?' API':'模拟'} Token</div>
    ${held ? '<p class="hold">另有 '+num(held)+' 预扣未结算</p>' : ''}
    <span class="muted">输入 ${num(route.used.input_tokens)}　输出 ${num(route.used.output_tokens)}</span>
    ${rows ? `<div class="tablebox"><table><thead><tr><th>轮次</th><th>节点 / 动作</th><th>耗时 s</th><th>本轮</th><th>累计</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<p>未发起请求</p>'}
    <p class="muted">${step ? `第 ${step.turn} 轮用时 ${sec(step.elapsed_ns)} 秒。${step.held?'用量待核对。':'输入 '+num(step.delta.input_tokens)+'，输出 '+num(step.delta.output_tokens)+'。'}` : '基线不占用提案请求。'}${held?'累计包含保留预扣。':''}</p>
  </section>`;
}

function experimentTree() {
  const n = route.nodes.find(n => n.id === treeSelection.id);
  const decision = route.selected ? '入选 '+esc(route.selected) : '未选出节点';
  return `<div class="labgrid">
    <aside class="panel ancestry">
      <div class="between"><h2 class="row">${icon('branch')}实验树</h2><span class="muted">${route.nodes.length} 节点</span></div>
      <p class="muted">${text(route.stop)} · ${decision}</p>
      <ul class="roots">${treeBranch(route.nodes[0])}</ul>
    </aside>
    <div id="evidence" aria-live="polite"><div class="panel loading">正在核对节点记录…</div></div>
    <aside class="rail">${costs(n)}${usage()}</aside>
  </div>`;
}

function comparisonCode(data) {
  if(data.baseline !== null) return '<pre class="rootcode">'+esc(data.baseline)+'</pre>';
  if(!data.patch) return '<p class="same">两个版本的源码完全一致。</p>';
  let left=0, right=0;
  const rows = data.patch.split('\n').slice(2,-1).map(line => {
    const hunk = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)/);
    if(hunk) {
      left = Number(hunk[1]); right = Number(hunk[2]);
      return '<div class="hunk">'+esc(line)+'</div>';
    }
    const op = line[0];
    if(op === '\\')return '<div class="hunk">文件末尾无换行</div>';
    const type = op === '+' ? 'addition' : op === '-' ? 'removal' : '';
    return `<div class="codeLine ${type}"><span>${op==='+'?'':left++}</span><span>${op==='-'?'':right++}</span><i>${op}</i><code>${esc(line.slice(1))}</code></div>`;
  });
  return '<div class="patch" tabindex="0" aria-label="统一代码差异">'+rows.join('')+'</div>';
}

function examplePanel(n, parent) {
  const target = n.example ? n : parent?.example ? parent : null;
  if(!target) return '';
  const {id, expected, actual, index, ...input} = target.example;
  const block = value => esc(JSON.stringify(value) ?? '未记录');
  return `<section class="panel countercase">
    <div class="between"><h2>${target===n?'公开反例':'父节点反例'} · ${esc(target.id)}</h2>
    <span class="mono">${esc(id)}</span></div>
    <pre>${block(input)}</pre>
    <p>期望 <code>${block(expected)}</code>　${esc(target.id)} 实际 <code>${block(actual)}</code></p>
    ${Number.isInteger(index)?'<p class="muted">首次差异位于索引 '+index+'（从 0 开始）</p>':''}
  </section>`;
}

function performancePanel(stats) {
  if(!stats)return '';
  const ms = v => (v / 1e6).toFixed(3);
  return `<section class="panel perf">
    <div class="between"><h2>${stats.phase==='retest'?'复测':'初筛'} · 相对原始基线</h2><b>${stats.G.toFixed(2)}×</b></div>
    ${stats.interval?'<p class="muted">95% 置信区间　'+stats.interval.map(v=>v.toFixed(2)).join(' – ')+'×</p>':''}
    <div class="tablebox"><table><thead><tr><th>负载</th><th>对数</th><th>基线 ms</th><th>候选 ms</th><th>中位比</th><th>比值 IQR</th></tr></thead>
    <tbody>${stats.loads.map(l=>`<tr><td>${esc(l.name)}</td><td>${l.pairs}</td><td>${ms(l.base_ns)}</td><td>${ms(l.test_ns)}</td><td><b>${l.median.toFixed(2)}×</b></td><td>${l.iqr.toFixed(3)}</td></tr>`).join('')}</tbody></table></div>
    <p class="muted">时间取每次调用耗时的中位数。加速比先逐对相除，再取中位数。IQR 为四分位距。</p>
  </section>`;
}

function nodeEvidence(data) {
  const n = route.nodes.find(n=>n.id===data.id);
  const parent = route.nodes.find(p=>p.id===n.parent);
  const p = data.proposal;
  const mode = (value,label) => `<button data-tree="${esc(n.id)}" data-base="${value}" class="${treeSelection.base===value?'chosen':''}">${label}</button>`;
  const toggle = parent?.parent ? `<div class="switch">${mode('parent','父节点 '+esc(n.parent))}${mode('baseline','基线 n0')}</div>` : '';
  const message = data.reused ? '复用 '+esc(data.reused)+' 的结果，未重复执行。' :
    n.parent && !data.performance ? (n.samples.length?'未取得完整计时结果。':'未进入计时。') : '';
  const heading = parent ? '代码差异' : '基线源码';
  const label = data.base ? esc(data.base)+' → '+esc(n.id) : esc(n.id);
  return `<section class="panel version">
    <div class="between"><h2>${esc(n.id)} · ${text(n.status)}</h2>
      ${data.gate==='eligible'?'<span class="badge">正确性通过</span>':''}</div>
    <p class="hypothesis">${esc(n.idea || view.entry)}</p>
    ${p.parent_reason?'<p>'+esc(p.parent_reason)+'</p>':''}
    ${p.risk?'<details><summary>预期与风险</summary><p>'+esc(p.expected_effect)+'</p><p>'+esc(p.risk)+'</p></details>':''}
    ${message?'<p class="hold">'+message+'</p>':''}
  </section>
  ${examplePanel(n,parent)}
  <section class="panel compare">
    <div class="between"><h2>${heading} <span class="mono">${label}</span></h2>${toggle}</div>
    <div class="file between"><span class="mono">${esc(view.entry)}.py</span>
      ${data.patch?'<button id="patchDownload">'+icon('download',14)+'下载差异</button>':''}</div>
    ${comparisonCode(data)}
    <div class="hash mono" title="${esc(data.sha256)}">SHA-256　${esc(data.sha256.slice(0,16))}…</div>
  </section>
  ${performancePanel(data.performance)}`;
}

async function loadComparison() {
  const target = $('#evidence');
  const {id,base} = treeSelection;
  const path = here()+'/tree/'+route.strategy+'/'+id+'?base='+base;
  try {
    const data = await api(path);
    // A strategy switch may reuse the same id but replaces the entire target.
    if(!target.isConnected)return;
    target.innerHTML = nodeEvidence(data);
    if(data.patch)$('#patchDownload').onclick=()=>{
      const a=document.createElement('a');
      a.href=URL.createObjectURL(new Blob([data.patch],{type:'text/x-diff;charset=utf-8'}));
      a.download=[view.id,data.strategy,data.base,data.id].join('-')+'.diff';
      a.click();
      setTimeout(()=>URL.revokeObjectURL(a.href),30000);
    };
  } catch(error) {
    target.innerHTML='<p class="alert">'+esc(error.message)+'</p>';
  }
}

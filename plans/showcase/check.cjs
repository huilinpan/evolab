// Run from the repository with Playwright and a local Chromium browser.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const {chromium} = require('playwright');
const file=path.resolve('docs/showcase.html');
const dest=process.argv[2], failures=[];
let browser;
async function run(){
  assert.ok(fs.existsSync(file),'Offline website has not been built');
  const url=pathToFileURL(file).href;
  browser=await chromium.launch({headless:true,executablePath:process.env.SHOWCASE_BROWSER||undefined,
    args:['--disable-background-networking','--disable-sync','--no-first-run']});
  const ctx=await browser.newContext({offline:true,serviceWorkers:'block',reducedMotion:'reduce'});
  ctx.on('request',r=>{if(!/^(file:|data:|blob:)/.test(r.url()))failures.push('external '+r.resourceType())});
  const p=await ctx.newPage();
  p.setDefaultTimeout(3000);
  p.on('pageerror',e=>failures.push(e.message));
  p.on('console',m=>{if(m.type()==='error')failures.push(m.text().slice(0,100))});
  const click=selector=>p.locator(selector).first().click();
  const has=async(selector,t)=>assert.ok((await p.locator(selector).first().innerText()).includes(t),selector+' expected '+t);
  const jump=async id=>p.locator('#'+id).evaluate(el=>el.scrollIntoView({block:'start',behavior:'instant'}));
  const shot=async name=>{if(dest)await p.screenshot({path:path.join(dest,name+'.png')})};
  const size=async(width,height)=>{await p.setViewportSize({width,height});await p.waitForTimeout(80)};
  const widthOk=async()=>assert.ok(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'horizontal overflow '+p.viewportSize().width);
  await size(1440,900);
  await p.goto(url);
  assert.equal(await p.evaluate(()=>navigator.onLine),false);
  await p.waitForSelector('#graph');await p.waitForSelector('#ranking');
  await p.evaluate(()=>{for (const img of document.images)img.loading='eager'});
  await p.waitForFunction(()=>[...document.images].every(img=>img.complete && img.naturalWidth>0));
  console.log('Loaded all inline images and original gallery.');
  await shot('home');
  await click('a[href="#generate"].primary');await has('#ranking','[1, 3]');await shot('generate');
  await jump('method');await shot('principles');
  await click('#method [href="#clarify"]');await has('#generate','取前几名');
  await click('[data-resolve]');await has('#ranking','[1, 3]');
  await click('#method [href="#clarify"]');await has('#generate','取前几名');
  await click('#genSource');await has('#sheet','needs_clarification');await p.keyboard.press('Escape');
  await click('[data-resolve]');
  for(const [id,result] of [['P2','[1, 2]'],['N4','[1, 3, 2, 4]'],['Q1','取前几名'],['N2','[1, 3]']]){
    await click('[data-prompt="'+id+'"]');await has('#generate',result);
  }
  await click('#genSource');await has('#sheet','rank_customers');await p.keyboard.press('Escape');
  await jump('cases');await shot('cases');
  await has('#scenario','64 / 66');await click('[data-choice="0"]');await has('#scenario','旧断言');
  await click('[data-choice="1"]');
  for(const [id,hint] of [['wrap','AssertionError'],['issues','106242'],['stock','0.354469'],['roman','1.594021']]){
    await click('[data-topic="'+id+'"]');
    for (const n of [0,1])await click('[data-choice="'+n+'"]');
    await click('#inspect');await has('#sheet-body',hint);
    if(id==='wrap')await shot('proof');
    await p.keyboard.press('Escape');
    await jump('cases');await shot(id);
  }
  await click('[data-topic="issues"]');await click('[data-choice="0"]');await has('#scenario','107565');
  await click('[data-choice="1"]');await has('#scenario','109991');
  await click('[data-topic="stock"]');await click('[data-choice="0"]');await has('#scenario','6.49');
  await click('[data-choice="1"]');await has('#scenario','2.82');
  await click('[data-topic="roman"]');await has('#scenario','1.594');
  await click('[data-topic="wrap"]');
  console.log('All prompts, raw records and cases matched.');
  await jump('lab');await shot('lab');await has('#panel','6.67');
  for(const id of ['budget','repo','recovery','trace'])await click('#sections [data-view="'+id+'"]');
  await click('[data-case="play"]');await has('#playRoute','暂停');await click('#playRoute');
  await click('.steps [data-step="3"]');await has('#decision','#66');
  assert.equal((await p.locator('#graph').textContent()).includes('n4'),false);
  await p.locator('#graph g[data-step="1"]').press('Enter');await has('#decision','#53');
  await click('[data-case="wrong"]');await has('#decision','未计时');
  await click('[data-case="duplicate"]');await has('#decision','沿用已有');
  await click('[data-case="noise"]');await has('#panel','超限');
  await click('[data-case="branch"]');
  await click('#sections [data-view="budget"]');await click('[data-cap="3"]');
  await click('[data-key="D03-2C"]');await has('#decision','#66');
  await click('[data-open="finder"]');await p.fill('#query','D03 #84');await p.keyboard.press('Enter');await has('#panel','#84');
  await click('[data-open="finder"]');await p.fill('#query','SQLite');await p.keyboard.press('Enter');
  assert.equal(await p.locator('#finder').isVisible(),false);
  await has('#stackText','pipeline_journal.py');
  await jump('architecture');await shot('architecture');
  for (let i=0;i<5;i++){await click('[data-layer="'+i+'"]');await has('#stackText','.py')}
  await click('[data-layer="2"]');await click('#stackText a');await has('#scenario','工单');
  await click('[data-choice="0"]');await has('#scenario','106242');
  await click('[data-topic="wrap"]');
  await click('[data-open="finder"]');await p.fill('#query','CPython');await p.keyboard.press('Enter');
  await has('#scenario','断言');
  await click('[data-open="system"]');await has('#sheet','隔离验证');await p.keyboard.press('Escape');
  await click('[data-open="license"]');await has('#sheet','Zope');await p.keyboard.press('Escape');
  for (const w of [320,375,390,740,768,1024,1366,1920]){
    await size(w,w<741?844:w===1366?768:900);await widthOk();
    for(const id of ['budget','repo','recovery','trace']){
      await click('#sections [data-view="'+id+'"]');await widthOk();
    }
    assert.ok(await p.evaluate(()=>[...document.querySelectorAll('.genShell > div,.heading,header nav,#layers,#sections')].every(n=>n.clientWidth+2>=n.scrollWidth)), 'overflow '+w);
    for (const id of ['stock','issues','roman','wrap']){
      await click('[data-topic="'+id+'"]');await widthOk();
      if(w===390){await jump('cases');await shot('m-'+id)}
    }
    for (const id of ['Q1','P2','N4','N2']){await click('[data-prompt="'+id+'"]');await widthOk()}
    if([390,1366].includes(w)){
      for(const id of ['top','generate','lab','architecture']){await jump(id);await shot(w+'-'+id)}
    }
    if(w<=740){await click('#hamburger');await click('#navLinks [href="#cases"]');await has('#scenario','66')}
  }
  console.log('Search, layers, keyboard and eight viewport sizes passed.');
  await p.goto(url+'#stock');await has('#scenario','2.82');
  await size(1440,900);await jump('architecture');await shot('stack');
  await p.emulateMedia({reducedMotion:'no-preference'});
  await click('[data-case="play"]');
  await p.waitForFunction(()=>document.querySelector('#playRoute')?.innerText.includes('重播'),null,{timeout:29000});
  await has('#panel','6.67');
  const mobile=await ctx.newPage();
  mobile.on('pageerror',err=>failures.push(err.message));
  await mobile.setViewportSize({width:390,height:844});
  await mobile.goto(url+'#issues');await mobile.waitForSelector('#scenario .seq');
  await mobile.locator('[data-choice="1"]').click();
  assert.ok((await mobile.locator('#scenario').innerText()).includes('109991'));
  await mobile.close();
  assert.deepEqual(failures,[]);
  console.log('PASS: 4 prompts, 4 cases and evidence, gallery tabs, search, playback, 5 stack layers, 8 widths, offline. No external requests or page errors.');
}
run().catch(e=>{console.error(e.message.slice(0,540),e.stack.split('\n').at(-1),failures.slice(0,3));process.exitCode=1}).finally(()=>browser?.close());

// Isolated Edge/Chromium test profile. Only the local app created by accept_workspace.py.
import {spawn} from "node:child_process";
import {join} from "node:path";
import {readFile,writeFile} from "node:fs/promises";
import assert from "node:assert/strict";
import {setTimeout as sleep} from "node:timers/promises";
import {once} from "node:events";

const [mode, origin, out, binary] = process.argv.slice(2);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const profile=join(out,"profile");
const edge=spawn(binary,["--headless=new","--no-first-run","--no-default-browser-check",
    "--disable-sync","--disable-extensions","--disable-background-networking","--disable-component-update",
    "--disable-features=msEdgeFirstRunExperience","--user-data-dir="+profile,
    "--remote-debugging-address=127.0.0.1","--remote-debugging-port=0","about:blank"],
    {windowsHide:true,stdio:"ignore"});
let ws,seq=0;
const waiting=new Map(), errors=[], checks=[];
async function until(f,label,seconds=15){
    const end=Date.now()+seconds*1000;
    while(Date.now()<end){
        const v=await f();
        if(v)return v;
        await sleep(120);
    }
    throw Error("Timed out waiting for "+label+" "+errors.join(","));
}
function send(method, params={}){
    return new Promise((resolve,reject)=>{
        const id=++seq;
        waiting.set(id,{resolve,reject});
        ws.send(JSON.stringify({id,method,params}));
    });
}
async function js(expression){
    const {exceptionDetails,result}=await send("Runtime.evaluate",{expression,awaitPromise:true,returnByValue:true});
    if(exceptionDetails)throw Error(exceptionDetails.exception.description);
    return result.value;
}
const sel=s=>"document.querySelector("+JSON.stringify(s)+")";
const ready=s=>until(()=>js("!!"+sel(s)),s,100);
const click=async s=>{await ready(s);await js(sel(s)+".click()")};
const fill=async (s,v)=>{await ready(s);await js(sel(s)+".value="+JSON.stringify(v))};
async function shot(name){
    assert.equal(await js("document.documentElement.scrollWidth<=innerWidth"),true,name+" overflows");
    const r=await send("Page.captureScreenshot",{captureBeyondViewport:true,format:"png"});
    await writeFile(join(out,name+".png"),Buffer.from(r.data,"base64"));
    checks.push(name);
}
const size=width=>send("Emulation.setDeviceMetricsOverride",{width,height:900,deviceScaleFactor:1,mobile:false});
async function submit(req){
    await fill("#requirement",req);
    await click("#draft");
}
async function keyboard(id){
    const s='[data-node="'+id+'"]';
    await js(sel(s)+".focus()");
    assert.equal(await js("document.activeElement.dataset.node"),id);
    for(const type of ["rawKeyDown","keyUp"])
        await send("Input.dispatchKeyEvent",{type,key:" ",code:"Space",windowsVirtualKeyCode:32});
    assert.equal(await js(sel(s)+".getAttribute('aria-pressed')"),"true");
    assert.equal(await js("document.activeElement.dataset.node"),id);
    checks.push("keyboard-"+id);
}
const unique="按首次出现顺序对字符串去重。";
const runs="按原顺序统计每段连续相同的整数，返回编号与次数。";
try {
    const port=await until(async()=>{
        try{return Number((await readFile(join(profile,"DevToolsActivePort"),"utf8")).split("\n")[0]);}
        catch{return false;}
    },"dedicated test profile");
    const page=await until(async()=>{
        const pages=await (await fetch("http://127.0.0.1:"+port+"/json/list")).json();
        return pages.find(p=>p.type==="page"&&p.url==="about:blank");
    },"test tab");
    ws=new WebSocket(page.webSocketDebuggerUrl);
    ws.onmessage=({data})=>{
        const m=JSON.parse(data);
        if(m.method==="Runtime.exceptionThrown")errors.push(m.params.exceptionDetails.text);
        const waiter=waiting.get(m.id);
        if(!waiter)return;
        waiting.delete(m.id);
        if(m.error)waiter.reject(Error(m.error.message));else waiter.resolve(m.result);
    };
    await once(ws,"open");
    const version=(await send("Browser.getVersion")).product;
    await send("Runtime.enable");
    await send("Page.enable");
    await send("Page.bringToFront");
    await size(1360);
    await send("Page.navigate",{url:origin+"/workspace"});
    await ready("#requirement");
    if(mode==="workspace"){
        await shot("compose");
        await submit("请联网执行命令 <img src=x onerror=alert(1)>");
        await ready('[data-status="unsupported"]');
        assert.equal(await js("document.images.length"),0);
        await shot("rejected");
        await click("#newTask");
        await submit("字符串去重");
        await ready("#answer");
        await shot("question");
        await fill("#answer",unique);
        await click("#revise");
        await ready("#start");
        assert.match(await js("document.body.innerText"),/unique_strings/);
        await shot("confirmation");
        await click("#pause");
        await click("#start");
        await click("#resume");
        await ready("#solution");
        assert.match(await js(sel("#timing")+".textContent"),/未测量/);
        assert.doesNotMatch(await js(sel("#timing")+".textContent"),/×|0%/);
        await click("#newTask");
        await submit(runs);
    } else {
        await submit(unique);
        await click("#optimize");
    }
    await click("#start");
    await ready("#solution");
    await ready('[data-node="n1"]');
    await keyboard("n1");
    assert.match(await js(sel("#diff")+".textContent"),mode==="workspace"?/\+= 2/:/sorted/);
    await keyboard("n0");
    assert.match(await js(sel("#finding")+".textContent"),/复现/);
    await keyboard("n1");
    if(mode==="views"){
        await ready('[data-node="n3"]');
        await keyboard("n3");
        assert.match(await js(sel("#timing")+".textContent"),/×/);
        assert.match(await js(sel("#cost")+".textContent"),/5/);
    }
    await shot("desktop");
    const report=await js("fetch(document.querySelector('#report').href).then(r=>r.ok?r.text():'')");
    assert.match(report,/EvoLab/);
    assert.doesNotMatch(report,/def |sha256|https?:|<script|按原顺序|首次出现|我的实验|[0-9a-f]{32}|[A-Za-z]:\\/i);
    await writeFile(join(out,"public.html"),report);
    await size(375);
    await keyboard("n0");
    await keyboard(await js(sel("#versions")+".dataset.recommended"));
    await shot("narrow");
    assert.deepEqual(errors,[]);
    await writeFile(join(out,"browser.json"),JSON.stringify({version,checks,errors}));
} finally {
    if(ws?.readyState===1){
        ws.send(JSON.stringify({id:++seq,method:"Browser.close"}));
        ws.close();
    }
    if(edge.exitCode===null)await Promise.race([once(edge,"exit"),sleep(2000)]);
    if(edge.exitCode===null)edge.kill();
}

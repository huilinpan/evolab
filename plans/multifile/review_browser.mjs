// Isolated Edge/Chromium test profile. Only the local app created by accept_patch_review.py.
import {spawn} from "node:child_process";
import {join} from "node:path";
import {readFile,writeFile} from "node:fs/promises";
import assert from "node:assert/strict";
import {setTimeout as sleep} from "node:timers/promises";
import {once} from "node:events";

const [profile, origin, out, binary] = process.argv.slice(2);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);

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
async function shot(name){
    assert.equal(await js("document.documentElement.scrollWidth<=innerWidth"),true,name+" overflows");
    const r=await send("Page.captureScreenshot",{captureBeyondViewport:true,format:"png"});
    await writeFile(join(out,name+".png"),Buffer.from(r.data,"base64"));
    checks.push(name);
}
const size=width=>send("Emulation.setDeviceMetricsOverride",{width,height:900,deviceScaleFactor:1,mobile:false});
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
    await send("Emulation.setScrollbarsHidden",{hidden:true});
    await size(1360);
    await send("Page.navigate",{url:origin+"/patch-review"});
    await ready("#undo summary");
    assert.equal(await js("document.scripts.length"),0);
    assert.equal(await js("document.querySelectorAll('#checks .row').length"),9);
    assert.equal(await js("document.querySelectorAll('#timing .metric').length"),4);
    assert.equal(await js("document.querySelectorAll('#scope .row').length"),3);
    const links=await js("Array.from(document.querySelectorAll('a[download]'), a=>a.pathname)");
    assert.deepEqual(links,["bundle.json","forward.diff","reverse.diff"].map(n=>"/patch-review/"+n));
    for(const path of links){
        const response=await fetch(origin+path);
        assert.equal(response.status,200);
        assert.match(response.headers.get("content-disposition"),/^attachment;/);
        await writeFile(join(out,path.split("/").at(-1)),Buffer.from(await response.arrayBuffer()));
    }
    assert.equal((await fetch(origin+"/patch-review/receipts.json")).status,404);
    checks.push("scope-checks-timing","read-only-downloads");
    await shot("desktop");
    await size(375);
    await js(sel("#undo summary")+".focus()");
    for(const type of ["rawKeyDown","keyUp"])
        await send("Input.dispatchKeyEvent",{type,key:" ",code:"Space",windowsVirtualKeyCode:32});
    assert.equal(await js(sel("#undo")+".open"),true);
    checks.push("keyboard-undo");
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

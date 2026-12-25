import test from "node:test";
import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import vm from "node:vm";
const source=(await readFile(new URL("../extension/activity.js",import.meta.url),"utf8")).replaceAll("export ","");
const url="https://one.google.com/u/1/ai/activity";
function read(times,flow=100,daily=20,alarm=""){
  const el=innerText=>({innerText,getAttribute:()=>"status",getClientRects:()=>[1],getBoundingClientRect:()=>({height:52})});
  const rows=times.map(t=>({...el(""),querySelectorAll:()=>[el("2026年1月2日 11:20:"+t),el("Google Flow 点数"),el("-9")]}));
  const table={...el("日期 类别 点数"),querySelectorAll:()=>[el("日期 类别 点数"),{...el(""),getBoundingClientRect:()=>({height:0})},...rows]};
  const document={readyState:"complete",body:{innerText:"Google Flow 活动记录 Google Flow 抵用金 "+flow+
    " 今天还剩 "+daily+" 个 Flow 点数。 系统会优先使用这些点数，且点数每天都会重置。 AI 点数 1,000"},
    querySelectorAll:s=>s.startsWith("table")?[table]:[el("第 1 – 10 行（共 25 行）"),...(alarm?[el(alarm)]:[])]};
  return vm.runInNewContext(source+"\nreadActivity(url)",{url,document,location:new URL(url),getComputedStyle:()=>({visibility:"visible"})});
}
const delta=vm.runInNewContext(source+"\ndelta");
test("second precision and independent daily and monthly spending",()=>{
  const before=read(["22","10","00"]);
  for(const pair of [[100,11],[91,20],[95,16]]){
    const result=delta(before,read(["45","22","10","00"],...pair));
    assert.equal(result.second,new Date(2026,0,2,11,20,45).getTime());
    assert.equal(result.debit,9);
  }
  assert.equal(read(["22","10"],100,20,"第 11 – 20 行（共 25 行）").error,"unverified");
  assert.equal(read(["22","10"],100,20,"unknown").error,"unverified");
  assert.equal(read(["22","10"],100,20,"验证您的身份").error,"unverified");
  assert.equal(read(["22","10"],100,20,"异常活动").error,"risk");
});
test("no inference from stale, conflicting or simultaneous entries",()=>{
  const before=read(["22","10","00"]);
  for(const after of [read(["22","10","00"]),read(["22","22","10","00"],91),
    read(["45","42","22","10"],91),read(["45","22","10","00"],100),
    read(["45","22","10","00"],90,21)])assert.throws(()=>delta(before,after));
});

const worker=(await readFile(new URL("../extension/worker.js",import.meta.url),"utf8")).replace(/^import .*$/gm,"");
test("only the paired activity page can supply one debit, no account fields leave Chrome",async()=>{
  const event=()=>({listeners:new Set(),addListener(fn){this.listeners.add(fn)},removeListener(fn){this.listeners.delete(fn)},
    fire(...args){return Promise.all([...this.listeners].map(fn=>fn(...args)))}});
  const project="10000000-0000-4000-8000-000000000001";
  const flow={id:1,url:"https://flow.google.com/u/1/project/"+project,active:true};
  const ledger={id:2,url,status:"complete"};
  const sent=[];
  const port={onDisconnect:event(),onMessage:event(),postMessage:m=>sent.push(m),disconnect(){throw Error("disconnect");}};
  let reloads=0,scripts=0;
  const chrome={
    action:{onClicked:event(),setBadgeBackgroundColor(){},setBadgeText(){},setTitle(){}},
    tabs:{onUpdated:event(),onRemoved:event(),get:id=>id===1?flow:ledger,
      async reload(id){assert.equal(id,2);reloads++;await this.onUpdated.fire(id,{status:"complete"});}},
    runtime:{onMessage:event(),getManifest:()=>({version:"0.2.5"}),connectNative:()=>port},
    scripting:{executeScript({target}){scripts++;return target.tabId===1?[{documentId:"flow",result:flow.url}]:
      [{documentId:"doc"+reloads,result:reloads?read(["51","22","10"],91):read(["22","10"])}]}}
  };
  vm.runInNewContext(worker,{chrome,readActivity(){},delta,setTimeout,clearTimeout});
  await chrome.action.onClicked.fire(flow);
  await port.onMessage.fire({ready:true,version:"0.2.5",paused_reason:null,generation:true});
  const act=action=>port.onMessage.fire({op:"story",project,action,nonce:"a".repeat(32),id:action});
  await act("billing-start");
  assert.equal(sent.at(-1).error,"unverified");
  await chrome.action.onClicked.fire({...ledger,url:url.replace("/u/1/","/u/2/")});
  await act("billing-check");
  assert.equal(sent.at(-1).error,"unverified");
  await chrome.action.onClicked.fire(ledger);
  await act("billing-check");
  assert.equal(sent.at(-1).state,"readable");
  assert.equal(reloads,0);
  await act("billing-start");
  assert.equal(sent.at(-1).state,"baseline");
  const count=scripts;
  await port.onMessage.fire({op:"story",project,action:"billing-cancel",nonce:"b".repeat(32),id:"wrong"});
  assert.equal(sent.at(-1).error,"unverified");
  await act("billing-cancel");
  assert.equal(sent.at(-1).state,"cleared");
  assert.equal(scripts,count);
  assert.equal(reloads,0);
  await act("billing-start");
  assert.equal(sent.at(-1).state,"baseline");
  await act("billing-end");
  assert.equal(sent.at(-1).debit,9);
  assert.deepEqual(Object.keys(sent.at(-1)).sort(),["debit","id","second","state"]);
  await act("billing-end");
  assert.equal(sent.at(-1).error,"unverified");
  assert.equal(reloads,1);
  // The project disconnects while the activity page is showing a challenge.
  await chrome.action.onClicked.fire(ledger);
  chrome.scripting.executeScript=()=>{
    port.onDisconnect.fire();
    return [{documentId:"doc",result:{error:"risk"}}];
  };
  await act("billing-check");
  assert.deepEqual({...sent.at(-1)},{project,version:"0.2.5",risk:true});
});

import test from "node:test";
import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import vm from "node:vm";

const load = name => readFile(new URL("../extension/"+name+".js",import.meta.url),"utf8");
const code = (await load("quote")).replace("export ","")+"\nquote(job)";
const worker = (await load("worker")).replace(/^import .*$/gm,"");
const project = "10000000-0000-4000-8000-000000000001";
const origin = "https://flow.google.com";
const pathname = "/project/"+project;

// A small Chinese composer fixture. Only the named controls can change the draft.
function composer(duration, price, options={}) {
  const clicks = [], selected = [], assets = ["a","b"];
  const el = (name, action=()=>{}, attrs={}) => ({
    getClientRects:()=>[1], isConnected:true, closest:()=>null,
    getAttribute:key=>key==="aria-label"?name:null,
    click(){ clicks.push(name); action(); }, ...attrs
  });
  const gallery = assets.map(src=>el("",undefined,{src}));
  const tiles = assets.map((n,i)=>el(n,undefined,{querySelectorAll:()=>[gallery[i]]}));
  if(options.duplicate) tiles.push(tiles[0]);
  const radios = ["视频","帧","720p","9:16","x1","图片","2K","中"].map(n=>
    options.icons ? el(null,undefined,{checked:true, innerText:"icon_name\n"+n,
      querySelector:()=>({innerText:"icon_name"})}) : el(n,function(){}, {checked:true}));
  let duringAnimation=0;
  const list = el("资源列表",undefined,{querySelectorAll:()=>assets.map((n,i)=>
    el(duration?n:n+" 图片",()=>{selected.push(gallery[i]);duringAnimation=options.animation||0;list.isConnected=false;}))});
  const buttons = [
    el("开始生成"),el("Flow 智能体",undefined,{innerText:"spark_off"}),
    el("选择模型系列",undefined,{innerText:options.model || (duration?"Omni 1.2 Flash":"Nano Banana 3")}),
    el("宽高比：9:16"),el("设置触发器"),
    ...["开始","结束","在提示框中添加素材"].map(n=>el(n,()=>{list.isConnected=true;}))
  ];
  const clear=el("清除提示",()=>selected.splice(0));
  let reads=0, seconds=options.seconds||duration;
  const document = {contains:()=>true,visibilityState:"visible",querySelectorAll(sel){
    const cost = options.unstable && reads>0 ? price+1 : price;
    if(sel==="a,[role=link]") reads++;
    if(sel==='img[alt="素材图片"]' && duringAnimation-->0) return [...selected,...gallery];
    const controls = {
      '[role="status"],[aria-live="assertive"]':options.notice?[el("",undefined,{innerText:options.notice})]:[],
      'dialog[open],[role="dialog"]':options.dialog?[el("",undefined,{innerText:options.dialog})]:[],
      '[role="alert"],[role="alertdialog"]':options.alert?[el("",undefined,{innerText:options.alert})]:[],
      'button,[role="button"]':selected.length?[...buttons,clear]:buttons,
      '[role="radio"],input[type=radio]':radios,
      'textarea,[contenteditable=true]':[el("您希望创作什么？",undefined,{closest:()=>document,tagName:"TEXTAREA",value:options.draft||""})],
      'img[alt="素材图片"]':selected,
      'img[alt="显示用户图片的图块"]':gallery,
      '[role=group]':tiles, '[role=listbox]':list.isConnected?[list]:[],
      '[role=slider],input[type=range]':[el("时长",undefined,{parentElement:{innerText:seconds+"秒"},
        dispatchEvent(e){ if(options.adjustable) seconds+=e.key==="ArrowRight"?1:-1; }})],
      'a,[role=link]':[el("",undefined,{innerText:cost+"个点数",parentElement:{innerText:"生成将消耗 "+cost+"个点数"}})]
    };
    return controls[sel]||[];
  }};
  return {clicks,selected,run:n=>vm.runInNewContext(code,{
    chrome:{runtime:{sendMessage:()=>clicks.length!==(options.disconnectAt??-1)}},
    job:{op:options.op,project,kind:duration===null?"image":"video",
      ...(duration===null?{}:{duration}),...options.message,assets:assets.slice(0,n),expectedURL:origin+(options.bound||"")+pathname},
    location:{origin,pathname:(options.prefix||"")+pathname,href:origin+(options.prefix||"")+pathname},document,
    KeyboardEvent:class {constructor(_,init){this.key=init.key;}},HTMLInputElement:class {},getComputedStyle:()=>({visibility:"visible"}),setTimeout:f=>f()
  })};
}

for (const [duration,n,price] of [[null,2,0],[13,1,47],[10,2,33]]) {
  test("read displayed credits and clear refs: "+duration+" / "+n, async()=>{
    const page=composer(duration,price);
    assert.equal((await page.run(n)).credits,price);
    assert.equal(page.selected.length,0);
    assert.equal(page.clicks.at(-1),"清除提示");
    assert(!page.clicks.includes("开始生成"));
    if(duration) assert.equal(page.clicks.includes("结束"),n===2);
  });
}
for (const options of [{duplicate:true},{draft:"writing"},{alert:"RISK_CHALLENGED"},
  {alert:"错误"},{notice:"积分不足"},{notice:"Too many requests"},{dialog:"验证您的身份"},
  {dialog:"Sign in again"},{notice:"账号异常"},{unstable:true},{seconds:6},{model:"other"}]) {
  test("stop on "+Object.keys(options)[0]+JSON.stringify(options),async()=>{
    const page=composer(8,17,options);
    const reply=await page.run(1);
    assert.equal(reply.error,options.alert==="RISK_CHALLENGED"||[options.notice,options.dialog].some(t=>/账号异常|验证您的身份/.test(t))?"risk":options.seconds?"slider":"unverified");
    assert(!page.clicks.includes("开始生成") && !page.clicks.includes("清除提示"));
    if(options.draft || options.alert || options.notice || options.dialog) assert.equal(page.clicks.length,0);
  });
}

test("only a clicked project document receives quotes, navigation disconnects",async()=>{
  const event=()=>({addListener(f){this.fire=f;}});
  const sent=[],targeted=[],badges=[],titles=[],colors=[];
  const tab={id:7,url:origin+"/u/2"+pathname,active:true};
  const port={onDisconnect:event(),onMessage:event(),postMessage:m=>sent.push(m),
    disconnect(){this.closed=true;}};
  const chrome={
    action:{onClicked:event(),setBadgeBackgroundColor({color}){colors.push(color);},setBadgeText({text}){badges.push(text);},setTitle({title}){titles.push(title);}},
    tabs:{onUpdated:event(),onRemoved:event(),get:()=>tab},
    runtime:{onMessage:event(),getManifest:()=>({version:"0.1.7"}),connectNative:()=>port},
    scripting:{executeScript({target,args}){
      targeted.push(target);
      return [{documentId:"doc",result:args?{credits:42}:tab.url}];
    }}
  };
  vm.runInNewContext(worker,{chrome,quote(){}});
  await chrome.action.onClicked.fire({...tab,url:"https://example.org"+pathname});
  assert.equal(targeted.length,0);
  await chrome.action.onClicked.fire(tab);
  const msg={op:"quote",project,id:"abc"};
  const state = {ready:true,version:"0.1.7",paused_reason:"本地保护已开启，未查询 Google 状态"};
  await port.onMessage.fire(state);
  assert.equal(badges.at(-1),"Ⅱ");
  assert.match(titles.at(-1),/暂停报价.*本地保护.*未查询 Google 状态/);
  const pauseColor=colors.at(-1);
  await port.onMessage.fire(msg);
  assert.equal(targeted.length,1);
  assert.equal(sent.at(-1).error,"blocked");
  await port.onMessage.fire({...state,paused_reason:null});
  assert.equal(badges.at(-1),"ON");
  assert.notEqual(colors.at(-1),pauseColor);
  await port.onMessage.fire(msg);
  assert.equal(targeted[1].documentIds[0],"doc");
  assert.equal(sent.at(-1).credits,42);
  chrome.tabs.onUpdated.fire(tab.id,{status:"loading"});
  assert(port.closed);
  await port.onMessage.fire(msg);
  assert.equal(targeted.length,2);
  await chrome.action.onClicked.fire(tab);
  chrome.runtime.lastError={message:"Specified native messaging host not found."};
  port.onDisconnect.fire();
  assert.equal(badges.at(-1),"OFF");
  assert.match(titles.at(-1),/not found/);
  chrome.runtime.lastError=undefined;
  await chrome.action.onClicked.fire(tab);
  port.onDisconnect.fire();
  assert.match(titles.at(-1),/本地连接已断开/);
  for(const end of [()=>chrome.action.onClicked.fire(tab),()=>chrome.tabs.onRemoved.fire(tab.id),
      ()=>chrome.tabs.onUpdated.fire(tab.id,{url:tab.url+"/edit"})]){
    port.closed=false;
    await chrome.action.onClicked.fire(tab);
    await end();
    assert(port.closed);
  }
});

test("custom duration reads back each displayed step in both directions",async()=>{
  for(const target of [5,13]){
    const page=composer(target,27,{seconds:9,adjustable:true});
    assert.equal((await page.run(1)).credits,27);
  }
});

test("numbered project route is bound to the original account path",async()=>{
  const page=composer(5,27,{prefix:"/u/2",bound:"/u/2"});
  assert.equal((await page.run(1)).credits,27);
  const switched=composer(5,27,{prefix:"/u/3",bound:"/u/2"});
  assert.equal((await switched.run(1)).error,"unverified");
  assert.equal(switched.clicks.length,0);
});

test("disconnect while reading price leaves the composer untouched from then on",async()=>{
  const page=composer(5,27,{disconnectAt:6});
  assert.equal((await page.run(1)).error,"unverified");
  assert.equal(page.selected.length,1);
  assert(!page.clicks.includes("清除提示"));
});

test("each action needs a live permit and a paused job never restarts",async()=>{
  const event=()=>({addListener(f){this.fire=f;}});
  const sent=[],decisions=[];
  const tab={id:7,url:origin+pathname,active:true};
  const sender={tab,documentId:"doc",url:tab.url};
  const port={onDisconnect:event(),onMessage:event(),postMessage:m=>sent.push(m),disconnect(){}};
  let finish,started;
  const running=new Promise(resolve=>{started=resolve;});
  const chrome={
    action:{onClicked:event(),setBadgeBackgroundColor(){},setBadgeText(){},setTitle(){}},
    tabs:{onUpdated:event(),onRemoved:event(),get:()=>tab},
    runtime:{onMessage:event(),getManifest:()=>({version:"0.1.7"}),connectNative:()=>port},
    scripting:{executeScript({args}){
      if(!args) return [{documentId:"doc",result:tab.url}];
      started();
      return new Promise(resolve=>{finish=resolve;});
    }}
  };
  vm.runInNewContext(worker,{chrome,quote(){}});
  await chrome.action.onClicked.fire(tab);
  const state={ready:true,version:"0.1.7",paused_reason:null};
  await port.onMessage.fire(state);
  const result=port.onMessage.fire({op:"quote",project,id:"q"});
  await running;
  const check=()=>chrome.runtime.onMessage.fire({op:"attached",id:"q"},sender,v=>decisions.push(v));
  assert.equal(check(),true);
  assert.equal(sent.at(-1).op,"check");
  await port.onMessage.fire({op:"permit",id:"old"});
  assert.deepEqual(decisions,[]);
  await port.onMessage.fire({op:"permit",id:"q"});
  assert.deepEqual(decisions,[true]);
  assert.equal(check(),true);
  await port.onMessage.fire({...state,paused_reason:"本地保护已开启，未查询 Google 状态"});
  await port.onMessage.fire(state);
  await port.onMessage.fire({op:"permit",id:"q"});
  check();
  assert.deepEqual(decisions,[true,false,false]);
  const overlap=port.onMessage.fire({op:"quote",project,id:"overlap"});
  assert.equal(sent.at(-1).error,"finishing");
  await overlap;
  finish([{documentId:"doc",result:{credits:22}}]);
  await result;
  assert(!sent.some(m=>"credits" in m));
  chrome.scripting.executeScript=()=>[{documentId:"doc",result:{credits:18}}];
  await port.onMessage.fire({op:"quote",project,id:"fresh"});
  assert.equal(sent.at(-1).credits,18);
});

test("inspect the clicked project without changing a draft or including duplicate names",async()=>{
  const page=composer(null,0,{op:"inspect",duplicate:true,draft:"untouched"});
  const result=await page.run(2);
  assert.deepEqual(Array.from(result.names),["b"]);
  assert.deepEqual(page.clicks,[]);
  assert.deepEqual(Object.keys(result),["names"]);
});

test("read icon-prefixed radio labels and wait for transient preview images",async()=>{
  for(const [duration,count,price] of [[null,2,0],[13,1,48],[10,2,30]]){
    const page=composer(duration,price,{icons:true,animation:4});
    assert.equal((await page.run(count)).credits,price);
    assert(!page.clicks.includes("开始生成"));
    assert.equal(page.clicks.filter(n=>n==="清除提示").length,1);
  }
});

test("persistent duplicate thumbnails never clear the composer or return a price",async()=>{
  const page=composer(10,30,{animation:99});
  assert.equal((await page.run(2)).stage,"selection");
  assert(!page.clicks.includes("清除提示"));
});

test("image quotes need no duration and malformed video jobs never become stills",async()=>{
  for(const message of [{kind:"video"},{kind:undefined},{kind:"image",duration:10},{kind:"video",duration:null}]){
    const page=composer(null,0,{message});
    assert.equal((await page.run(2)).stage,"parameters");
    assert.equal(page.clicks.length,0);
  }
  const draft=composer(null,0,{draft:"existing"});
  assert.equal((await draft.run(2)).stage,"draft");
  assert.equal(draft.clicks.length,0);
});

for(const stopped of [false,true])
test(stopped?"worker forwards a pre-click stop after permit":"commit permit is document scoped and single use",async()=>{
  const event=()=>({addListener(f){this.fire=f;}});
  const sent=[],decisions=[];
  const tab={id:7,url:origin+pathname,active:true};
  const sender={tab,documentId:"doc",url:tab.url};
  const port={onDisconnect:event(),onMessage:event(),postMessage:m=>sent.push(m),disconnect(){}};
  let finish,started;
  const running=new Promise(resolve=>{started=resolve;});
  const chrome={
    action:{onClicked:event(),setBadgeBackgroundColor(){},setBadgeText(){},setTitle(){}},
    tabs:{onUpdated:event(),onRemoved:event(),get:()=>tab},
    runtime:{onMessage:event(),getManifest:()=>({version:"0.1.7"}),connectNative:()=>port},
    scripting:{executeScript({args}){
      if(!args) return [{documentId:"doc",result:tab.url}];
      started();
      return new Promise(resolve=>{finish=resolve;});
    }}
  };
  vm.runInNewContext(worker,{chrome,quote(){}});
  await chrome.action.onClicked.fire(tab);
  const state={ready:true,version:"0.1.7",paused_reason:null,generation:true};
  await port.onMessage.fire(state);
  const result=port.onMessage.fire({op:"generate",project,id:"q"});
  await running;
  const commit=who=>chrome.runtime.onMessage.fire({op:"commit",id:"q",credits:30},who,v=>decisions.push(v));
  commit({...sender,documentId:"other"});
  assert.equal(commit(sender),true);
  await port.onMessage.fire({op:"commit_permit",id:"q"});
  commit(sender);
  assert.deepEqual(decisions,[false,true,false]);
  assert.equal(sent.filter(m=>m.op==="commit").length,1);
  if(stopped){
    finish([{documentId:"doc",result:{error:"unverified",stopped_before_click:true}}]);
    await result;
    assert.equal(sent.at(-1).stopped_before_click,true);
    assert.equal(sent.at(-1).id,"q");
    assert.ok(!sent.some(m=>m.clicked || m.op==="dispatched"));
    return;
  }
  const report=who=>chrome.runtime.onMessage.fire({op:"dispatched",id:"q"},who,()=>{});
  report({...sender,documentId:"other"});
  assert(!sent.some(m=>m.op==="dispatched"));
  report(sender);
  assert.equal(sent.filter(m=>m.op==="dispatched" && m.clicked).length,1);
  await port.onMessage.fire({op:"cancel",id:"q"});
  commit(sender);
  assert.deepEqual(decisions,[false,true,false,false]);
  finish([{documentId:"doc",result:{clicked:true}}]);
  await result;
});

test("PNG chunks only enter the opted-in active document for their own upload",async()=>{
  for(const mode of ["normal","paused","disabled","wrong-id","wrong-project","gap"]){
    const event=()=>({addListener(f){this.fire=f;}});
    const sent=[],runs=[];
    const tab={id:7,url:origin+pathname,active:true};
    const port={onMessage:event(),onDisconnect:event(),postMessage:m=>sent.push(m),disconnect(){}};
    const story=()=>{};
    const chrome={
      action:{onClicked:event(),setBadgeBackgroundColor(){},setBadgeText(){},setTitle(){}},
      tabs:{onUpdated:event(),onRemoved:event(),get:()=>tab},
      runtime:{onMessage:event(),getManifest:()=>({version:"0.2.0"}),connectNative:()=>port},
      scripting:{executeScript({args,func}){
        if(!args)return [{documentId:"doc",result:tab.url}];
        runs.push({args,func});
        return [{documentId:"doc",result:{state:"found"}}];
      }}
    };
    vm.runInNewContext(worker,{chrome,story,quote(){}});
    await chrome.action.onClicked.fire(tab);
    await port.onMessage.fire({ready:true,version:"0.2.0",paused_reason:mode==="paused"?"pause":null,generation:mode!=="disabled"});
    await port.onMessage.fire({op:"png",id:"first",project:mode==="wrong-project"?"other":project,
      offset:mode==="gap"?393216:0,data:"YWJj"});
    await port.onMessage.fire({op:"story",project,id:mode==="wrong-id"?"other":"first",action:"upload",size:3});
    if(mode==="normal"){
      assert.equal(runs.length,1);
      assert.equal(runs[0].func,story);
      assert.deepEqual(Array.from(runs[0].args[0].chunks),["YWJj"]);
      assert.equal(sent.at(-1).state,"found");
    }else assert.equal(runs.length,0,mode);
  }
});

for (const [file, fn] of [["story","story"],["editor","editorTrip"],["original","original"]]) {
  test(file+" stops on visible account notices before sending any action", async()=>{
    const source=(await load(file)).replace("export ","");
    const expectedURL=origin+pathname+(file==="original"?"/edit/"+project:"");
    for (const notice of ["账号异常","Verify your identity","Too many requests","异常活动"]) {
      let observed=false;
      const document={visibilityState:"visible",querySelectorAll(sel){
        if (!sel.includes('role="status"')) return [];
        observed=true;
        return [{innerText:notice,getClientRects:()=>[1]}];
      }};
      const input=file==="original"?"expectedURL":"{expectedURL,project,action:'watch'}";
      const reply=await vm.runInNewContext(source+"\n"+fn+"("+input+")",{
        expectedURL, project, document, location:{origin,href:expectedURL,pathname},
        getComputedStyle:()=>({visibility:"visible"})
      });
      assert(observed);
      assert.equal(reply.error,notice==="Too many requests"?"unverified":"risk");
    }
  });
}

function automatic(options={}) {
  const event=()=>({addListener(f){this.fire=f;}});
  const ports=[],badges=[],timers=[];
  const tab={id:7,url:origin+"/u/2"+pathname,active:true,status:"complete"};
  const chrome={
    action:{onClicked:event(),setBadgeBackgroundColor(){},setBadgeText({text}){badges.push(text);},setTitle(){}},
    tabs:{onUpdated:event(),onRemoved:event(),get:()=>tab,query:()=>[tab]},
    runtime:{onInstalled:event(),onMessage:event(),getManifest:()=>({version:"1"}),connectNative(){
      const port={onDisconnect:event(),onMessage:event(),sent:[],postMessage(m){this.sent.push(m);},disconnect(){this.closed=true;}};
      ports.push(port);
      return port;
    }},
    scripting:{executeScript:()=>[{documentId:"doc",result:tab.url}]}
  };
  vm.runInNewContext(worker,{chrome,quote(){},editorTrip(){},story(){},setTimeout:f=>timers.push(f)});
  const settle=()=>new Promise(r=>setImmediate(r));
  return {chrome,ports,badges,timers,tab,settle,
    load:async()=>{chrome.tabs.onUpdated.fire(tab.id,{status:"complete"},tab);await settle();}};
}
const readyMessage={ready:true,version:"1",paused_reason:null,generation:true};

test("a loaded project page connects once and marks the attempt automatic",async()=>{
  const page=automatic();
  await page.load();
  await page.load();
  assert.equal(page.ports.length,1);
  assert.deepEqual({...page.ports[0].sent[0]},{project,version:"1",auto:true});
  await page.ports[0].onMessage.fire(readyMessage);
  assert.equal(page.badges.at(-1),"G");
});
test("extension reload reconnects an open project, other pages are left alone",async()=>{
  const page=automatic();
  for(const url of ["https://example.org"+pathname,origin+"/",origin+pathname+"/edit/"+project]) {
    page.chrome.tabs.onUpdated.fire(7,{status:"complete"},{...page.tab,url});
  }
  await page.settle();
  assert.equal(page.ports.length,0);
  await page.chrome.runtime.onInstalled.fire();
  assert.equal(page.ports.length,1);
});
test("a manual disconnect stays until the page loads again",async()=>{
  const page=automatic();
  await page.load();
  await page.ports[0].onMessage.fire(readyMessage);
  await page.chrome.action.onClicked.fire(page.tab);
  assert(page.ports[0].closed);
  page.chrome.tabs.onUpdated.fire(7,{title:"x"},page.tab);
  await page.settle();
  assert.equal(page.ports.length,1);
});
test("an automatic refusal is silent, a busy host is retried a few times",async()=>{
  const page=automatic();
  await page.load();
  await page.ports[0].onMessage.fire({error:"project"});
  assert.equal(page.badges.at(-1),"");
  assert.equal(page.timers.length,0);
  await page.load();
  await page.ports[1].onMessage.fire({error:"busy"});
  await page.timers[0]();
  assert.equal(page.ports.length,3);
  for(let i=2;i<=5;i++) {
    await page.ports[i].onMessage.fire({error:"busy"});
    if(page.timers[i-1]) await page.timers[i-1]();
  }
  assert.equal(page.timers.length,4);
  assert.equal(page.ports.length,6);
});
test("a background tab refuses work without dropping the connection",async()=>{
  const page=automatic();
  await page.load();
  const [port]=page.ports;
  await port.onMessage.fire(readyMessage);
  page.tab.active=false;
  await port.onMessage.fire({op:"quote",project,id:"abc"});
  assert.equal(port.sent.at(-1).error,"inactive");
  assert(!port.closed);
  page.tab.active=true;
  await port.onMessage.fire({op:"quote",project,id:"abd"});
  assert.equal(port.sent.at(-1).id,"abd");
});
test("a page loading in the background does not take the only connection",async()=>{
  const page=automatic();
  page.chrome.tabs.onUpdated.fire(8,{status:"complete"},{...page.tab,id:8,active:false});
  await page.settle();
  assert.equal(page.ports.length,0);
});
test("a challenge seen after the connection closed still reaches a local host",async()=>{
  const page=automatic();
  await page.load();
  const [port]=page.ports;
  await port.onMessage.fire(readyMessage);
  let finish;
  page.chrome.scripting.executeScript=()=>new Promise(r=>{finish=r;});
  const work=port.onMessage.fire({op:"generate",project,id:"abc"});
  await page.settle();
  port.onDisconnect.fire();
  finish([{documentId:"doc",result:{error:"risk",clicked:true}}]);
  await work;
  assert.equal(page.ports.length,2);
  assert.deepEqual({...page.ports[1].sent[0]},{project,version:"1",risk:true});
});
test("a challenge in the editor survives a tab that closes at the same moment",async()=>{
  for(const broken of ["tab","port"]) {
    const page=automatic();
    await page.load();
    const [port]=page.ports;
    await port.onMessage.fire(readyMessage);
    page.chrome.scripting.executeScript=()=>{
      if(broken==="tab") page.chrome.tabs.get=()=>{throw Error("closed");};
      else port.postMessage=()=>{throw Error("closed");};
      return [{documentId:"doc",result:{error:"risk"}}];
    };
    await port.onMessage.fire({op:"story",action:"find",project,id:"abc"});
    const last=broken==="tab"?port.sent.at(-1):page.ports[1].sent[0];
    assert(last.error==="risk" || last.risk===true,broken);
  }
});

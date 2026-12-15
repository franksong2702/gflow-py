import test from "node:test";
import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import vm from "node:vm";

const source=async file=>readFile(new URL("../extension/"+file+".js",import.meta.url),"utf8");
const code=(await source("original")).replace("export ","")+"\noriginal(url, approved)";
const worker=(await source("worker")).replace(/^import .*$/gm,"");
const url="https://flow.google.com/u/2/project/10000000-0000-4000-8000-000000000001/edit/20000000-0000-4000-8000-000000000002";

function scene(video, problem) {
  const clicks=[], location={href:url};
  const el=(innerText,attrs={})=>({innerText,isConnected:true,getClientRects:()=>[1],
    closest:q=>q==="[role=menu]"?menu:null,getAttribute:k=>attrs[k]??null,click:()=>clicks.push(innerText)});
  const heading=el("still"),trigger=el("download",{"aria-controls":"bound","aria-expanded":"true"});
  const expected=video?"720p\n原始尺寸":"2K\n原始大小 (2K)";
  const item=el(expected);
  const options=[el("1080p\n已高清重塑"),el("270p\nGIF 动画")];
  if(problem!=="missing")options.push(item);
  if(problem==="duplicate")options.push(el(expected));
  if(problem==="disabled")item.disabled=true;
  const menu={...el("menu"),id:problem==="foreign"?"other":"bound",querySelectorAll:()=>options};
  const document={visibilityState:"visible",querySelectorAll:q=>{
    if(q.startsWith("h1"))return [heading];
    if(q.startsWith("[role=alert"))return problem==="risk"?[el("异常活动")]:[];
    if(q==="[role=menu]")return [menu];
    if(q.includes("下载媒体内容"))return [trigger];
    if(q.includes(video?"完成场景编辑":"完成修改"))return [el("done")];
    return [];
  }};
  return {clicks,expected,run:approved=>vm.runInNewContext(code,{
    location,url,document,approved,getComputedStyle:()=>({visibility:"visible"}),
    setTimeout:f=>{if(problem==="navigated")location.href+="1";if(problem==="renamed")heading.innerText="changed";f();}
  })};
}
for(const video of [false,true]){
  test("identify then request only the original: "+video,async()=>{
    const page=scene(video);
    const choice=await page.run(null);
    assert.equal(choice.kind,video?"video":"image");
    assert.deepEqual(page.clicks,[]);
    assert.equal((await page.run(choice)).requested,true);
    assert.deepEqual(page.clicks,[page.expected]);
  });
}
for(const problem of ["navigated","renamed","duplicate","missing","foreign","disabled","risk"]){
  test("no original click on "+problem,async()=>{
    const page=scene(true,problem);
    const result=await page.run({kind:"video",title:"still"});
    assert.equal(result.error,problem==="risk"?"risk":"unverified");
    assert.deepEqual(page.clicks,[]);
  });
}

test("confirmation needs two toolbar gestures on the same document and expires",async()=>{
  const event=()=>({addListener(f){this.fire=f;}});
  const targets=[],tab={url,id:1,active:true};
  let time=0;
  const chrome={
    action:{onClicked:event(),setBadgeBackgroundColor(){},setBadgeText(){},setTitle(){}},
    tabs:{onRemoved:event(),onUpdated:event(),get:()=>tab},
    runtime:{onMessage:event(),getManifest:()=>({version:"test"})},
    scripting:{executeScript({target,args}){
      targets.push([target.documentIds?.[0],!!args[1]]);
      return [{documentId:"doc",result:args[1]?{requested:true,kind:"video"}:{title:"clip",kind:"video"}}];
    }}
  };
  vm.runInNewContext(worker,{chrome,original(){},Date:{now:()=>time},setTimeout(){}});
  const press=()=>chrome.action.onClicked.fire(tab);
  await press();await press();
  time=21000;await press();
  chrome.tabs.onUpdated.fire(1,{status:"loading"});
  time+=1000;await press();
  time+=1000;await press();
  assert.deepEqual(targets,[[undefined,false],[undefined,false],[undefined,false],["doc",true]]);
});

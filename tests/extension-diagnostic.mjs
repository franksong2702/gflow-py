import test from "node:test";
import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import vm from "node:vm";

const load=name=>readFile(new URL("../extension/diagnostic/"+name,import.meta.url),"utf8");
const manifest=JSON.parse(await load("manifest.json"));
const worker=(await load("worker.js")).replace(/^import .*$/gm,"");

test("standalone diagnostic only runs on an explicitly clicked active project",async()=>{
  assert.deepEqual(manifest.permissions.sort(),["activeTab","scripting"]);
  assert(!manifest.host_permissions && !manifest.content_scripts && !manifest.externally_connectable);
  const calls=[],badges=[],titles=[];
  let onClick;
  const chrome={
    action:{onClicked:{addListener(fn){onClick=fn;}},setBadgeText:b=>badges.push(b.text),setTitle:b=>titles.push(b.title)},
    scripting:{executeScript:async req=>{
      calls.push(req);
      return [{result:{stage:"done",sync:false,readySync:true,closed:true,same:true}}];
    }}
  };
  vm.runInNewContext(worker,{chrome,diagnose(){}});
  const url="https://flow.google.com/u/4/project/10000000-0000-4000-8000-000000000001";
  await onClick({id:1,url,active:false});
  await onClick({id:1,url:url+"/edit/other",active:true});
  await onClick({id:1,url:url.replace("flow.google.com","example.org"),active:true});
  assert.equal(calls.length,0);
  const tab={id:2,url,active:true};
  await Promise.all([onClick(tab),onClick(tab)]);
  assert.equal(calls.length,1);
  assert.equal(calls[0].target.tabId,2);
  assert.deepEqual([...calls[0].args],[url]);
  assert.deepEqual(badges,["…","OK"]);
  assert(!titles[0].includes(url));
});

test("scene check only advances one shot per explicit click and stops after three", async()=>{
  const source=(await readFile(new URL("../scripts/scene_check/worker.js",import.meta.url),"utf8"))
    .replace(/^import .*$/gm,"");
  const jobs=[];
  let onClick,badge="";
  const chrome={
    action:{onClicked:{addListener(fn){onClick=fn;}},getBadgeText:()=>badge,
      setBadgeText:b=>{badge=b.text;},setTitle(){}},
    scripting:{executeScript:async req=>{
      jobs.push(req.args[0]);
      return [{result:{stage:"done"}}];
    }}
  };
  vm.runInNewContext(source,{chrome,quote(){},names:["a","b","c","d"]});
  const tab={id:1,active:true,url:"https://flow.google.com/project/10000000-0000-4000-8000-000000000001"};
  await Promise.all([onClick(tab),onClick(tab)]);
  assert.equal(jobs.length,1);
  await onClick(tab);
  await onClick(tab);
  await onClick(tab);
  assert.deepEqual(jobs.map(j=>[j.op,j.kind,j.duration,...j.assets]),[
    ["diagnose","image",undefined,"a","b"],["diagnose","video",13,"c"],["diagnose","video",10,"c","d"]
  ]);
  badge="STOP";
  await onClick(tab);
  assert.equal(jobs.length,3);
  badge="";
  vm.runInNewContext(source,{chrome,quote(){},names:["a","b","c","d"],tailOnly:true});
  await onClick(tab);
  await onClick(tab);
  assert.deepEqual(jobs.slice(3).map(j=>[j.op,j.duration,...j.assets]),[["diagnose",10,"c","d"]]);
});

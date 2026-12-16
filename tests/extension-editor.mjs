import assert from "node:assert/strict";
import {webcrypto} from "node:crypto";
import {readFile} from "node:fs/promises";
import vm from "node:vm";
import test from "node:test";

const worker=(await readFile(new URL("../scripts/originals_check/worker.js",import.meta.url),"utf8"))
  .replace(/^import .*$/gm,"");
const sha=async v=>Buffer.from(await webcrypto.subtle.digest("SHA-256",new TextEncoder().encode(v))).toString("hex");
for(const scenario of ["success","wrong-project","wrong-editor","interrupted","tab-changed"]){
  test("originals check: "+scenario,async()=>{
    let activate, badge;
    const tab={id:1,active:true,url:"https://flow.google.com/project/aaaaaaaa-0000-0000-0000-000000000001"};
    const config={project:await sha(tab.url),names:["a","b","c","d"],videos:[]};
    for(let i=0;i<6;i++)config.videos.push(["Clip "+i,await sha(String(i))]);
    if(scenario==="wrong-project")config.project=await sha("different");
    const calls=[];
    const chrome={action:{onClicked:{addListener(f){activate=f;}},setBadgeText({text}){badge=text;},setTitle(){}},
      tabs:{get:()=>tab},scripting:{executeScript({target,args:[msg]}){
        if(msg.names)return [{documentId:"doc",result:{ids:msg.names}}];
        assert.deepEqual([...target.documentIds],["doc"]);
        assert.equal(msg.download,true);
        assert.equal(msg.expectedDigest,config.videos[calls.length][1]);
        calls.push(msg.title);
        const editor=scenario==="wrong-editor"?"other":String(calls.length-1);
        if(scenario==="tab-changed")tab.active=false;
        if(scenario==="interrupted"&&calls.length===3)return [{documentId:"doc",result:{error:"risk"}}];
        return [{documentId:"doc",result:{state:"requested",editor}}];
      }}};
    vm.runInNewContext(worker,{chrome,config,editorTrip(){},crypto:webcrypto,TextEncoder,setTimeout:f=>f()});
    await Promise.all([activate(tab),activate(tab)]);
    const count={success:6,"wrong-project":0,"wrong-editor":1,interrupted:3,"tab-changed":1}[scenario];
    assert.equal(calls.length,count);
    assert.equal(badge,scenario==="success"?"OK":"!"+count);
  });
}

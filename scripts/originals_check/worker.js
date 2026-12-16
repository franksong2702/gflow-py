import {editorTrip} from "./editor.js";
import {config} from "./config.js";
const hash=async v=>Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",
  new TextEncoder().encode(v))),x=>x.toString(16).padStart(2,"0")).join("");
let busy=false;
async function badge(text,title){
  await chrome.action.setBadgeText({text});
  await chrome.action.setTitle({title:"Flow Originals Check · "+title});
}
chrome.action.onClicked.addListener(async tab=>{
  if(busy)return;
  busy=true;
  let step=0;
  try{
    const expectedURL=tab.url;
    if(!tab.active || await hash(expectedURL)!==config.project)throw Error("project");
    const target={tabId:tab.id};
    async function call(params){
      const [r]=await chrome.scripting.executeScript({target,func:editorTrip,args:[{expectedURL,...params}]});
      if(!r.documentId || (target.documentIds && target.documentIds[0]!==r.documentId))throw Error("document");
      target.documentIds=[r.documentId];
      if(r.result?.error)throw Error(r.result.error+" "+r.result.stage+(r.result.attempted?" attempted":""));
      const now=await chrome.tabs.get(tab.id);
      if(now.url!==expectedURL || !now.active)throw Error("tab");
      return r.result;
    }
    await badge("A","checking references");
    const images=await call({names:config.names});
    if(images.ids.length!==config.names.length)throw Error("references");
    const seen=new Set();
    for(const [title,digest] of config.videos){
      step++;
      await badge(String(step),"checking "+step);
      const r=await call({title,expectedDigest:digest,download:true});
      if(r.state!=="requested" || seen.has(r.editor) || await hash(r.editor)!==digest)throw Error("identity");
      seen.add(r.editor);
      await new Promise(resolve=>setTimeout(resolve,1800));
    }
    await badge("OK",images.ids.length+" references, "+seen.size+" original requests. Verify files locally.");
  }catch(e){
    await badge("!"+step,"Stopped "+step+" "+e.message.slice(0,70));
  }finally{busy=false;}
});

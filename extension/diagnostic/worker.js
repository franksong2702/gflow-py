import { diagnose } from "./probe.js";

let busy=false;
chrome.action.onClicked.addListener(async tab=>{
  if(busy || !tab.active || !/^https:\/\/flow\.google\.com\/(?:u\/\d+\/)?project\/[a-f0-9-]{36}$/.test(tab.url||""))return;
  busy=true;
  const tabId=tab.id;
  try {
    await chrome.action.setBadgeText({tabId,text:"…"});
    const [reply]=await chrome.scripting.executeScript({
      target:{tabId},func:diagnose,args:[tab.url]
    });
    const r=reply.result;
    await chrome.action.setTitle({tabId,title:"Composer Check "+JSON.stringify(r)});
    await chrome.action.setBadgeText({tabId,text:r?.stage==="done" && r.same && r.closed ? "OK" : "STOP"});
  } catch {
    await chrome.action.setBadgeText({tabId,text:"ERR"});
  } finally {busy=false;}
});

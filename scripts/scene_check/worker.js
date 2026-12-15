import {quote} from "./probe.js";

// One toolbar gesture per scene. No timers, background connection or automatic next shot.
let busy=false;
chrome.action.onClicked.addListener(async tab=>{
  const project=/^https:\/\/flow\.google\.com\/(?:u\/\d+\/)?project\/([a-f0-9-]{36})$/.exec(tab.url||"")?.[1];
  if(busy || !tab.active || !project)return;
  busy=true;
  const tabId=tab.id;
  try {
    const previous=await chrome.action.getBadgeText({tabId});
    const index=typeof tailOnly!=="undefined" && tailOnly ? (previous===""?2:-1) : ["","1","2"].indexOf(previous);
    if(index<0)return;
    await chrome.action.setBadgeText({tabId,text:"…"});
    const job={op:"diagnose",project,expectedURL:tab.url,kind:index?"video":"image",
      assets:index?names.slice(2,index===1?3:4):names.slice(0,2),
      prompt:"素材与构图检查 "+(index+1)+"\n保持主体和竖屏构图。",credits:0};
    if(index)job.duration=index===1?13:10;
    const [reply]=await chrome.scripting.executeScript({target:{tabId},func:quote,args:[job]});
    const result=reply.result;
    await chrome.action.setTitle({tabId,title:"Scene Check "+(index+1)+" "+JSON.stringify(result)});
    await chrome.action.setBadgeText({tabId,text:result?.stage==="done"?String(index+1):"STOP"});
  } catch {
    await chrome.action.setBadgeText({tabId,text:"ERR"});
  } finally {busy=false;}
});

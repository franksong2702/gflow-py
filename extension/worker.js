import { readActivity, delta } from "./activity.js";
import { editorTrip } from "./editor.js";
import { story } from "./story.js";
import { original } from "./original.js";
import { quote } from "./quote.js";

const version = chrome.runtime.getManifest().version;
const projectURL = /^https:\/\/flow\.google\.com\/(?:u\/\d+\/)?project\/([a-f0-9-]{36})(?:[?#].*)?$/;
let session;
// A revoked script can still be finishing a click. Keep its document reserved
// until executeScript settles, even if the native port reconnects.
const running = new Set();

function badge(text, title) {
  const color = text === "Ⅱ" ? "#A65B0B" : text === "ON" ? "#16745C" : "#475569";
  chrome.action.setBadgeBackgroundColor({color});
  chrome.action.setBadgeText({text});
  chrome.action.setTitle({title});
}

function settle(current, allowed) {
  const reply = current.pending;
  current.pending = undefined;
  if (reply) reply(allowed);
}

function cancel(current) {
  current.trip = false;
  current.busy = false;
  current.render = false;
  settle(current, false);
}

function stop(current, reason) {
  if (!current || session !== current) return;
  session = undefined;
  cancel(current);
  current.port.disconnect();
  badge(reason ? "OFF" : "", reason || "Connect this Flow project for quotes");
}

chrome.tabs.onRemoved.addListener(id => {
  forgetOriginal(id);
  if (session?.activity?.id===id) session.activity=undefined;
  if (session?.id === id) stop(session);
});
function allowedURL(current,url) {
  return current.url===url || (current.trip && typeof url==="string" &&
    url.startsWith(current.url+"/edit/") && /^[a-f0-9-]{36}$/.test(url.slice(current.url.length+6)));
}
chrome.tabs.onUpdated.addListener((id, change, tab) => {
  if(session?.activity?.id===id && change.url && change.url!==session.activity.url)session.activity=undefined;
  if (change.status === "loading" || change.url) forgetOriginal(id);
  if(session?.id===id && ((change.url && !allowedURL(session,change.url)) ||
      (change.status==="loading" && !session.trip))) stop(session);
  if(change.status==="complete" && tab?.active && projectURL.test(tab.url||"")) connect(tab,true);
});
// Reloading the extension leaves open project pages without a load event.
chrome.runtime.onInstalled?.addListener(async()=>{
  for(const tab of await chrome.tabs.query({url:"https://flow.google.com/*",active:true}))
    if(tab.status==="complete" && projectURL.test(tab.url||"")) await connect(tab,true);
});

// A disconnected port cannot cancel an injected script already running.
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  const current = session;
  if(message?.op==="dispatched") {
    if(current?.busy && current.render && current.spent && !current.pending &&
       message.id===current.busy && sender.tab?.id===current.id &&
       sender.documentId===current.documentId && sender.url===current.url) {
      current.port.postMessage({op:"dispatched",id:current.busy,clicked:true});
    }
    respond(false);
    return;
  }
  if (!current?.busy || current.paused || current.pending || !(message?.op==="attached" || (message?.op==="commit" && current.render && !current.spent)) ||
      message.id!==current.busy || sender.tab?.id!==current.id ||
      sender.documentId!==current.documentId || !allowedURL(current,sender.url)) {
    respond(false);
    return;
  }
  // Check the local pause marker before every click or slider adjustment.
  current.pending = respond;
  try {
    current.committing=message.op==="commit";
    if(current.committing) current.spent=true;
    current.port.postMessage(current.committing ? {op:"commit",id:current.busy,credits:message.credits} :
      {op:"check", id:current.busy});
    return true;
  } catch {
    stop(current, "本地连接已断开");
  }
});

// The connection closed while the page script was still running. A challenge it
// saw must still pause the profile, so hand it to a fresh local host.
function reportRisk(project) {
  badge("!", "页面提示异常活动，已停止");
  try {
    const port = chrome.runtime.connectNative("org.gflow.quote");
    port.onDisconnect.addListener(() => void chrome.runtime.lastError);
    port.postMessage({project,version,risk:true});
  } catch { /* The badge still tells the operator to stop. */ }
}
function relayRisk(current, reply) {
  try {
    if (session !== current) throw Error();
    current.port.postMessage(reply);
  } catch { reportRisk(current.project); }
}

async function handle(current, msg) {
  if (session !== current) return;
  if (msg.op==="permit" || msg.op==="commit_permit" || msg.op==="cancel") {
    if (current.busy && msg.id===current.busy) {
      if (msg.op==="cancel") cancel(current);
      else settle(current, !current.paused && (msg.op==="commit_permit")===!!current.committing);
    }
    return;
  }
  if (msg.error) {
    // An automatic attempt on some other project is expected to be refused.
    if (current.auto && !current.ready) {
      stop(current);
      // The previous page's host may still be exiting. A few local attempts only.
      if (msg.error==="busy" && current.tries<4) setTimeout(()=>connect(current.tab,true,current.tries+1),1500);
      return;
    }
    const reasons = {
      profile:"本地档案名称无效，请检查扩展注册",
      version:"扩展与本地程序版本不符，请重新加载扩展",
      permissions:"本地目录权限异常，请检查 GFLOW_HOME",
      busy:"已有项目连接，请先断开原连接",
      project:"请打开有效的 Flow 项目"
    };
    return stop(current, reasons[msg.error] || "本地程序拒绝连接");
  }
  if (msg.ready && msg.version === version) {
    current.ready = true;
    current.enabled = msg.generation===true;
    current.paused = msg.paused_reason !== null;
    if (current.paused) cancel(current);
    if (current.paused) badge("Ⅱ", "已连接 · 暂停报价 · " + (msg.paused_reason || "状态未知"));
    else if(current.enabled) badge("G", "已连接 · 已允许生成 · 点击断开");
    else badge("ON", "已连接 · 可报价 · 点击断开");
    return;
  }
  if (msg.op==="png") {
    if(!current.enabled || current.paused || current.busy || msg.project!==current.project ||
       msg.offset%393216!==0 || msg.offset>=12582912 || msg.data.length>524288) return stop(current);
    if(msg.offset===0) current.png={id:msg.id,chunks:[]};
    if(current.png?.id!==msg.id || current.png.chunks.length*393216!==msg.offset) return stop(current);
    current.png.chunks.push(msg.data);
    return;
  }
  const png=current.png;
  current.png=undefined;
  if (msg.op==="story" && msg.action==="upload" && png?.id!==msg.id) return stop(current);
  if (!(["inspect","quote"].includes(msg.op) || (current.enabled && ["generate","story"].includes(msg.op))) || msg.project !== current.project || current.busy) return stop(current);
  if (current.paused !== false) {
    current.port.postMessage({id:msg.id,error:"blocked"});
    return;
  }
  if (running.has(current.documentId)) {
    current.port.postMessage({id:msg.id,error:"finishing"});
    return;
  }
  running.add(current.documentId);
  current.busy = msg.id;
  current.trip=msg.op==="story" && ["references","find","editor-download"].includes(msg.action);
  current.render=msg.op==="generate";
  current.spent=false;
  try {
    if(msg.op==="story" && msg.action==="billing-cancel"){
      // Local only. A delayed cleanup must never discard another take's baseline.
      const pair=current.activity;
      const matched=pair?.before && /^[a-f0-9]{32}$/.test(msg.nonce) && pair.nonce===msg.nonce;
      if(matched){
        delete pair.before;
        delete pair.nonce;
      }
      current.port.postMessage({id:msg.id,...(matched?{state:"cleared"}:{error:"unverified"})});
      return;
    }
    const tab = await chrome.tabs.get(current.id);
    if (current.busy!==msg.id) return;
    if (tab.url !== current.url || session !== current) throw Error();
    if (!tab.active) {
      current.port.postMessage({id:msg.id,error:"inactive"});
      return;
    }
    if(msg.op==="story" && ["billing-check","billing-start","billing-end"].includes(msg.action)){
      const result=await activityRead(current,msg);
      if(result.error==="risk") return relayRisk(current,{id:msg.id,error:"risk"});
      if(session===current && current.busy===msg.id)
        current.port.postMessage({id:msg.id,...result});
      return;
    }
    const tracking = msg.op==="story" && msg.action==="find" && msg.media;
    if(tracking && (!current.receipt || current.receipt.media!==msg.media))throw Error();
    const [response] = await chrome.scripting.executeScript({
      target: {tabId: current.id, documentIds: [current.documentId]},
      func: current.trip?editorTrip:msg.op==="story"?story:quote, args: [{...msg, collectBaseline:current.render, ...(tracking?{baseline:current.receipt.baseline}:{}), ...(msg.op==="story" && png?.id===msg.id ? {chunks:png.chunks}:{}), expectedURL:current.url}]
    });
    if (response.result?.error==="risk") {
      // Before anything that can wait or fail. The page may already be closing.
      return relayRisk(current,{...response.result,id:msg.id});
    }
    if (session !== current) return;
    if (response.documentId !== current.documentId) return;
    if(current.trip && (await chrome.tabs.get(current.id)).url!==current.url)
      return stop(current,"项目地址已变化，检查页面后重新连接");
    if(current.render && current.busy===msg.id && response.result?.baseline){
      const {media,baseline}=response.result;
      current.receipt={media,baseline};
      delete response.result.baseline;
    }
    if (current.busy===msg.id) {
      current.port.postMessage({id:msg.id, ...response.result});
    }
  } catch {
    if (current.busy===msg.id) stop(current, "项目页已变化、未激活或脚本执行失败");
  } finally {
    running.delete(current.documentId);
    if (current.busy===msg.id) cancel(current);
  }
}

chrome.action.onClicked.addListener(async tab => {
  if (reading) return;
  if(session && /^https:\/\/one\.google\.com\/(?:u\/\d+\/)?ai\/activity\/?(?:\?[^#]*)?$/.test(tab.url||"")){
    if(session.busy || session.paused || !session.enabled || session.activity?.before)return;
    const slot=address=>address.match(/^https:\/\/[^/]+\/u\/(\d+)\//)?.[1];
    if(!slot(session.url) || slot(session.url)!==slot(tab.url)){
      session.activity=undefined;
      return badge("!", "请从当前项目打开原账号的点数记录");
    }
    session.activity={id:tab.id,url:tab.url};
    return badge("G","已连接 · 已选定只读点数页");
  }
  if (session) return stop(session);
  if (selection && selection.tabId!==tab.id) forgetOriginal(selection.tabId);
  if (/^https:\/\/flow\.google\.com\/(?:u\/\d+\/)?project\/[a-f0-9-]{36}\/edit\/[a-f0-9-]{36}$/.test(tab.url||"")) return existing(tab);
  selection=undefined;
  if (!projectURL.test(tab.url || "")) return badge("?", "Open a Flow project first");
  await connect(tab,false);
});

// Automatic attempts run once per page load. The host accepts them only for the
// bound project, so a manual disconnect lasts until that page loads again.
let connecting=false;
async function connect(tab, auto, tries=0) {
  if (session || connecting) return;
  connecting=true;
  try {
    if (tries) {
      tab = await chrome.tabs.get(tab.id);
      if (!tab.active || !projectURL.test(tab.url||"")) return;
    }
    const project = projectURL.exec(tab.url)[1];
    const [doc] = await chrome.scripting.executeScript({
      target: {tabId:tab.id}, func: () => location.href
    });
    if (session) return;
    if (!doc.documentId || doc.result !== tab.url) {
      if (!auto) badge("OFF", "项目地址已变化，请重新确认");
      return;
    }
    const port = chrome.runtime.connectNative("org.gflow.quote");
    const current = session = {id:tab.id, url:tab.url, project, documentId:doc.documentId, port, auto, tries, tab};
    port.onDisconnect.addListener(() => {
      const reason = chrome.runtime.lastError?.message;
      if (session === current) {
        session = undefined;
        cancel(current);
        badge("OFF", reason || "本地连接已断开，点击扩展可重新连接");
      }
    });
    port.onMessage.addListener(msg => handle(current,msg));
    port.postMessage({project,version,...(auto?{auto:true}:{})});
  } catch {
    if (!auto) badge("OFF", "无法访问当前页面，请在 Flow 项目页授权");
  } finally {
    connecting=false;
  }
}

// Two explicit toolbar gestures on the same existing editor. No native RPC can
// enter this path. Keep selection in memory only, scoped to one tab and document.
let selection, reading=false;
chrome.tabs.onActivated?.addListener(({tabId})=>{
  if (selection && selection.tabId!==tabId) forgetOriginal(selection.tabId);
});
function forgetOriginal(tabId) {
  if (selection?.tabId===tabId) {
    selection=undefined;
    badge("", "Connect this Flow project for quotes");
  }
}

async function existing(tab) {
  if (reading || running.size) return;
  reading=true;
  const prior=selection;
  selection=undefined;
  try {
    const now=Date.now();
    const approved=prior && prior.tabId===tab.id && prior.url===tab.url && now<prior.until;
    if (approved && now<prior.after) {selection=prior; return;}
    if (prior) badge("", "Connect this Flow project for quotes");
    const target={tabId:tab.id};
    if (approved) target.documentIds=[prior.documentId];
    const [reply]=await chrome.scripting.executeScript({
      target, func:original, args:approved?[tab.url,prior.item]:[tab.url]
    });
    if (reply.result?.error==="risk") return reportRisk(tab.url.match(/\/project\/([a-f0-9-]{36})/)[1]);
    const active=await chrome.tabs.get(tab.id);
    if (!active.active || active.url!==tab.url || !reply.documentId || !reply.result) throw Error();
    const item=reply.result;
    if (item.error) throw Error();
    if (approved) {
      if (reply.documentId!==prior.documentId || item.requested!==true || item.kind!==prior.item.kind) throw Error();
      return badge("", "已请求原件，请在浏览器中核实下载结果");
    }
    if (!item.title || !["image","video"].includes(item.kind)) throw Error();
    selection={item,url:tab.url,tabId:tab.id,documentId:reply.documentId,after:Date.now()+600,until:Date.now()+20000};
    const label=item.kind==="video"?"720p 视频":"2K 图片";
    const armed=selection;
    badge("↓", "已识别"+label+" · 20 秒内再点一次下载原件");
    setTimeout(()=>{if(selection===armed) forgetOriginal(tab.id);},20000);
  } catch {
    badge("!", "无法核实原件，请检查页面和下载记录，未自动重试");
  } finally {
    reading=false;
  }
}

// The selected activity tab stays bound to this connection only.
async function activityRead(current, msg) {
  const pair=current.activity;
  const check=async()=>{
    if(!pair || current.activity!==pair || session!==current || current.paused || current.busy!==msg.id)
      throw Error("disconnected");
    const tab=await chrome.tabs.get(pair.id);
    if(tab.url!==pair.url || tab.pendingUrl || tab.status!=="complete")throw Error("changed");
    const [doc]=await chrome.scripting.executeScript({target:{tabId:pair.id},func:readActivity,args:[pair.url]});
    if(doc?.result?.error==="risk")throw Error("risk");
    if(!doc?.documentId || !doc.result?.entries || current.activity!==pair || session!==current ||
       current.paused || current.busy!==msg.id)throw Error("unverified");
    return doc;
  };
  try {
    const prev=await check();
    if(msg.action==="billing-check")return {state:"readable"};
    if(msg.action==="billing-start"){
      if(pair.before) throw Error("unresolved");
      pair.before=prev.result;
      pair.nonce=msg.nonce;
      return {state:"baseline"};
    }
    if(!pair.before || pair.nonce!==msg.nonce)throw Error("missing");
    // One explicit refresh after a verified result. Never poll or retry the page.
    await new Promise((resolve,reject)=>{
      const done=ok=>{clearTimeout(timer);chrome.tabs.onUpdated.removeListener(listener);ok?resolve():reject(Error("timeout"));};
      const listener=(id,change)=>{
        if(id!==pair.id)return;
        if(change.url && change.url!==pair.url)done(false);
        else if(change.status==="complete")done(true);
      };
      const timer=setTimeout(()=>done(false),12000);
      chrome.tabs.onUpdated.addListener(listener);
      chrome.tabs.reload(pair.id).catch(()=>done(false));
    });
    const next=await check();
    if(next.documentId===prev.documentId)throw Error("stale");
    const result=delta(pair.before,next.result);
    delete pair.before;
    return {state:"matched",...result};
  }catch(e){
    current.activity=undefined;
    return {error:e.message==="risk"?"risk":"unverified"};
  }
}

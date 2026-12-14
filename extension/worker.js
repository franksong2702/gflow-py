import { quote } from "./quote.js";

const version = chrome.runtime.getManifest().version;
const projectURL = /^https:\/\/flow\.google\.com\/(?:u\/\d+\/)?project\/([a-f0-9-]{36})(?:[?#].*)?$/;
let session;

function badge(text, title) {
  chrome.action.setBadgeText({text});
  chrome.action.setTitle({title});
}

function stop(current, reason) {
  if (!current || session !== current) return;
  session = undefined;
  current.port.disconnect();
  badge(reason ? "OFF" : "", reason || "Connect this Flow project for quotes");
}

chrome.tabs.onRemoved.addListener(id => {
  if (session?.id === id) stop(session);
});
chrome.tabs.onUpdated.addListener((id, change) => {
  if (session?.id === id && (change.status === "loading" || change.url)) stop(session);
});

// A disconnected port cannot cancel an injected script already running.
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  respond(Boolean(session?.busy && !session.paused && message?.op==="attached" && message.id===session.busy &&
    sender.tab?.id===session.id && sender.documentId===session.documentId && sender.url===session.url));
});

async function handle(current, msg) {
  if (session !== current) return;
  if (msg.error) {
    const reasons = {
      version:"扩展与本地程序版本不符，请重新加载扩展",
      permissions:"本地目录权限异常，请检查 GFLOW_HOME",
      busy:"已有项目连接，请先断开原连接",
      project:"请打开有效的 Flow 项目"
    };
    return stop(current, reasons[msg.error] || "本地程序拒绝连接");
  }
  if (msg.ready && msg.version === version) {
    current.paused = msg.paused_reason !== null;
    if (current.paused) badge("PAUSE", "已连接 · 暂停报价 · " + (msg.paused_reason || "状态未知"));
    else badge("ON", "已连接 · 可报价 · 点击断开");
    return;
  }
  if (msg.op !== "quote" || msg.project !== current.project || current.busy) return stop(current);
  if (current.paused !== false) {
    current.port.postMessage({id:msg.id,error:"blocked"});
    return;
  }
  current.busy = msg.id;
  try {
    const tab = await chrome.tabs.get(current.id);
    if (!tab.active || tab.url !== current.url || session !== current) throw Error();
    const [response] = await chrome.scripting.executeScript({
      target: {tabId: current.id, documentIds: [current.documentId]},
      func: quote, args: [{...msg, expectedURL:current.url}]
    });
    if (session !== current || response.documentId !== current.documentId) return;
    current.port.postMessage({id:msg.id, ...response.result});
  } catch {
    stop(current, "项目页已变化、未激活或脚本执行失败");
  } finally {
    current.busy = false;
  }
}

chrome.action.onClicked.addListener(async tab => {
  if (session) return stop(session);
  const project = projectURL.exec(tab.url || "")?.[1];
  if (!project) return badge("?", "Open a Flow project first");
  try {
    const [doc] = await chrome.scripting.executeScript({
      target: {tabId:tab.id}, func: () => location.href
    });
    if (session) return;
    if (!doc.documentId || doc.result !== tab.url) return badge("OFF", "项目地址已变化，请重新确认");
    const port = chrome.runtime.connectNative("org.gflow.quote");
    const current = session = {id:tab.id, url:tab.url, project, documentId:doc.documentId, port};
    port.onDisconnect.addListener(() => {
      const reason = chrome.runtime.lastError?.message;
      if (session === current) {
        session = undefined;
        badge("OFF", reason || "连接已结束或已超过 15 分钟");
      }
    });
    port.onMessage.addListener(msg => handle(current,msg));
    port.postMessage({project,version});
  } catch {
    badge("OFF", "无法访问当前页面，请在 Flow 项目页授权");
  }
});

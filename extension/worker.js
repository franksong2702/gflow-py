import { quote } from "./quote.js";

const version = chrome.runtime.getManifest().version;
const projectURL = /^https:\/\/flow\.google\.com\/(?:u\/\d+\/)?project\/([a-f0-9-]{36})(?:[?#].*)?$/;
let session;

function badge(text, title) {
  chrome.action.setBadgeText({text});
  chrome.action.setTitle({title});
}

function stop(current) {
  if (!current || session !== current) return;
  session = undefined;
  current.port.disconnect();
  badge("", "Connect this Flow project for quotes");
}

chrome.tabs.onRemoved.addListener(id => {
  if (session?.id === id) stop(session);
});
chrome.tabs.onUpdated.addListener((id, change) => {
  if (session?.id === id && (change.status === "loading" || change.url)) stop(session);
});

// A disconnected port cannot cancel an injected script already running.
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  respond(Boolean(session?.busy && message?.op==="attached" && message.id===session.busy &&
    sender.tab?.id===session.id && sender.documentId===session.documentId && sender.url===session.url));
});

async function handle(current, msg) {
  if (session !== current) return;
  if (msg.ready && msg.version === version) {
    badge("ON", "Flow quotes connected · click to disconnect");
    return;
  }
  if (msg.op !== "quote" || msg.project !== current.project || current.busy) return stop(current);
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
    stop(current);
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
    if (!doc.documentId || doc.result !== tab.url || session) return;
    const port = chrome.runtime.connectNative("org.gflow.quote");
    const current = session = {id:tab.id, url:tab.url, project, documentId:doc.documentId, port};
    port.onDisconnect.addListener(() => {
      void chrome.runtime.lastError;
      if (session === current) {
        session = undefined;
        badge("OFF", "Disconnected · check gflow extension doctor");
      }
    });
    port.onMessage.addListener(msg => handle(current,msg));
    port.postMessage({project,version});
  } catch {
    badge("OFF", "Unable to attach · check gflow extension doctor");
  }
});

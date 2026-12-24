// Isolated-world project controls. No navigation, network API or generation button.
export async function story({id, expectedURL, project, action, media, sha, chunks, size}) {
  let stage;
  const stop = () => { throw Error("unverified"); };
  const all = (sel, root=document) => [...root.querySelectorAll(sel)]
    .filter(e => e.getClientRects().length && getComputedStyle(e).visibility==="visible");
  const only = xs => xs.length===1 ? xs[0] : stop();
  const enabled = e => e.isConnected && !e.disabled && e.getAttribute("aria-disabled")!=="true" &&
    !e.closest("form,[inert],[aria-hidden=true]");
  const wait = () => new Promise(resolve=>setTimeout(resolve,150));
  function guard() {
    if(location.origin!=="https://flow.google.com" || location.href!==expectedURL ||
       location.pathname.replace(/^\/u\/\d+\//,"/")!=="/project/"+project ||
       document.visibilityState!=="visible") stop();
    const notices = all('[role="status"],[aria-live="assertive"]');
    if(notices.some(e=>/异常活动|账号异常|验证您的身份|人机验证|unusual activity|verify (?:your identity|it.s you)|captcha|RISK_CHALLENGED/i.test(e.innerText))) throw Error("risk");
    if(notices.some(e=>/验证|登录已过期|重新登录|账号异常|请求过多|积分不足|达到.{0,8}限制|verify|sign in again|session expired|too many requests|quota exceeded|insufficient credits|account (?:restricted|suspended)/i.test(e.innerText))) stop();
    const warnings=all('[role=alert],[role=alertdialog],[role=dialog],dialog[open]');
    if(warnings.some(e=>/异常活动|账号异常|验证您的身份|人机验证|unusual activity|verify (?:your identity|it.s you)|captcha|RISK_CHALLENGED/i.test(e.innerText))) throw Error("risk");
    if(warnings.length) stop();
  }
  async function permit() {
    guard();
    if(await chrome.runtime.sendMessage({op:"attached",id})!==true) stop();
    guard();
  }
  // Flow words this surface differently on an empty gallery and during a drag.
  const DROP=/^(拖放文件以便上传|拖放媒体以上传|拖放文件以上传|拖放媒体文件|拖放文件|Drop files to upload|Drop media files?)$/i;
  function zones() {
    const found=all('[aria-label],[role=region],[role=button],main,p,span,div,h1,h2,h3').filter(e=>{
      const own=[...e.childNodes].filter(n=>n.nodeType===3).map(n=>n.data).join("").trim();
      return DROP.test(e.getAttribute("aria-label")||"") || DROP.test(own) ||
        (e.matches("[role=region],[role=button],main") && DROP.test(e.innerText.trim()));
    });
    // A labelled region and its caption are one surface. Keep the inner element.
    return found.filter(e=>!found.some(o=>o!==e && e.contains(o)));
  }
  async function image() {
    stage="upload_file";
    if(!/^[a-f0-9]{64}$/.test(sha)) stop();
    const name="gf-"+sha.slice(0,24)+".png";
    const tiles=()=>all('[role=group]').filter(e=>e.getAttribute("aria-label")===name);
    if(action==="upload" && !tiles().length) {
      const file=new File(chunks.map(c=>Uint8Array.from(atob(c),s=>s.charCodeAt(0))),name,{type:"image/png"});
      if(file.size!==size || size>12582912) stop();
      const hash=await crypto.subtle.digest("SHA-256",await file.arrayBuffer());
      if(Array.from(new Uint8Array(hash),x=>x.toString(16).padStart(2,"0")).join("")!==sha) stop();
      const dt=new DataTransfer();
      dt.items.add(file);
      stage="upload_zone";
      await permit();
      const inputs=[...document.querySelectorAll('input[type=file]')].filter(e=>
        e.accept.split(",").some(s=>["image/*","image/png",".png"].includes(s.trim())));
      if(!inputs.length) {
        // Use only the application's explicit file drop surface. Never open
        // a system chooser or select a different, unrelated file input.
        if(tiles().length || all("button").some(e=>e.getAttribute("aria-label")==="清除提示"))stop();
        const drag=type=>new DragEvent(type,{bubbles:true,cancelable:true,composed:true,dataTransfer:dt});
        const entered=[document.body];
        document.body.dispatchEvent(drag("dragenter"));
        try {
          for(let i=0;i<10 && !zones().length;i++) { await wait(); guard(); }
          await permit();
          const zone=only(zones());
          if(tiles().length || zone.closest("form,[inert],flow-base-prompt-box")) stop();
          stage="upload_drop";
          entered.push(zone);
          zone.dispatchEvent(drag("dragenter"));
          if(zone.dispatchEvent(drag("dragover"))) stop();
          entered.length=0;
          stage="upload_wait";
          zone.dispatchEvent(drag("drop"));
        } finally {
          // Nothing was handed over. Withdraw the drag so no overlay stays open.
          for(const e of entered.reverse()) e.dispatchEvent(drag("dragleave"));
        }
      } else {
      const input=only(inputs);
      if(tiles().length || input.disabled || input.files.length || input.closest("form,[inert]")) stop();
      stage="upload_wait";
      input.files=dt.files;
      input.dispatchEvent(new Event("change",{bubbles:true}));
      }
    }
    stage="upload_wait";
    for(let i=0;i<120;i++) {
      guard();
      const matches=tiles();
      if(matches.length) {
        const imgs=all('img[alt="显示用户图片的图块"][data-media-id]',only(matches));
        if(imgs.length) return {state:"found",media:only(imgs).dataset.mediaId};
      }
      await wait();
    }
    stop();
  }
  function video() {
    const el=only(all("[data-media-id]").filter(e=>e.dataset.mediaId===media));
    const card=el.closest('[role=group]');
    if(!card || card.getAttribute("aria-invalid")==="true") stop();
    if(card.getAttribute("aria-busy")==="true" || all('[role=progressbar]',card).length) return null;
    if(!card.querySelector("video")) stop();
    return only(all('button[aria-label="下载媒体内容"]',card));
  }
  // Read only. Reports what each visible video card shows, without opening any.
  function results() {
    const cards=all('[role=group]').filter(e=>!e.querySelector('[role=group]') &&
      (e.querySelector('video,button[aria-label="重复使用提示"]') || all('[role=progressbar]',e).length));
    if(cards.length>100) stop();
    return {state:"listed",results:cards.map(card=>{
      const ids=new Set([card,...card.querySelectorAll("[data-media-id]")].map(e=>e.getAttribute("data-media-id")).filter(Boolean));
      const title=(card.getAttribute("aria-label")||"").trim();
      return {title:title.slice(0,100),complete:title.length<=100 && !title.includes("…"),media:ids.size===1?[...ids][0]:null,
        pending:card.getAttribute("aria-busy")==="true" || all('[role=progressbar]',card).length>0,
        failed:card.getAttribute("aria-invalid")==="true",
        player:!!card.querySelector("video"),download:all('button[aria-label="下载媒体内容"]',card).length===1};
    })};
  }
  try {
    guard();
    if(action==="results") return results();
    if(action==="upload" || action==="lookup") return await image();
    const trigger=video();
    if(action==="watch") return {media,state:trigger?"ready":"pending"};
    if(action!=="original" || !trigger || all("[role=menu]").length) stop();
    await permit();
    if(video()!==trigger || !enabled(trigger)) stop();
    trigger.click();
    for(let i=0;i<20;i++) {
      await wait();
      guard();
      if(!all("[role=menu]").length) continue;
      await permit();
      const menu=only(all("[role=menu]"));
      if(video()!==trigger || !menu.id || trigger.getAttribute("aria-controls")!==menu.id ||
         trigger.getAttribute("aria-expanded")!=="true") stop();
      const item=only(all("button[role=menuitem]",menu).filter(e=>
        e.innerText.trim().replace(/\s+/g," ")==="720p 原始尺寸"));
      if(!enabled(item) || item.closest("[role=menu]")!==menu) stop();
      item.click();
      return {media,state:"requested"};
    }
    stop();
  } catch(e) {
    return {error:e.message==="risk"?"risk":"unverified",...(stage?{stage}:{})};
  }
}

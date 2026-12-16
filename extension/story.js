// Isolated-world project controls. No navigation, network API or generation button.
export async function story({id, expectedURL, project, action, media, sha, chunks, size}) {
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
    if(notices.some(e=>/异常活动|unusual activity|RISK_CHALLENGED/i.test(e.innerText))) throw Error("risk");
    if(notices.some(e=>/验证|登录已过期|重新登录|账号异常|请求过多|积分不足|达到.{0,8}限制|verify|sign in again|session expired|too many requests|quota exceeded|insufficient credits|account (?:restricted|suspended)/i.test(e.innerText))) stop();
    const warnings=all('[role=alert],[role=alertdialog],[role=dialog],dialog[open]');
    if(warnings.some(e=>/异常活动|unusual activity|RISK_CHALLENGED/i.test(e.innerText))) throw Error("risk");
    if(warnings.length) stop();
  }
  async function permit() {
    guard();
    if(await chrome.runtime.sendMessage({op:"attached",id})!==true) stop();
    guard();
  }
  async function image() {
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
      await permit();
      const inputs=[...document.querySelectorAll('input[type=file]')].filter(e=>
        e.accept.split(",").some(s=>["image/*","image/png",".png"].includes(s.trim())));
      if(!inputs.length) {
        // Use only the application's explicit file drop surface. Never open
        // a system chooser or select a different, unrelated file input.
        if(tiles().length || all("button").some(e=>e.getAttribute("aria-label")==="清除提示"))stop();
        const drag=type=>new DragEvent(type,{bubbles:true,cancelable:true,dataTransfer:dt});
        document.body.dispatchEvent(drag("dragenter"));
        await wait();
        await permit();
        const zone=only(all('[role=region],[role=button],main,[aria-label]').filter(e=>
          /^(拖放文件以便上传|拖放媒体以上传|拖放文件以上传|Drop files to upload)$/i.test(e.getAttribute("aria-label")||e.innerText.trim())));
        if(tiles().length || zone.closest("form,[inert]") || zone.dispatchEvent(drag("dragover")))stop();
        zone.dispatchEvent(drag("drop"));
      } else {
      const input=only(inputs);
      if(tiles().length || input.disabled || input.files.length || input.closest("form,[inert]")) stop();
      input.files=dt.files;
      input.dispatchEvent(new Event("change",{bubbles:true}));
      }
    }
    for(let i=0;i<100;i++) {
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
  try {
    guard();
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
    return {error:e.message==="risk"?"risk":"unverified"};
  }
}

// Shared by the production worker and the existing-originals-only acceptance build.
// Stay in the same SPA document. Never edit, submit or request an upscale.
export async function editorTrip({expectedURL, title, editor, expectedDigest, prompt, download=false, id, names, baseline, card}) {
  let stage="project", attempted=false;
  const stop=()=>{throw Error("unverified");};
  const visible=e=>e.getClientRects().length && getComputedStyle(e).visibility==="visible";
  const all=(sel,root=document)=>[...root.querySelectorAll(sel)].filter(visible);
  const only=xs=>xs.length===1?xs[0]:stop();
  const label=e=>e.getAttribute("aria-label")||e.innerText.trim();
  const buttons=n=>all("button").filter(e=>label(e)===n);
  const uuid=/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/;
  const project=()=>location.href===expectedURL;
  function current() {
    const prefix=expectedURL+"/edit/";
    const value=location.href.startsWith(prefix)?location.href.slice(prefix.length):"";
    return uuid.test(value)?value:null;
  }
  function guard(){
    if(!/^https:\/\/flow\.google\.com\/(?:u\/\d+\/)?project\/[a-f0-9-]{36}$/.test(expectedURL) ||
       (!project()&&!current()) || document.visibilityState!=="visible")stop();
    const notices = all('[role="status"],[aria-live="assertive"]');
    if(notices.some(e=>/异常活动|账号异常|验证您的身份|人机验证|unusual activity|verify (?:your identity|it.s you)|captcha|RISK_CHALLENGED/i.test(e.innerText))) throw Error("risk");
    if(notices.some(e=>/验证|登录已过期|重新登录|账号异常|请求过多|积分不足|达到.{0,8}限制|verify|sign in again|session expired|too many requests|quota exceeded|insufficient credits|account (?:restricted|suspended)/i.test(e.innerText))) stop();
    const warnings=all('[role=alert],[role=alertdialog],dialog[open],[role=dialog]');
    if(warnings.some(e=>/异常活动|账号异常|验证您的身份|人机验证|unusual activity|verify (?:your identity|it.s you)|captcha|RISK_CHALLENGED/i.test(e.innerText)))throw Error("risk");
    if(warnings.length)stop();
  }
  async function until(fn){
    for(let i=0;i<40;i++){
      guard();
      const value=fn();
      if(value)return value;
      await new Promise(r=>setTimeout(r,100));
    }
    stop();
  }
  async function click(find){
    guard();
    const url=location.href;
    if(id && await chrome.runtime.sendMessage({op:"attached",id})!==true)stop();
    guard();
    const el=find();
    if(location.href!==url || !visible(el) || !el.isConnected || el.disabled ||
       el.getAttribute("aria-disabled")==="true" || el.closest("form,[inert],[aria-hidden=true]"))stop();
    el.click();
  }
  const groups=()=>all('[role=group]');
  // The same reading as the result list, so an ID from there picks the same card.
  const shown=e=>{
    const ids=new Set([e,...e.querySelectorAll("[data-media-id]")].map(x=>x.getAttribute("data-media-id")).filter(Boolean));
    return ids.size===1?[...ids][0]:null;
  };
  const videos=()=>groups().filter(e=>e.querySelector('button[aria-label="重复使用提示"]'));
  function identify(name,key){
    guard();
    if(current()!==key || label(only(all('h1,[role=heading][aria-level="1"]')))!==name ||
       buttons("完成场景编辑").length!==1 || buttons("完成修改").length)stop();
    return only(buttons("下载媒体内容"));
  }
  async function original(name,key){
    stage="original";
    if(all('[role=menu]').length)stop();
    await click(()=>identify(name,key));
    function ready(){
      stage="editor-check";
      const trigger=identify(name,key);
      stage="expanded";
      if(trigger.getAttribute("aria-expanded")!=="true")return null;
      stage="menu";
      const menus=all('[role=menu]');
      if(!menus.length)return null;
      const menu=only(menus);
      if(!menu.id || trigger.getAttribute("aria-controls")!==menu.id)return null;
      stage="720p";
      const items=all('button[role=menuitem]',menu).filter(e=>
        e.innerText.trim().replace(/\s+/g," ")==="720p 原始尺寸");
      if(!items.length)return null;
      const choice=only(items);
      if(choice.closest('[role=menu]')!==menu)stop();
      if(!choice.disabled && !choice.closest('[inert],[aria-hidden=true]'))return choice;
      return null;
    }
    const choice=await until(ready);
    await new Promise(r=>setTimeout(r,200));
    await click(()=>{
      if(ready()!==choice)stop();
      stage="download";
      attempted=true;
      return choice;
    });
    await new Promise(r=>setTimeout(r,1200));
    await until(()=>!all('[role=menu]').length);
  }
  async function visit(name){
    stage="card";
    await click(()=>{
      if(!project() || !name || name.includes("…"))stop();
      return only(videos().filter(e=>label(e)===name && (!card || shown(e)===card)));
    });
    stage="editor";
    const key=await until(()=>buttons("完成场景编辑").length && buttons("下载媒体内容").length &&
      all('h1,[role=heading][aria-level="1"]').some(e=>label(e)===name) && current());
    identify(name,key);
    // Keep editor and media namespaces distinct. Extract only the UUID,
    // never a signed source URL. Missing evidence requires operator review.
    const mediaIds=new Set(all("video").map(v=>v.getAttribute("data-media-id")).filter(v=>uuid.test(v)));
    const media=mediaIds.size===1?[...mediaIds][0]:null;
    let match=editor===key;
    if(expectedDigest){
      const buf=await crypto.subtle.digest("SHA-256",new TextEncoder().encode(key));
      match=Array.from(new Uint8Array(buf),x=>x.toString(16).padStart(2,"0")).join("")===expectedDigest;
    }
    if(prompt){
      stage="prompt";
      if(buttons("展开提示").length)await click(()=>only(buttons("展开提示")));
      await until(()=>buttons("收起提示").length);
      identify(name,key);
      match=(!editor || editor===key) && document.body.innerText.split(/\n{2,}/).some(
        text=>text.trim()===prompt.trim());
      if(!match && (!editor||editor===key)){
        match=all("div,p,span").some(e=>e.innerText.trim()===prompt.trim());
      }
    }
    if(match && download)await original(name,key);
    stage="return";
    await click(()=>{
      identify(name,key);
      return only(buttons("返回按钮，用于前往上一页"));
    });
    await until(()=>project() && buttons("设置触发器").length && videos().length);
    return match?{state:download?"requested":"found",editor:key,title:name,media}:null;
  }
  try{
    guard();
    if(!project() || buttons("清除提示").length || buttons("设置触发器").length!==1)stop();
    if(names){
      stage="images";
      const ids=names.map(n=>{
        const group=only(groups().filter(e=>label(e)===n));
        const img=only(all('img[alt="显示用户图片的图块"]',group));
        const mid=img.getAttribute("data-media-id");
        if(!uuid.test(mid))stop();
        return mid;
      });
      if(!ids.length || new Set(ids).size!==ids.length)stop();
      return {state:"found",ids};
    }
    if(prompt && (download || editor || expectedDigest))stop();
    if(!expectedDigest && !editor && !prompt)stop();
    if(download && !expectedDigest && !editor)stop();
    if(title){
      const verified=await visit(title);
      if(!verified)stop();
      return verified;
    }
    stage="candidates";
    if(!prompt || download)stop();
    if(all('[role=progressbar],[aria-busy=true]').length)return {state:"pending"};
    const snapshot=()=>videos().map(label).sort();
    const candidates=snapshot();
    if(new Set(candidates).size!==candidates.length)stop();
    if(baseline){
      const fresh=candidates.filter(n=>!baseline.includes(n));
      if(fresh.length!==1)stop();
      const match=await visit(fresh[0]);
      if(!match || JSON.stringify(snapshot())!==JSON.stringify(candidates))stop();
      return match;
    }
    let found=null;
    for(const n of candidates){
      const result=await visit(n);
      stage="candidates";
      if(JSON.stringify(snapshot())!==JSON.stringify(candidates))stop();
      if(result && found)stop();
      if(result)found=result;
    }
    return found || {state:"not-found"};
  }catch(e){return {stage,attempted,error:e.message==="risk"?"risk":"unverified"};}
}

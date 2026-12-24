// Chrome serializes this function. Keep every operation packaged and self-contained.
export async function quote({op="quote", project, assets, kind, duration, expectedURL, id, prompt, credits:approved, expectedIds, track=false,collectBaseline=false}, fixture) {
  let stage = "project", clicked = false, stoppedBeforeClick = false;
  const stop = () => { throw Error("unverified"); };
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === "visible";
  const all = (sel, root=document) => [...root.querySelectorAll(sel)].filter(visible);
  const only = xs => xs.length === 1 ? xs[0] : stop();
  const text = el => (el.innerText || "").trim();
  const label = el => el.getAttribute("aria-label") || text(el);
  const button = name => only(all('button,[role="button"]').filter(el => label(el) === name));
  function radioLabel(el) {
    const aria = el.getAttribute("aria-label");
    if(aria) return aria;
    if(el.labels?.length===1) return text(el.labels[0]);
    // Flow renders Material icon names inside otherwise short option labels.
    const icon = el.querySelector?.('mat-icon[aria-hidden="true"]');
    const value=text(el);
    return icon && value.startsWith(text(icon)+"\n") ? value.slice(text(icon).length).trim() : value;
  }
  const radios = name => all('[role="radio"],input[type=radio]').filter(el=>radioLabel(el)===name);
  const radio = name => only(radios(name));
  const checked = el => el.checked === true || el.getAttribute("aria-checked") === "true";
  const wait = ms => new Promise(resolve => setTimeout(resolve,ms));
  const deadline = Date.now()+18000;
  function checkWarnings() {
    const alerts=all('[role="alert"],[role="alertdialog"]');
    const dialogs=all('dialog[open],[role="dialog"]');
    const notices = all('[role="status"],[aria-live="assertive"]');
    if([...alerts,...dialogs,...notices].some(el=>/异常活动|账号异常|验证您的身份|人机验证|unusual activity|verify (?:your identity|it.s you)|captcha|RISK_CHALLENGED/i.test(text(el))))
      throw Error("risk");
    if([...notices,...dialogs].some(el=>/验证|登录已过期|重新登录|账号异常|请求过多|积分不足|达到.{0,8}限制|verify|sign in again|session expired|too many requests|quota exceeded|insufficient credits|account (?:restricted|suspended)/i.test(text(el)))) stop();
    if(alerts.length || ((stage==="ready" || stage==="watch") && dialogs.length)) stop();
  }
  function guard() {
    if (fixture) {
      if (location.href!=="about:blank" || typeof fixture.prepare!=="function" ||
          only(all("h1")).dataset.project!==project) stop();
    } else if (location.origin !== "https://flow.google.com" || location.href !== expectedURL ||
        location.pathname.replace(/^\/u\/\d+\//, "/") !== "/project/"+project) stop();
    if (document.visibilityState !== "visible" || (stage!=="watch" && Date.now()>deadline)) stop();
    checkWarnings();
  }
  async function until(test) {
    // Wait only for state changes. Never replay a click.
    for(let i=0;i<18;i++){
      guard();
      if(test()) return;
      await wait(100);
    }
    stop();
  }
  async function attached() {
    guard();
    if(await (fixture ? fixture.permit() : chrome.runtime.sendMessage({op:"attached",id}))!==true) stop();
    guard();
  }
  const priceVisible=()=>all('a,[role=link]').some(e=>/个点数$/.test(text(e)));
  const closed=()=>!priceVisible() && !all('button,[role=button]').some(e=>label(e)==="选择模型系列");
  async function click(el, clearing=false, waitClosed=false) {
    await attached();
    if (!el.isConnected || el.disabled || el.getAttribute("aria-disabled")==="true" ||
        el.closest("form") || label(el).includes("开始生成")) stop();
    if(clearing) {
      checkAssets();
      if(!empty() || button("清除提示")!==el) stop();
    }
    el.click();
    if(waitClosed) await until(closed);
    await wait(160);
    guard();
  }
  const video = kind === "video";
  const model = video ? "Omni 1.2 Flash" : "Nano Banana 3";
  const settings = video ? ["视频","帧","720p","9:16","x1"] : ["图片","2K","中","x1"];
  function selectedImages() {
    const editor=only(all('textarea,[contenteditable=true]').filter(e=>label(e)==="您希望创作什么？" ||
      e.placeholder==="您希望创作什么？"));
    const box=editor.closest("flow-base-prompt-box");
    if(!box || !box.contains(button("设置触发器"))) stop();
    return all('img[alt="素材图片"]',box);
  }
  const selected=()=>selectedImages().map(el=>el.currentSrc || el.src);
  // Chrome inserts a layout-only blank line between sibling paragraphs.
  function promptText(field) {
    if(field.tagName==="TEXTAREA") return field.value;
    const nodes=[...field.childNodes];
    if(nodes.length && nodes.every(n=>n.nodeName==="P")) {
      return nodes.map(p=>p.innerText==="\n" && !p.textContent ? "" : p.innerText).join("\n");
    }
    return field.innerText;
  }
  const empty = () => {
    const el = only(all('textarea,[contenteditable=true]').filter(e=>label(e)==="您希望创作什么？" ||
      e.placeholder==="您希望创作什么？"));
    return !promptText(el).trim();
  };
  const seconds = () => {
    const slider = only(all('[role=slider],input[type=range]').filter(e=>label(e)==="时长"));
    for(let el=slider.parentElement;el && el!==document.body;el=el.parentElement){
      const match = text(el).match(/^(?:时长\s*)?(\d+)\s*秒$/);
      if(match) return [Number(match[1]),slider];
      if(text(el) && text(el)!=="时长") break;
    }
    return stop();
  };
  const checkSettings = () => {
    guard();
    if(!text(button("Flow 智能体")).includes("spark_off")) stop();
    const name = text(button("选择模型系列")).replace("arrow_drop_down","").replace("🍌","").trim();
    if(name!==model || !settings.every(n=>checked(radio(n)))) stop();
    if(video ? seconds()[0]!==duration : !button("宽高比：9:16")) stop();
  };
  const sources = [];
  function source(name) {
    const tile=only(all('[role=group]').filter(el=>label(el)===name));
    const selector='img[alt="显示用户图片的图块"]';
    const img=only(all(selector,tile));
    const src=img.currentSrc || img.src;
    if(!src || all(selector).filter(e=>(e.currentSrc||e.src)===src).length!==1) stop();
    const id=img.getAttribute?.("data-media-id");
    if(id && all(selector).filter(e=>e.getAttribute("data-media-id")===id).length!==1) stop();
    return {name,img,src,id};
  }
  let evidence="url";
  function pixels(img) {
    const w=img.naturalWidth,h=img.naturalHeight;
    if(!img.complete || !w || !h || w>1024 || h>1024) stop();
    const canvas=document.createElement("canvas");
    canvas.width=w;canvas.height=h;
    const ctx=canvas.getContext("2d",{willReadFrequently:true});
    ctx.drawImage(img,0,0);
    return ctx.getImageData(0,0,w,h).data;
  }
  function verifyTail(img,slot) {
    evidence="unreadable";
    const sameSize=other=>other.naturalWidth===img.naturalWidth && other.naturalHeight===img.naturalHeight;
    if(!sameSize(slot)) stop();
    const target=pixels(img),actual=pixels(slot);
    evidence="different";
    if(!target.some((v,i)=>i%4===3 && v) || !target.every((v,i)=>v===actual[i])) stop();
    evidence="ambiguous";
    const first=sources[0].img;
    if(!first.naturalWidth || !first.naturalHeight ||
       (sameSize(first) && pixels(first).every((v,i)=>v===target[i]))) stop();
    evidence="exact_pixels";
  }
  function checkAssets() {
    const slots=selectedImages(),actual=slots.map(e=>e.currentSrc || e.src);
    if(actual.length!==sources.length || new Set(actual).size!==actual.length) stop();
    sources.forEach((initial,i)=>{
      const now=source(initial.name);
      const slotId=slots[i].getAttribute?.("data-media-id");
      if(now.id!==initial.id || (slotId && slotId!==now.id) ||
          (now.img!==initial.img && now.src!==initial.src)) stop();
      if(now.src===actual[i]) return;
      // Only the end slot can use a separately served rendition.
      if(!video || i!==1 || !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(now.id) ||
          !actual[i] || sources.some(s=>s.src===actual[i])) stop();
      verifyTail(now.img,slots[i]);
    });
    if(video && actual.length===1) button("结束");
  }
  function inventory() {
    const tiles=all('[role=group]');
    const selector='img[alt="显示用户图片的图块"]';
    const images=all(selector);
    const names=[];
    for(const tile of tiles) {
      const name=tile.getAttribute("aria-label");
      if(!name || name.length>100 || name.includes("…") || /[\x00-\x1f]/.test(name) ||
         tiles.filter(t=>label(t)===name).length!==1) continue;
      const candidates=all(selector,tile);
      if(candidates.length!==1) continue;
      const src=candidates[0].currentSrc || candidates[0].src;
      if(src && images.filter(e=>(e.currentSrc||e.src)===src).length===1) names.push(name);
      if(names.length===16) break;
    }
    return {names};
  }
  async function pick(name) {
    stage="tile";
    const original=source(name);
    if(op==="generate" && (!Array.isArray(expectedIds) || expectedIds.length!==assets.length ||
        !original.id || original.id!==expectedIds[sources.length])) stop();
    if(sources.some(s=>s.name===name || s.src===original.src))stop();
    stage="picker";
    await click(button(video ? (sources.length ? "结束":"开始") : "在提示框中添加素材"));
    const lists=()=>all('[role=listbox]').filter(el=>label(el)==="资源列表");
    await until(()=>lists().length===1);
    const matches=()=>all('[role=option]',only(lists())).filter(el=>
      label(el).replace(/\s+/g," ")===(video ? name : name+" 图片"));
    const searches=()=>all('input[aria-label="搜索资源"],input[placeholder="搜索资源"]');
    if(searches().length) {
      const search=only(searches());
      await attached();
      if(search!==only(searches()) || search.disabled || search.readOnly || search.closest("form")) stop();
      search.value=name;
      search.dispatchEvent(new Event("input",{bubbles:true}));
      await until(()=>matches().length>0);
      await wait(250);
      guard();
      if(only(searches()).value!==name)stop();
    } else await until(()=>matches().length>0);
    const preview=()=>all("img").filter(el=>el.alt==="“"+name+"”的预览");
    const target=only(matches());
    if(target.getAttribute("aria-selected")!=="true" || !preview().length) {
      await click(target);
    }
    if(lists().length) {
      stage="preview";
      await until(()=>!lists().length || preview().length===1);
      if(lists().length) {
        const option=only(matches());
        if(option.getAttribute("aria-selected")==="false" || preview().length!==1)stop();
        await click(button("添加到提示"));
      }
    }
    stage="selection";
    sources.push(original);
    await until(()=>!lists().length && selected().length===sources.length &&
      selectedImages().every(img=>img.complete!==false));
    checkAssets();
  }
  function read() {
    checkSettings();checkAssets();
    const link=only(all('a,[role=link]').filter(el=>/^\d+\s*个点数$/.test(text(el))));
    const match=text(link.parentElement).match(/^生成将消耗\s*(\d+)\s*个点数$/);
    if(!match || parseInt(text(link),10)!==Number(match[1]) || !Number.isSafeInteger(Number(match[1]))) stop();
    return Number(match[1]);
  }
  try {
    guard();
    if(op==="inspect") return inventory();
    const render=op==="generate";
    if(render && (fixture || typeof prompt!=="string" || !prompt.trim() ||
        !Number.isSafeInteger(approved) || approved<0)) stop();
    if(!render && op!=="quote") stop();
    stage="parameters";
    if(!video && (kind!=="image" || duration!==undefined)) stop();
    if(!Array.isArray(assets) || ![1,2].includes(assets.length) || assets.some(n=>typeof n!=="string"||!n.trim()) ||
       (video && (!Number.isInteger(duration)||duration<3||duration>(assets.length===2?10:15)))) stop();
    stage="agent";
    if(!text(button("Flow 智能体")).includes("spark_off")) stop();
    stage="draft";
    if(!empty()) stop();
    stage="attachments";
    if(selected().length ||
      all('button,[role=button]').some(el=>label(el)==="清除提示")) stop();
    stage="settings";
    await click(button("设置触发器"));
    for(const name of settings) {
      await until(()=>radios(name).length===1);
      if(!checked(radio(name))) {
        await click(radio(name));
        await until(()=>radios(name).length===1 && checked(radio(name)));
      }
    }
    if(video) {
      stage="duration";
      // Flow displays seconds beside a slider whose numeric value may be a tick index.
      for(let i=0;i<12;i++) {
        await attached();
        const [now,slider]=seconds();
        if(now===duration) break;
        if(slider.closest("form") || slider.disabled || slider.getAttribute("aria-disabled")==="true") stop();
        const delta=Math.sign(duration-now);
        if(slider instanceof HTMLInputElement && slider.type==="range") {
          slider.stepUp(delta);
          slider.dispatchEvent(new Event("input",{bubbles:true}));
        } else {
          const key=delta>0?"ArrowRight":"ArrowLeft";
          slider.dispatchEvent(new KeyboardEvent("keydown",{key,code:key,bubbles:true,cancelable:true}));
        }
        await wait(200);
        guard();
        if(seconds()[0]!==now+delta) return {error:"slider"};
      }
    }
    stage="settings";
    checkSettings();
    await click(button("设置触发器"),false,render);
    for(const name of assets) await pick(name);
    await click(button("设置触发器"));
    stage="price";
    await until(()=>radios(settings[0]).length===1);
    const credits=read();
    for(let i=0;i<3;i++){await wait(500);if(read()!==credits)stop();}
    await click(button("设置触发器"),false,render);
    checkAssets();
    if(!empty() || !text(button("Flow 智能体")).includes("spark_off"))stop();
    if(render && credits===approved) {
      stage="prompt";
      const editor=()=>only(all('textarea[aria-label="您希望创作什么？"],[contenteditable=true][aria-label="您希望创作什么？"]'));
      const field=editor();
      function verifyPrompt() {
        guard();
        checkAssets();
        if(editor()!==field || promptText(field)!==prompt ||
           !text(button("Flow 智能体")).includes("spark_off")) stop();
      }
      await attached();
      checkAssets();
      if(!empty() || editor()!==field || field.closest("form") || field.disabled || field.readOnly) stop();
      if(field instanceof HTMLTextAreaElement) {
        field.value=prompt;
        field.dispatchEvent(new Event("input",{bubbles:true}));
      } else {
        field.focus();
        if(!document.execCommand("insertText",false,prompt)) stop();
        field.blur();
      }
      verifyPrompt();
      await click(button("设置触发器"));
      await until(()=>radios(settings[0]).length===1);
      stage="approval";
      await attached();
      verifyPrompt();
      if(read()!==credits) stop();
      const pricedAt=Date.now();
      const toggle=button("设置触发器");
      const summary=text(toggle);
      if(!summary || toggle.disabled || toggle.getAttribute("aria-disabled")==="true" ||
         toggle.closest("form,[inert]")) stop();
      toggle.click();
      function ready() {
        verifyPrompt();
        if(!closed()) return null;
        stage="ready";
        checkWarnings();
        if(text(button("设置触发器"))!==summary) stop();
        const targets=all('button,[role=button]').filter(e=>label(e)==="开始生成");
        if(!targets.length) return null;
        const submit=only(targets);
        if(submit.tagName!=="BUTTON" || submit.closest("form,[inert]")) stop();
        return submit.disabled || submit.getAttribute("aria-disabled")==="true" ? null : submit;
      }
      // No budget reservation while the menu is still closing.
      await until(ready);
      const submit=ready();
      // BEGIN paid dispatch
      const baseline=track && collectBaseline ? all('[role=group]')
        .filter(e=>e.querySelector('button[aria-label="重复使用提示"]')).map(label) : null;
      const previous=new Set();
      const matches=new Set();
      function observeReceipt(baseline=false) {
        if(!track) return;
        for(const el of document.querySelectorAll("[data-media-id]")) {
          const mid=el.dataset.mediaId;
          if(baseline) { previous.add(mid); continue; }
          if(previous.has(mid)) continue;
          const card=el.closest('[role=group]');
          if(!card || card.getAttribute("aria-label")!==prompt) continue;
          if(card.getAttribute("aria-busy")==="true" || all('[role=progressbar]',card).length)
            matches.add(mid);
        }
      }
      if(!submit || await chrome.runtime.sendMessage({op:"commit",id,credits})!==true) stop();
      stoppedBeforeClick=true;
      // The permit is single-use. Never wait or retry after this final check.
      // Flow hides the price with its menu, so the last reading must be seconds old.
      if(ready()!==submit || Date.now()-pricedAt>3000) stop();
      // Observe before dispatch, including while the page is backgrounded.
      // An unrelated notice must not mask a subsequent explicit challenge.
      let finish, warning, timer;
      const observed=new Promise(resolve=>{finish=resolve;});
      function inspectWarnings() {
        try { checkWarnings(); observeReceipt(); }
        catch(e) {
          if(warning?.message!=="risk") warning=e;
          if(e.message==="risk") finish();
        }
      }
      stage="watch";
      const observer=new MutationObserver(inspectWarnings);
      observer.observe(document.documentElement,{childList:true,subtree:true,characterData:true,attributes:true});
      try {
        observeReceipt(true);
        stoppedBeforeClick=false;
        submit.click();
        clicked=true;
        timer=setTimeout(finish,5000);
        inspectWarnings();
        Promise.resolve(chrome.runtime.sendMessage({op:"dispatched",id})).catch(()=>{});
        await observed;
        inspectWarnings();
        if(warning) throw warning;
        guard();
      } finally {
        observer.disconnect();
        clearTimeout(timer);
      }
      return matches.size===1 ? {clicked:true,media:[...matches][0],...(baseline?{baseline}:{})} : {clicked:true};
      // END paid dispatch
    }
    // Only the isolated driver can supply a function-valued fixture.
    if(fixture) return await fixture.prepare({
      credits, attached, guard, checkAssets, read, button, click, only, all, text, empty, promptText, stop
    });
    stage="cleanup";
    const clear=button("清除提示");
    await click(clear,true);
    await until(()=>selected().length===0);
    return render ? {error:"price",stage:"price"} : {credits,mediaIds:sources.map(s=>s.id)};
  } catch(e) {
    return {error:e.message==="risk"?"risk":"unverified",stage,...(clicked?{clicked:true}:{}),
      ...(stoppedBeforeClick?{stopped_before_click:true}:{})};
  }
}

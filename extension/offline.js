// Not installed by the native host. Only runs inside the isolated portrait fixture.
export function offlineDraft({permit, prompt, ids}) {
  return {permit, async prepare(c) {
    const {credits, attached, guard, checkAssets, read, button, click, only, all, text, empty, stop}=c;
    const editor=()=>only(all('textarea[aria-label="您希望创作什么？"],[contenteditable=true][aria-label="您希望创作什么？"]'));
    const field=editor();
    function inputs() {
      guard();
      checkAssets();
      const selected=all('img[alt="素材图片"]');
      if (selected.length!==ids.length || selected.some((el,i)=>el.dataset.mediaId!==ids[i])) stop();
      if (editor()!==field || !text(button("Flow 智能体")).includes("spark_off")) stop();
    }
    function check() {
      inputs();
      if ((field.value ?? field.innerText)!==prompt) stop();
    }
    await attached();
    inputs();
    if (!empty() || !prompt.trim() || field.closest("form")) stop();
    let spent=false;
    return {credits, async discard() {
      if (spent) stop();
      spent=true;
      try {
        await attached();
        inputs();
        if (!empty()) stop();
        const clear=button("清除提示");
        if (clear.closest("form") || clear.disabled || clear.getAttribute("aria-disabled")==="true") stop();
        clear.click();
        guard();
        return {};
      } catch(e) {
        return {error:e.message==="risk"?"risk":"unverified"};
      }
    }, async submit() {
      if (spent) stop();
      spent=true;
      try {
        await attached();
        inputs();
        if (!empty()) stop();
        if (field instanceof HTMLTextAreaElement) {
          field.value=prompt;
          field.dispatchEvent(new Event("input",{bubbles:true}));
        } else {
          field.focus();
          if (!document.execCommand("insertText",false,prompt)) stop();
          field.blur();
        }
        check();
        await click(button("设置触发器"));
        await attached();
        check();
        if (read()!==credits) stop();
        // The fixture allows synchronous dismissal, so no yield between
        // the final price/permission decision and the single submit click.
        const toggle=button("设置触发器");
        if (toggle.disabled || toggle.closest("form")) stop();
        toggle.click();
        check();
        if (all('a,[role=link]').some(el=>/个点数$/.test(text(el)))) stop();
        const submit=button("开始生成");
        if (submit.disabled || submit.getAttribute("aria-disabled")==="true" || submit.closest("form")) stop();
        const prior=new Set([...document.querySelectorAll("[data-result]")].map(e=>e.dataset.result));
        for (const source of document.querySelectorAll("[data-media-id]")) prior.add(source.dataset.mediaId);
        const replies=[];
        const ack=e=>{if(e.target===submit) replies.push(e.detail);};
        submit.addEventListener("local-receipt",ack);
        try { submit.click(); }
        finally { submit.removeEventListener("local-receipt",ack); }
        guard();
        const id=only(replies);
        if (typeof id!=="string" || prior.has(id) || ids.includes(id)) stop();
        return {id};
      } catch(e) {
        return {error:e.message==="risk"?"risk":"unverified"};
      }
    }};
  }};
}

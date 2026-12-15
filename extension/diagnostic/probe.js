// Standalone activeTab probe. No caller-provided prompt or submission operation.
export async function diagnose(expectedURL) {
  // Chrome inserts a layout-only blank line between sibling paragraphs.
  function promptText(field) {
    if(field.tagName==="TEXTAREA") return field.value;
    const nodes=[...field.childNodes];
    if(nodes.length && nodes.every(n=>n.nodeName==="P")) {
      return nodes.map(p=>p.innerText==="\n" && !p.textContent ? "" : p.innerText).join("\n");
    }
    return field.innerText;
  }
  const result={stage:"initial"};
  const stop=()=>{throw Error();};
  const all=s=>[...document.querySelectorAll(s)].filter(e=>e.getClientRects().length && getComputedStyle(e).visibility==="visible");
  const only=xs=>xs.length===1?xs[0]:stop();
  const buttons=label=>all('button,[role=button]').filter(e=>(e.getAttribute("aria-label")||e.innerText.trim())===label);
  const editor=()=>only(all('textarea[aria-label="您希望创作什么？"],[contenteditable=true][aria-label="您希望创作什么？"]'));
  const price=()=>all('a,[role=link]').filter(e=>/^\d+\s*个点数$/.test(e.innerText.trim())).length;
  const closed=()=>!price() && !buttons("选择模型系列").length;
  const summary=()=>only(buttons("设置触发器")).innerText.trim();
  const disabled=e=>e.disabled || e.getAttribute("aria-disabled")==="true" || e.closest("form,[inert]");
  const ready=()=>buttons("开始生成").length===1 && !disabled(only(buttons("开始生成")));
  const guard=()=>{
    if(location.href!==expectedURL || location.origin!=="https://flow.google.com" ||
       !/^\/(?:u\/\d+\/)?project\/[a-f0-9-]{36}$/.test(location.pathname) ||
       document.visibilityState!=="visible" || all('[role=alert],[role=alertdialog],dialog[open],img[alt="素材图片"]').length ||
       !only(buttons("Flow 智能体")).innerText.includes("spark_off"))stop();
  };
  async function until(test) {
    for(let i=0;i<25;i++){
      guard();
      if(test())return;
      await new Promise(resolve=>setTimeout(resolve,80));
    }
    stop();
  }
  try {
    guard();
    const field=editor();
    const rich=field.tagName!=="TEXTAREA";
    const read=()=>promptText(field);
    const probe="输入检查 1215 · test\n第二行";
    const owned=()=>{
      guard();
      if(editor()!==field || read()!==probe)stop();
    };
    function click(label) {
      owned();
      if(!["设置触发器","清除提示"].includes(label))stop();
      const el=only(buttons(label));
      if(el.tagName!=="BUTTON" || disabled(el) || el.type==="submit" && el.form)stop();
      el.click();
    }
    if(read().trim() || buttons("清除提示").length || price() || !disabled(only(buttons("开始生成"))) ||
       disabled(field) || field.readOnly || !buttons("设置触发器").length)stop();
    result.rich=rich;
    result.stage="input";
    if(rich){
      field.focus();
      guard();
      if(editor()!==field || read().trim() || document.activeElement!==field)stop();
      if(!document.execCommand("insertText",false,probe))stop();
      field.blur();
    } else {
      field.value=probe;
      field.dispatchEvent(new Event("input",{bubbles:true}));
    }
    owned();
    result.valueEmpty=field.value==="";
    result.exact=true;
    await until(ready);
    result.stage="open";
    click("设置触发器");
    await until(()=>price()===1);
    const before=summary();
    if(!before)stop();
    result.stage="close";
    const started=performance.now();
    click("设置触发器");
    result.sync=!price();
    result.readySync=!!ready();
    await until(()=>{owned();return closed() && ready();});
    result.waitMs=Math.round(performance.now()-started);
    result.same=before===summary();
    result.closed=closed();
    owned();
    result.stage="cleanup";
    click("清除提示");
    await until(()=>!promptText(editor()).trim() &&
      !buttons("清除提示").length && !!disabled(only(buttons("开始生成"))));
    result.stage="done";
  } catch { /* Never continue after a failed check. Inspect the draft manually. */ }
  return result;
}

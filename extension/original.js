// Serialized by Chrome into an isolated world. No URL fetches or media generation.
export async function original(url, approved) {
  const stop = () => { throw Error("unverified"); };
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === "visible";
  const all = (selector, root=document) => [...root.querySelectorAll(selector)].filter(visible);
  const only = xs => xs.length === 1 ? xs[0] : stop();
  const buttons = name => all('button[aria-label="'+name+'"]');
  const enabled = el => el.isConnected && !el.disabled && el.getAttribute("aria-disabled")!=="true" &&
      !el.closest('form,[inert],[aria-hidden=true]');
  function identify() {
    if (location.href!==url || document.visibilityState!=="visible" ||
        !/^https:\/\/flow\.google\.com\/(?:u\/\d+\/)?project\/[a-f0-9-]{36}\/edit\/[a-f0-9-]{36}$/.test(url)) stop();
    const warnings=all('[role=alert],[role=alertdialog],dialog[open],[role=dialog]');
    if (warnings.some(e=>/异常活动|unusual activity|RISK_CHALLENGED/i.test(e.innerText))) throw Error("risk");
    if (warnings.length) stop();
    const heading=only(all('h1,[role=heading][aria-level="1"]'));
    const title=(heading.getAttribute("aria-label")||heading.innerText).trim();
    const image=buttons("完成修改").length, video=buttons("完成场景编辑").length;
    if (!title || title.includes("…") || image+video!==1) stop();
    const kind=image?"image":"video";
    const trigger=only(buttons("下载媒体内容"));
    if (!enabled(trigger) || (approved && (approved.title!==title || approved.kind!==kind))) stop();
    return {title,kind,trigger};
  }
  let attempted=false;
  try {
    const {title,kind,trigger}=identify();
    if (!approved) return {title,kind};
    if (trigger.getAttribute("aria-expanded")!=="true") {
      if (all('[role=menu]').length) stop();
      trigger.click();
    }
    const expected=kind==="image"?"2K 原始大小 (2K)":"720p 原始尺寸";
    for (let i=0;i<20;i++) {
      await new Promise(resolve=>setTimeout(resolve,100));
      if (identify().trigger!==trigger) stop();
      const id=trigger.getAttribute("aria-controls");
      const menus=all('[role=menu]');
      if (!id || !menus.length) continue;
      const menu=only(menus);
      if (menu.id!==id || trigger.getAttribute("aria-expanded")!=="true") stop();
      const items=all('button[role=menuitem]',menu);
      if (!items.length) continue;
      const item=only(items.filter(e=>e.innerText.trim().replace(/\s+/g," ")===expected));
      if (!enabled(item) || item.closest('[role=menu]')!==menu) stop();
      attempted=true;
      item.click();
      return {requested:true,kind};
    }
    stop();
  } catch(e) {
    return {error:e.message==="risk"?"risk":"unverified",attempted};
  }
}

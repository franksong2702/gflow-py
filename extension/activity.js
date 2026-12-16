// Only a user-selected Google One activity tab. No cookies, account name, or network API.
export function readActivity(expectedURL) {
  if (location.href!==expectedURL || location.origin!=="https://one.google.com" ||
      !/^\/(?:u\/\d+\/)?ai\/activity\/?$/.test(location.pathname)) return {error:"unverified"};
  const visible=e=>e.getClientRects().length && getComputedStyle(e).visibility==="visible";
  const all=selector=>[...document.querySelectorAll(selector)].filter(visible);
  const compact=s=>s.replace(/[\s\u200b-\u200f\u2066-\u2069]/g,"");
  const warnings=all('[role=alert],[role=alertdialog],[role=dialog],dialog[open],[role=status]');
  if(warnings.some(e=>/异常活动|unusual activity|RISK_CHALLENGED/i.test(e.innerText))) return {error:"risk"};
  if(document.readyState!=="complete")return {error:"unverified",stage:"loading"};
  const alerts=warnings.filter(e=>compact(e.innerText));
  if(alerts.some(e=>/验证|请登录|重新登录|限制|用尽|异常|不足|verify|sign in|suspend|limit|restricted|captcha/i.test(e.innerText)))
    return {error:"unverified",stage:"stop"};
  const paging=alerts.filter(e=>e.getAttribute("role")==="status" &&
      /^第1–\d+行（共[\d,]+行）$/.test(compact(e.innerText)));
  if(paging.length!==1 || alerts.length!==1)return {error:"unverified",stage:"notice"};
  const text=compact(document.body.innerText);
  if(!text.includes("GoogleFlow活动记录"))return {error:"unverified",stage:"heading"};
  const balances=[...text.matchAll(/GoogleFlow抵用金([\d,]+)今天还剩(\d+)个Flow点数。[^。]*。AI点数([\d,]+)/g)];
  if(balances.length!==1)return {error:"unverified",stage:"balance"};
  const values=balances[0].slice(1).map(n=>/^\d+$|^\d{1,3}(,\d{3})+$/.test(n)?Number(n.replaceAll(",","")):NaN);
  if(!values.every(Number.isSafeInteger))return {error:"unverified",stage:"number"};
  const tables=all("table,[role=table]").filter(el=>compact(el.innerText).includes("日期类别点数"));
  if(tables.length!==1)return {error:"unverified",stage:"table"};
  const visibleRows=[...tables[0].querySelectorAll("tr,[role=row]")].filter(visible);
  const rows=visibleRows.filter(r=>!(r.getBoundingClientRect().height===0 && !compact(r.innerText))).slice(1,5);
  const entries=[];
  for(const row of rows){
    const cells=[...row.querySelectorAll("td,[role=cell]")].filter(visible).map(e=>compact(e.innerText));
    if(cells.length!==3)return {error:"unverified",stage:"cells"};
    const date=/^(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2}):(\d{2}):(\d{2})$/.exec(cells[0]);
    if(!date || !/^[+−-]?\d+$/.test(cells[2]))return {error:"unverified",stage:"date"};
    const [y,m,d,h,min,s]=date.slice(1).map(Number);
    const stamp=new Date(y,m-1,d,h,min,s);
    if(stamp.getFullYear()!==y || stamp.getMonth()!==m-1 || stamp.getDate()!==d ||
       stamp.getHours()!==h || stamp.getMinutes()!==min || stamp.getSeconds()!==s)return {error:"unverified"};
    entries.push([stamp.getTime(),cells[1]==="GoogleFlow点数",Number(cells[2].replace("−","-"))]);
  }
  if(entries.length<2 || entries.some((e,i)=>i && e[0]>entries[i-1][0]))return {error:"unverified",stage:"rows"};
  return {values,entries};
}

export function delta(before,after) {
  const [latest,...tail]=after.entries;
  const debit=-latest[2];
  if(!latest[1] || !Number.isSafeInteger(debit) || debit<=0 || latest[0]<=before.entries[0][0] ||
     tail.length!==Math.min(before.entries.length,3) ||
     JSON.stringify(tail)!==JSON.stringify(before.entries.slice(0,tail.length)))throw Error("ambiguous");
  const [flow,daily,ai]=before.values.map((v,i)=>v-after.values[i]);
  // No reset, separate AI-credit debit, refund, or other activity in the same interval.
  if(ai!==0 || flow<0 || daily<0 || flow+daily!==debit)throw Error("balance");
  return {second:latest[0],debit};
}

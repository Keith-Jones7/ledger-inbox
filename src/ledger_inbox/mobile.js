"use strict";
const $ = id => document.getElementById(id);
const val = id => $(id).value.trim();
const kinds = {expense:"支出",income:"收入",refund:"退款",transfer:"内部转账",buy:"买入",sell:"卖出"};
let key, current, preview, notice, opening=0;
const pending = new Set();

function say(text) {
  $("message").textContent = text;
  clearTimeout(notice);
  notice = setTimeout(() => { $("message").textContent = ""; }, 5000);
}
function node(parent, tag, text, cls) {
  const element = document.createElement(tag);
  element.textContent = text;
  if (cls) element.className = cls;
  parent.append(element);
  return element;
}
function row(parent, left, right, action) {
  const line = node(parent,action?"button":"div","","row");
  node(line,"span",left);
  node(line,"b",right);
  if (action) line.onclick=action;
}
async function api(path, options={}, blob=false) {
  const response=await fetch("/v1/"+path,{...options,cache:"no-store",redirect:"error",
    headers:{"X-Ledger-Inbox-Key":key,...options.headers}});
  if (!response.ok) {
    const detail = (await response.json().catch(()=>({}))).detail;
    const explanation = {401:"请检查账本密钥",409:"记录已改变，请刷新核对",413:"图片太大",422:"请检查币种、金额、时间或必填分类"};
    throw Error(typeof detail==="string" && /[\u4e00-\u9fff]/.test(detail) ? detail :
       explanation[response.status] || "无法处理，请刷新后查看状态");
  }
  return blob ? response.blob() : response.json();
}
function draw(funds, tasks) {
  for(const id of ["totals","positions","recent","tasks"]) $(id).replaceChildren();
  if (!tasks.length) node($("tasks"),"small","没有待核对的截图");
  for (const item of tasks) {
    row($("tasks"),new Date(item.created_at).toLocaleString("zh-CN"),item.status==="recognition_failed"?"识别失败 ›":"查看原图 ›",()=>edit(item.id));
  }
  for(const group of funds.totals) {
    const card=node($("totals"),"div","","card");
    node(card,"small",group.currency+" · 日常净流入");
    node(card,"strong",group.daily_net);
    for(const [field,title] of Object.entries({income:"收入",expense:"支出",refund:"退款",trade_cash:"投资现金净流入"})) row(card,title,group[field]);
    if(group.unknown_fees) node(card,"small",group.unknown_fees+" 笔手续费未知，暂未计入");
  }
  for(const item of funds.positions) {
    row($("positions"),item.account+" · "+(item.instrument==="GOLD_G"?"黄金":item.instrument),item.quantity+(item.instrument==="GOLD_G"?" 克":" 份"));
  }
  for(const item of funds.recent){
    const desc = item.instrument ? (item.instrument==="GOLD_G"?"黄金":item.instrument)+" × "+item.quantity : item.merchant||item.category||"";
    const date=(item.occurred_at||"").slice(0,10);
    row($("recent"),[date,kinds[item.kind],desc].join(" "),item.currency+" "+item.amount);
  }
  for(const id of ["totals","positions","recent"]) if(!$(id).childElementCount) node($(id),"small","还没有记录");
}
function period(){
  return val("month")?"?month="+encodeURIComponent(val("month")):"";
}
$("month").onchange=()=>refresh().catch(e=>say(e.message));
$("all").onclick=()=>{$("month").value=""; $("month").onchange();};
$("csv").onclick=async()=>{
  try{
    const file=await api("funds.csv"+period(),{},true);
    const link=document.createElement("a");
    link.href=URL.createObjectURL(file);
    link.download="ledger-"+(val("month")||"all")+".csv";
    link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),30000);
  }catch(e){say(e.message);}
};
let revision=0;
async function refresh(){
  const myRevision=++revision;

  const [funds,tasks,unknown,failed] = await Promise.all([api("funds"+period()),api("events"),api("events?status=delivery_unknown"),api("events?status=delivery_failed")]);
  if(myRevision!==revision)return;
  draw(funds,tasks.events);
  if(unknown.events.length||failed.events.length)node($("tasks"),"small","有收支写入失败或结果未确认。此类金额未计入汇总，请联系管理者核对，切勿重传。");
}
$("enter").onclick=async()=>{
  if(!window.isSecureContext){say("请使用 HTTPS 或本机回环地址");return;}
  key=val("key");
  $("enter").disabled=true;
  try {
    await refresh();
    const contract=await api("review/contract");
    for(const choice of contract.categories) node($("allowed"),"option",choice);
    $("key").value="";
    $("welcome").hidden=true;
    $("desk").hidden=$("exit").hidden=false;
  } catch(e) { say(e.message); }
  finally { $("enter").disabled=false; }
};
$("exit").onclick=()=>location.reload();
$("refresh").onclick=()=>refresh().catch(e=>say(e.message));
async function follow(id) {
  if(pending.has(id)) return;
  pending.add(id);
  try {
    for(let n=0;n<120;n++){
      const event=await api("events/"+encodeURIComponent(id));
      if(!["queued","processing","recognized","delivering"].includes(event.status)){
        await refresh();
        if(["needs_review","recognition_failed"].includes(event.status)){
          if($("editor").hidden) await edit(id);
          else say("截图待核对");
        } else say(({completed:"收支已记账",trade_recorded:"成交已记录",ignored:"该截图已忽略"})[event.status] || "写入未确认，请对账，不要重传");
        return;
      }
      await new Promise(done=>setTimeout(done,2000));
    }
    say("尚未处理完，请稍后刷新，不要重传");
  } catch(e){say(e.message);}
  finally{pending.delete(id);}
}
$("image").onchange=async e=>{
  const input=e.target;
  if(!input.files.length)return;
  const body=new FormData();
  body.append("image",input.files[0]);
  input.disabled=true;
  try{
    const result=await api("ingest/images",{method:"POST",body,headers:{"X-Manual-Review":String($("manual").checked),"Idempotency-Key":crypto.randomUUID()}});
    say(result.duplicate?"已收到过同图，正在查状态":"已收到，等待识别");
    follow(result.event_id);
  }catch(error){say(error.message);}
  finally{input.disabled=false; input.value="";}
};
function closeEditor(){
  opening++;
  current=null;
  $("editor").hidden=true;
  $("preview").removeAttribute("src");
  if(preview) URL.revokeObjectURL(preview);
}
$("close").onclick=closeEditor;
function changeKind(){
  const investment=val("kind")==="investment";
  $("investment").hidden=!investment;
  $("ordinary").hidden=investment;
  $("codebox").hidden=val("type")==="gold";
  $("save").textContent=investment?"确认记录成交":"确认记账";
  $("executed").checked=false;
}
$("kind").onchange=$("type").onchange=changeKind;
function digits(code){
  if(!/^[A-Z]{3}$/.test(code)) throw Error("请填三位币种代码");
  return new Intl.NumberFormat("en",{style:"currency",currency:code}).resolvedOptions().maximumFractionDigits;
}
function displayMinor(value,code){
  if(!Number.isSafeInteger(value)||!/^[A-Z]{3}$/.test(code))return "";
  const n=digits(code), raw=String(value).padStart(n+1,"0");
  return n?raw.slice(0,-n)+"."+raw.slice(-n):raw;
}
function minor(value,code){
  const n=digits(code);
  const [base,fraction=""] = value.split(".");
  if(!/^\d+(?:\.\d+)?$/.test(value)||fraction.length>n)throw Error("请核对金额的小数位");
  const amount=Number(base+fraction.padEnd(n,"0"));
  if(!Number.isSafeInteger(amount))throw Error("金额过大");
  return amount;
}
async function edit(id){
  const ticket=++opening;
  try{
    const path="events/"+encodeURIComponent(id);
    const [event,image]=await Promise.all([api(path),api(path+"/image",{},true)]);
    if(ticket!==opening)return;
    if(!["needs_review","recognition_failed"].includes(event.status))throw Error("记录已改变，请刷新");
    closeEditor();
    current=event;
    const entry=event.recognition?.entry||{}, trade=entry.trade||{};
    preview=URL.createObjectURL(image);
    $("preview").src=preview;
    $("retry").hidden=event.status!=="recognition_failed";
    $("error").textContent="";
    const reasons=entry.review_reasons||[];
    const asset=entry.transaction_type==="investment"||entry.trade||reasons.includes("investment_check");
    $("reason").textContent=asset?"可能是投资，请核对原图。不要将理财、委托或汇总记为消费。":reasons.some(r=>r.startsWith("shadow_"))?"两次识别结果不一致或未完成，请逐项核对。":"请对照截图核实，缺少的信息可手动补充。";
    let at="";
    if(entry.occurred_at && /(?:Z|[+-]\d\d:\d\d)$/.test(entry.occurred_at) && Number.isFinite(Date.parse(entry.occurred_at))) at=new Date(Date.parse(entry.occurred_at)+8*3600000).toISOString().slice(0,19).replace("T"," ");
    const fields={kind:asset?"investment":entry.transaction_type,currency:entry.currency,amount:displayMinor(entry.amount_minor,entry.currency),
      at,merchant:entry.merchant,account:asset?"":entry.account,category:entry.category,note:entry.note,
      type:trade.instrument==="GOLD_G"?"gold":"etf",symbol:trade.instrument,side:trade.side,quantity:trade.quantity,price:trade.unit_price,execution:trade.execution_id,fee:displayMinor(trade.fee_minor,"CNY")};
    for(const [name,value] of Object.entries(fields))$(name).value=value??"";
    changeKind();
    $("editor").hidden=false;
    $("editor").scrollIntoView();
  }catch(e){say(e.message);}
}
function corrected(){
  const kind=val("kind"), currency=val("currency").toUpperCase();
  if(!kind)throw Error("请选择收支或投资类型");
  const at=val("at").replace(" ","T");
  if(!/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$/.test(at))throw Error("请填写精确到秒的北京时间");
  const entry={transaction_type:kind,currency,amount_minor:minor(val("amount"),currency),occurred_at:at+"+08:00",account:val("account")||null};
  if(kind==="investment"){
    entry.executed=$("executed").checked;
    entry.trade={instrument:val("type")==="gold"?"GOLD_G":val("symbol"),quantity:val("quantity"),unit_price:val("price"),side:val("side"),execution_id:val("execution"),fee_minor:val("fee")?minor(val("fee"),"CNY"):null};
  }else Object.assign(entry,{category:val("category"),merchant:val("merchant"),note:val("note")});
  return entry;
}
async function submit(action){
  const event=current;
  if(!event)return;
  $("error").textContent="";
  $("save").disabled=true;
  try{
    const body={expected_version:event.version,action};
    if(action==="approve"||action==="record_trade")body.entry=corrected();
    const updated=await api("events/"+encodeURIComponent(event.id)+"/review",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
    if(current===event)closeEditor();
    await refresh();
    follow(updated.id);
  }catch(e){if(current===event)$("error").textContent=e.message;else say(e.message);}
  finally{$("save").disabled=false;}
}
$("save").onclick=()=>submit(val("kind")==="investment"?"record_trade":"approve");
$("ignore").onclick=()=>{if(confirm("忽略这张截图？不会记账。"))submit("ignore");};
$("retry").onclick=()=>submit("retry_recognition");

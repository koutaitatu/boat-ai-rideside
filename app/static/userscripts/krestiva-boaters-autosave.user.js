// ==UserScript==
// @name         KRESTIVA AI - BOATERS 3連単連携
// @namespace    https://boat-ai-rideside.onrender.com/
// @version      1.0.5
// @description  BOATERSの3連単オッズを検証し、全組合せが揃った場合だけKRESTIVA AIへ送信
// @match        https://boaters-boatrace.com/race/*/*/*R/odds*
// @match        https://www.boaters-boatrace.com/race/*/*/*R/odds*
// @run-at       document-idle
// @grant        none
// ==/UserScript==
(function () {
  "use strict";
  if (window.__KRESTIVA_BOATERS_USERSCRIPT__) return;
  window.__KRESTIVA_BOATERS_USERSCRIPT__ = true;
  const API = "https://boat-ai-rideside.onrender.com/api/odds/safari-import";
  const venues = {kiryu:1,toda:2,edogawa:3,heiwajima:4,tamagawa:5,hamanako:6,gamagori:7,tokoname:8,tsu:9,mikuni:10,biwako:11,suminoe:12,amagasaki:13,naruto:14,marugame:15,kojima:16,miyajima:17,tokuyama:18,shimonoseki:19,wakamatsu:20,ashiya:21,fukuoka:22,karatsu:23,omura:24};
  const m = location.pathname.match(/^\/race\/([^/]+)\/(\d{4})-(\d{2})-(\d{2})\/(\d{1,2})R\/odds\/?$/);
  const venue = m && venues[m[1]], date = m && m[2]+m[3]+m[4], raceNo = m && Number(m[5]);
  if (!m || !venue || !raceNo) return;
  const tickets = [];
  for(let a=1;a<=6;a++) for(let b=1;b<=6;b++) if(b!==a) for(let c=1;c<=6;c++) if(c!==a&&c!==b) tickets.push(a+"-"+b+"-"+c);
  const panel = document.createElement("div");
  panel.style.cssText="position:fixed;z-index:2147483647;top:8px;left:8px;right:8px;padding:10px;border-radius:10px;background:#123b66;color:white;font:600 13px/1.5 -apple-system,sans-serif;box-shadow:0 2px 10px #0005;pointer-events:none";
  panel.textContent="KRESTIVA AI：3連単120点を確認中…";
  (document.body||document.documentElement).appendChild(panel);
  let busy=false,lastSig="",lastTry=0;
  function setStatus(t,bg){panel.textContent=t;if(bg)panel.style.background=bg;}
  function val(s){s=String(s||"").replace(/,/g,"").replace(/倍/g,"").trim();if(!/^\d+(?:\.\d+)?$/.test(s))return null;const n=Number(s);return Number.isFinite(n)&&n>=1?n:null;}
  function extract(){
    const odds={}, missing=[];
    const cells=Array.from(document.querySelectorAll("div.chakra-stack.css-130bjmo"));
    if(cells.length===120){
      cells.forEach((el,i)=>{
        const raw=(el.innerText||el.textContent||"").trim();
        if(/欠場/.test(raw)){const sm=raw.match(/^\s*([1-6])\s*(?:\n\s*)+欠場\s*$/);if(!sm||!tickets[i].split("-").includes(sm[1]))throw Error("欠場表示の判定不一致");missing.push(tickets[i]);return;}
        const ns=raw.replace(/,/g,"").replace(/倍/g,"").match(/\d+(?:\.\d+)?/g)||[];
        const n=ns.length?Number(ns[ns.length-1]):NaN;if(!Number.isFinite(n)||n<1)throw Error("組合せ"+tickets[i]+"の数値がありません");odds[tickets[i]]=n;
      });
      const scratched=[1,2,3,4,5,6].filter(b=>tickets.every((t,i)=>!t.split("-").includes(String(b))||missing.includes(t)));
      const expected=tickets.filter(t=>!t.split("-").some(x=>scratched.includes(Number(x))));
      if(expected.length!==Object.keys(odds).length||expected.some(t=>odds[t]===undefined))throw Error("欠場艇とオッズ点数が一致しません");
      return {odds,scratched};
    }
    const tables=Array.from(document.querySelectorAll("table")).map(tb=>Array.from(tb.querySelectorAll("td")).map(td=>val(td.textContent)).filter(x=>x!==null)).filter(a=>a.length===120);
    if(tables.length===1){tickets.forEach((t,i)=>odds[t]=tables[0][i]);return {odds,scratched:[]};}
    throw Error("120点の表示を一意に特定できません（専用セル"+cells.length+"個）");
  }
  async function capture(){
    if(busy||Date.now()-lastTry<10000)return;busy=true;lastTry=Date.now();
    try{
      const r=extract(),count=Object.keys(r.odds).length;
      if(!count||count!==tickets.filter(t=>!t.split("-").some(x=>r.scratched.includes(Number(x)))).length)throw Error("点数不足："+count+"/120");
      const sig=tickets.filter(t=>r.odds[t]!==undefined).map(t=>t+"="+r.odds[t]).join("|");
      if(sig===lastSig){setStatus("KRESTIVA AI："+count+"/120点確認済み・変動なし","#36506b");return;}
      setStatus("KRESTIVA AI："+count+"/120点確認。保存中…","#8a5a12");
      const payload={date,venue,race_no:raceNo,odds:r.odds,scratched_boats:r.scratched,source:"BOATERS Safari連携",captured_at:new Date().toISOString(),odds_phase:/締切時オッズ/.test(document.body.innerText)?"closing":"live"};
      const controller=new AbortController();
      const requestTimeout=setTimeout(()=>controller.abort(),60000);
      let res,data;
      try{
        res=await fetch(API,{method:"POST",mode:"cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify(payload),signal:controller.signal,cache:"no-store"});
        data=await res.json().catch(()=>({}));
      }finally{clearTimeout(requestTimeout);}
      if(!res.ok||!data.accepted)throw Error(data.detail||"サーバーHTTP "+res.status);
      lastSig=sig;
      if(data.persistence_queued){
        setStatus("KRESTIVA AI："+count+"/120点をサーバー受付済み。画面を閉じてもサーバー側で保存処理を継続します","#166534");
      }else{
        const saved=!!data.snapshot_persisted,history=!!data.history_persisted;
        setStatus("KRESTIVA AI："+count+"/120点受信。"+(saved&&history?"DB保存完了":saved?"オッズ保存済み・履歴未確認":"DB保存未確認"),saved&&history?"#166534":"#8a5a12");
      }
    }catch(e){setStatus("KRESTIVA AI："+(e?.name==="AbortError"?"保存応答が60秒以内に返りません。通信／DBを確認中":"送信失敗："+e.message),"#7f1d1d");}
    finally{busy=false;}
  }
  setStatus("KRESTIVA AI：3連単オッズを監視中…");
  capture();
  new MutationObserver(capture).observe(document.documentElement,{childList:true,subtree:true,characterData:true});
  setInterval(capture,15000);
})();
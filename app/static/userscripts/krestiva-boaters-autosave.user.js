// ==UserScript==
// @name         KRESTIVA AI - BOATERS自動連携
// @namespace    https://krestiva-ai-staging.onrender.com/
// @version      1.4.5
// @updateURL    https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/staging/krestiva-integrated-ui/app/static/userscripts/krestiva-boaters-autosave.user.js?v=10405
// @downloadURL  https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/staging/krestiva-integrated-ui/app/static/userscripts/krestiva-boaters-autosave.user.js
// @description  BOATERSの3連単オッズ・AI展開・連対率を自動取得してKRESTIVA AIへ送信
// @match        https://boaters-boatrace.com/race/*
// @match        https://www.boaters-boatrace.com/race/*
// @run-at       document-idle
// @grant        none
// ==/UserScript==
(function () {
  "use strict";
  if (window.__KRESTIVA_BOATERS_USERSCRIPT__) return;
  window.__KRESTIVA_BOATERS_USERSCRIPT__ = true;
  const API = "https://krestiva-ai-staging.onrender.com/api/odds/safari-import";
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
  let busy=false,lastSig="",lastCapturedAt="",lastTry=0;
  function setStatus(t,bg){panel.textContent=t;if(bg)panel.style.background=bg;}
  function scheduleAutoRefresh(){
    if(window.__KRESTIVA_BOATERS_AUTO_REFRESH_TIMER__)return;
    window.__KRESTIVA_BOATERS_AUTO_REFRESH_TIMER__=setTimeout(()=>{
      setStatus("KRESTIVA AI：保存済み。最新オッズを再取得するためページを更新します…","#123b66");
      location.reload();
    },30000);
  }
  async function verifyDbSaved(expectedCapturedAt){
    const url="https://krestiva-ai-staging.onrender.com/api/odds/safari-persistence-status/"+venue+"/"+raceNo+"?race_date="+encodeURIComponent(date);
    let last=null;
    for(let attempt=0;attempt<10;attempt++){
      const response=await fetch(url,{method:"GET",mode:"cors",cache:"no-store"});
      if(!response.ok)throw Error("保存確認HTTP "+response.status);
      last=await response.json();
      const savedAt=Date.parse(last&&(last.received_at||last.completed_at||last.fetched_at)||"");
      const expectedAt=Date.parse(expectedCapturedAt||"");
      const isThisCapture=Number.isFinite(savedAt)&&Number.isFinite(expectedAt)&&Math.abs(savedAt-expectedAt)<=60000;
      if(last&&last.snapshot_saved===true&&Number(last.odds_count||0)>=1&&isThisCapture)return last;
      await new Promise(resolve=>setTimeout(resolve,1200));
    }
    throw Error("今回の送信データのDB保存未確認（"+(last&&last.status||"状態不明")+"）。古い保存データを成功扱いせず再試行します");
  }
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
      if(sig===lastSig){setStatus("KRESTIVA AI："+count+"/120点確認済み。DB保存状態を確認中…","#8a5a12");await verifyDbSaved(lastCapturedAt);setStatus("KRESTIVA AI："+count+"/120点・DB保存確認済み。30秒ごとに自動再取得中","#166534");scheduleAutoRefresh();return;}
      setStatus("KRESTIVA AI："+count+"/120点確認。サーバー保存中…","#8a5a12");
      const payload={date,venue,race_no:raceNo,odds:r.odds,scratched_boats:r.scratched,source:"BOATERS Safari連携",captured_at:new Date().toISOString(),odds_phase:/締切時オッズ/.test(document.body.innerText)?"closing":"live"};
      const controller=new AbortController();
      const requestTimeout=setTimeout(()=>controller.abort(),60000);
      let res,data;
      try{
        res=await fetch(API,{method:"POST",mode:"cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify(payload),signal:controller.signal,cache:"no-store"});
        data=await res.json().catch(()=>({}));
      }finally{clearTimeout(requestTimeout);}
      if(!res.ok||!data.accepted)throw Error(data.detail||"サーバーHTTP "+res.status);
      setStatus("KRESTIVA AI："+count+"/120点を受付。DB保存完了を確認中…","#8a5a12");
      const saved=await verifyDbSaved(payload.captured_at);
      lastSig=sig;lastCapturedAt=payload.captured_at;
      setStatus("KRESTIVA AI："+count+"/120点・DB保存完了"+(saved.history_saved?"・履歴 "+(saved.history_record_count||1)+"件":"")+"。30秒ごとに自動再取得中","#166534");scheduleAutoRefresh();
    }catch(e){setStatus("KRESTIVA AI："+(e?.name==="AbortError"?"保存応答が60秒以内に返りません。通信／DBを確認中":"送信失敗："+e.message),"#7f1d1d");}
    finally{busy=false;}
  }
  setStatus("KRESTIVA AI：3連単オッズを監視中…");
  capture();
  new MutationObserver(capture).observe(document.documentElement,{childList:true,subtree:true,characterData:true});
  setInterval(capture,15000);
})();

/* KRESTIVA AI: BOATERS AI展開・連対率自動取得 */
(function () {
  "use strict";
  if (window.__KRESTIVA_BOATERS_AI_USERSCRIPT__) return;
  const path = location.pathname;
  // BOATERSのタブ切替はURLが /odds のままのSPA構成にも対応する
  const match = path.match(/^\/race\/([^/]+)\/(\d{4})-(\d{2})-(\d{2})\/(\d{1,2})R(?:\/(?:data|odds))?\/?$/);
  if (!match) return;
  const bodyText = () => (document.body && document.body.innerText) || "";
  // レースページ上で待機し、連対率・展開タブの表示後にデータを読む
  const venueMap = {kiryu:1,toda:2,edogawa:3,heiwajima:4,tamagawa:5,hamanako:6,gamagori:7,tokoname:8,tsu:9,mikuni:10,biwako:11,suminoe:12,amagasaki:13,naruto:14,marugame:15,kojima:16,miyajima:17,tokuyama:18,shimonoseki:19,wakamatsu:20,ashiya:21,fukuoka:22,karatsu:23,omura:24};
  const venue = venueMap[match[1]], date = match[2]+match[3]+match[4], raceNo = Number(match[5]);
  if (!venue || !raceNo) return;
  window.__KRESTIVA_BOATERS_AI_USERSCRIPT__ = true;
  const API = "https://krestiva-ai-staging.onrender.com/api/boaters-ai/safari-import";
  const badge = document.createElement("div");
  badge.id = "krestivaBoatersAiUserscriptBadge";
  badge.style.cssText = "position:fixed;z-index:2147483647;top:58px;left:8px;right:8px;padding:10px 12px;border-radius:11px;background:#123b66;color:#fff;font:600 12px/1.5 -apple-system,sans-serif;box-shadow:0 2px 10px #0005;pointer-events:none;white-space:normal";
  badge.textContent = "KRESTIVA AI：AI展開・連対率を確認中…";
  (document.body || document.documentElement).appendChild(badge);
  function readBoatersMetrics(){
    var tables=Array.prototype.slice.call(document.querySelectorAll("table,[role='table']"));
    var output=[],period="不明";
    var periodButtons=Array.prototype.slice.call(document.querySelectorAll("button,[role='tab']"));
    var activePeriod=periodButtons.find(function(el){
      return el.getAttribute("aria-pressed")==="true"||
        el.getAttribute("aria-selected")==="true"||
        /(^|\s)(active|selected)(\s|$)/i.test(String(el.className||""));
    });
    if(activePeriod)period=(activePeriod.innerText||activePeriod.textContent||"").trim().replace(/\s+/g," ").slice(0,30);
    function norm(value){return String(value||"").replace(/[\s　]/g,"").replace(/[％]/g,"%").replace(/[Ａ-Ｚａ-ｚ０-９]/g,function(ch){return String.fromCharCode(ch.charCodeAt(0)-0xFEE0);});}
    function metricKey(label){
      var x=norm(label);
      if(/AI.*3連対率|AI3連対率/.test(x))return "ai_top3";
      if(/^(?:全国|当地|モーター|ボート)?3連対率/.test(x)||/^3連率/.test(x))return "top3";
      if(/^(?:全国|当地)?1着率/.test(x))return "first";
      if(/^(?:全国|当地)?2着率/.test(x))return "second";
      if(/^(?:全国|当地)?3着率/.test(x))return "third";
      return null;
    }
    tables.forEach(function(table){
      var rows=Array.prototype.slice.call(table.querySelectorAll("tr,[role='row']"));
      var headerIndex=-1,headers=[],keys={};
      rows.forEach(function(row,index){
        var cells=Array.prototype.slice.call(row.querySelectorAll("th,td,[role='columnheader'],[role='cell']"));
        var labels=cells.map(function(cell){return norm(cell.textContent||cell.innerText||"");});
        var found={};
        labels.forEach(function(label,col){var key=metricKey(label);if(key)found[key]=col;});
        if(Object.keys(found).length){
          headerIndex=index;headers=labels;keys=found;
        }
      });
      if(headerIndex<0)return;
      rows.slice(headerIndex+1).forEach(function(row){
        var cells=Array.prototype.slice.call(row.querySelectorAll("td,th,[role='cell'],[role='gridcell']"));
        if(cells.length<2)return;
        var boatMatch=null,boatColumn=-1;
        for(var bi=0;bi<Math.min(3,cells.length);bi++){
          var candidate=norm(cells[bi].innerText||cells[bi].textContent||"");
          boatMatch=candidate.match(/^([1-6])(?:号艇)?$/);
          if(boatMatch){boatColumn=bi;break;}
        }
        if(!boatMatch)return;
        var item={boat:Number(boatMatch[1])};
        Object.keys(keys).forEach(function(key){
          var cell=cells[keys[key]];
          if(!cell)return;
          var raw=norm(cell.textContent||cell.innerText||"").replace(/,/g,"");
          var match=raw.match(/(\d+(?:\.\d+)?)%?/);
          if(match){
            var value=Number(match[1]);
            if(Number.isFinite(value)&&value>=0&&value<=100)item[key]=value;
          }
        });
        if(Object.keys(item).length>1)output.push(item);
      });
    });
    // BOATERSのAI3連対率はtable要素ではなくCSS grid/divで描画される場合がある。
    // その場合も行・セル相当の要素からヘッダー列と艇番を対応付ける。
    var genericRows=Array.prototype.slice.call(document.querySelectorAll("tr,[role='row'],[class*='table-row'],[class*='TableRow'],[class*='grid-row'],[class*='GridRow']"));
    var genericData=genericRows.map(function(row){
      var cells=Array.prototype.slice.call(row.children||[]).filter(function(el){return (el.innerText||el.textContent||"").trim().length>0;});
      if(cells.length<2)cells=Array.prototype.slice.call(row.querySelectorAll(":scope > td,:scope > th,:scope > [role='cell'],:scope > [role='columnheader'],:scope > [class*='cell'],:scope > [class*='Cell']"));
      return {row:row,cells:cells,labels:cells.map(function(cell){return norm(cell.innerText||cell.textContent||"");})};
    }).filter(function(entry){return entry.cells.length>=3;});
    var genericHeader=-1,genericKeys={};
    genericData.forEach(function(entry,index){
      var found={};
      entry.labels.forEach(function(label,col){var key=metricKey(label);if(key)found[key]=col;});
      if(Object.keys(found).length){genericHeader=index;genericKeys=found;}
    });
    if(genericHeader>=0){
      genericData.slice(genericHeader+1).forEach(function(entry){
        var boatMatch=null;
        for(var bi=0;bi<Math.min(3,entry.cells.length);bi++){
          boatMatch=entry.labels[bi].match(/^([1-6])(?:号艇)?$/);
          if(boatMatch)break;
        }
        if(!boatMatch)return;
        var item={boat:Number(boatMatch[1])};
        Object.keys(genericKeys).forEach(function(key){
          var cell=entry.cells[genericKeys[key]];if(!cell)return;
          var raw=norm(cell.innerText||cell.textContent||"").replace(/,/g,"");
          var match=raw.match(/(\d+(?:\.\d+)?)%?/);
          if(match){var value=Number(match[1]);if(Number.isFinite(value)&&value>=0&&value<=100)item[key]=value;}
        });
        if(Object.keys(item).length>1)output.push(item);
      });
    }
    // BOATERS mobile view can flatten its CSS table into line-based innerText.
    // Use the visible header order and each boat row's percentage sequence as a fallback.
    var visibleLines=String(document.body&&document.body.innerText||"").split(/\n/).map(function(line){return norm(line);}).filter(Boolean);
    var headerLine=visibleLines.findIndex(function(line){return line==="AI3連対率";});
    if(headerLine>=0){
      var lineHeaderKeys=["ai_top3","top3","first","second","third"];
      var lineBoat=null,lineValues=[];
      function flushLineBoat(){
        if(lineBoat&&lineValues.length){
          var lineItem={boat:lineBoat};
          lineHeaderKeys.forEach(function(key,index){if(lineValues[index]!==undefined)lineItem[key]=lineValues[index];});
          if(Object.keys(lineItem).length>1)output.push(lineItem);
        }
        lineBoat=null;lineValues=[];
      }
      visibleLines.slice(headerLine+1).forEach(function(line){
        var boatLine=line.match(/^([1-6])$/);
        if(boatLine){flushLineBoat();lineBoat=Number(boatLine[1]);return;}
        if(!lineBoat)return;
        var pctMatches=line.match(/(\d+(?:\.\d+)?)%/g)||[];
        pctMatches.forEach(function(token){
          var value=Number(token.replace("%",""));
          if(Number.isFinite(value)&&value>=0&&value<=100&&lineValues.length<5)lineValues.push(value);
        });
        if(lineValues.length>=5)flushLineBoat();
      });
      flushLineBoat();
    }
    var byBoat={};
    output.forEach(function(item){if(!byBoat[item.boat])byBoat[item.boat]=item;else Object.keys(item).forEach(function(key){if(key!=="boat")byBoat[item.boat][key]=item[key];});});
    var boats=[1,2,3,4,5,6].filter(function(boat){return !!byBoat[boat];}).map(function(boat){return byBoat[boat];});
    var fieldCounts={ai_top3:0,top3:0,first:0,second:0,third:0};
    boats.forEach(function(item){Object.keys(fieldCounts).forEach(function(key){if(item[key]!==undefined)fieldCounts[key]++;});});
    return {period:period,boats:boats,field_counts:fieldCounts};
  }

  let busy = false, lastSignature = "";
  function readAndSend() {
    if (busy) return;
    const aiText = bodyText().replace(/\s+/g, " ");
    const aiPattern = /([1-6])\s*が\s*[「『]([^」』]+)[」』]\s*の確率\s*今レース\s*(\d+(?:\.\d+)?)\s*%\s*場平均\s*(\d+(?:\.\d+)?)\s*%/g;
    const events = [];
    let item;
    while ((item = aiPattern.exec(aiText)) !== null) events.push({boat:Number(item[1]),method:item[2].trim(),probability:Number(item[3]),venue_average:Number(item[4])});
    const metrics = readBoatersMetrics();
    const signature = JSON.stringify({events,metrics});
    if (!events.length && !(metrics.boats || []).length) {
      badge.textContent = "KRESTIVA AI：対象データの表示待ち（30秒ごとに確認）";
      return;
    }
    if (signature === lastSignature) {
      badge.textContent = "KRESTIVA AI：送信済み・新しいデータ待ち";
      return;
    }
    busy = true;
    badge.textContent = "KRESTIVA AI：取得データを送信中…";
    fetch(API,{method:"POST",mode:"cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify({date,venue,race_no:raceNo,events,metrics,source_url:location.href})})
      .then(async response => { let data={}; try { data=await response.json(); } catch(e) {} if(!response.ok) throw new Error("HTTP "+response.status+(data.detail?"："+data.detail:"")); return data; })
      .then(data => {
        if (!data.accepted) throw new Error("サーバーがデータを受理しませんでした");
        lastSignature = signature;
        const fc = metrics.field_counts || {};
        badge.textContent = "✓ KRESTIVA AI："+(data.persisted?"DB保存済み":"サーバー受信済み・保存確認中")+"／AI展開 "+events.length+"項目／連対率 "+(metrics.boats||[]).length+"/6艇（AI3連対 "+(fc.ai_top3||0)+"・3連対 "+(fc.top3||0)+"・1着 "+(fc.first||0)+"・2着 "+(fc.second||0)+"・3着 "+(fc.third||0)+"）";
        badge.style.background = "#166534";
      })
      .catch(error => { badge.textContent = "KRESTIVA AI：送信失敗 "+error.message+"（30秒後に再試行）"; badge.style.background="#7f1d1d"; })
      .finally(() => { busy=false; });
  }
  // SPAタブ切替・遅延描画に対応。連対率6艇が揃うまでは5秒間隔で再確認し、
  // 取得後は30秒間隔に戻す。署名が同じデータは再送しない。
  let pollTimer = null, pollDelay = 5000, observerTimer = null;
  function schedulePoll(delay){
    if(pollTimer)clearTimeout(pollTimer);
    pollTimer=setTimeout(function(){
      readAndSend();
      const metrics=readBoatersMetrics();
      pollDelay=(metrics.boats||[]).length>=6?30000:5000;
      schedulePoll(pollDelay);
    },delay);
  }
  function wakeAndScan(){clearTimeout(observerTimer);observerTimer=setTimeout(function(){readAndSend();},500);}
  readAndSend();
  schedulePoll(5000);
  new MutationObserver(wakeAndScan).observe(document.documentElement,{childList:true,subtree:true,characterData:true});
  document.addEventListener("visibilitychange",function(){if(!document.hidden)wakeAndScan();});
  window.addEventListener("pageshow",wakeAndScan);
  window.addEventListener("popstate",wakeAndScan);
  ["pushState","replaceState"].forEach(function(method){
    const original=history[method];
    history[method]=function(){const result=original.apply(this,arguments);wakeAndScan();return result;};
  });
})();

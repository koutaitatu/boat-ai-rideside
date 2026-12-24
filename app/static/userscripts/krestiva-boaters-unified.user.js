// ==UserScript==
// @name         KRESTIVA AI - BOATERS統合連携
// @namespace    https://krestiva-ai-staging.onrender.com/
// @version      2.0.4
// @updateURL    https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/staging/krestiva-integrated-ui/app/static/userscripts/krestiva-boaters-unified.user.js
// @downloadURL  https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/staging/krestiva-integrated-ui/app/static/userscripts/krestiva-boaters-unified.user.js
// @description  BOATERSの3連単オッズ・確定着順をKRESTIVA AIへ送信（オッズ画面専用）
// @match        https://boaters-boatrace.com/race/*
// @match        https://www.boaters-boatrace.com/race/*
// @run-at       document-idle
// @grant        none
// ==/UserScript==

(function () {
  'use strict';
  if (window.__KRESTIVA_BOATERS_UNIFIED_V2__) return;
  window.__KRESTIVA_BOATERS_UNIFIED_V2__ = true;

  var path = location.pathname;
  // Keep the BOATERS metrics tab in the current Safari tab.
  function keepMetricsTabInSamePage() {
    var metricsClickUntil = 0;
    function normalized(el) {
      return String(el && (el.innerText || el.textContent) || '').replace(/[\\s　]/g, '');
    }
    function fixLinks(root) {
      if (!root || !root.querySelectorAll) return;
      root.querySelectorAll('a[href]').forEach(function (a) {
        var label = normalized(a);
        if (/連対率[・･/]展開/.test(label)) {
          a.target = '_self';
          a.removeAttribute('rel');
        }
      });
    }
    fixLinks(document);
    document.addEventListener('click', function (event) {
      var el = event.target && event.target.nodeType === 1 ? event.target : event.target && event.target.parentElement;
      var node = el && el.closest ? el.closest('a[href],button,[role="tab"],[role="button"],[onclick]') : null;
      var label = normalized(node);
      if (!/連対率[・･/]展開/.test(label)) return;
      metricsClickUntil = Date.now() + 1500;
      if (node && node.matches('a[href]')) {
        event.preventDefault();
        event.stopImmediatePropagation();
        location.assign(node.href);
      }
    }, true);
    // BOATERS may open the tab through JavaScript window.open rather than an anchor target.
    var nativeOpen = window.open;
    if (!window.__KRESTIVA_METRICS_OPEN_PATCH__) {
      window.__KRESTIVA_METRICS_OPEN_PATCH__ = true;
      window.open = function (url, target, features) {
        if (Date.now() < metricsClickUntil && url) {
          try {
            var destination = new URL(String(url), location.href);
            if (destination.origin === location.origin && /連対率|展開|data/.test(destination.href)) {
              location.assign(destination.href);
              return null;
            }
          } catch (_) {}
        }
        return nativeOpen.call(window, url, target, features);
      };
    }
    new MutationObserver(function (records) {
      records.forEach(function (record) {
        Array.prototype.forEach.call(record.addedNodes || [], function (node) {
          if (node && node.nodeType === 1) {
            if (node.matches && node.matches('a[href]') && /連対率[・･/]展開/.test(normalized(node))) {
              node.target = '_self';
              node.removeAttribute('rel');
            }
            fixLinks(node);
          }
        });
      });
    }).observe(document.documentElement, {childList:true,subtree:true});
  }
  keepMetricsTabInSamePage();
  var oddsPage = /\/odds\/?$/.test(path);
  var raceMatch = path.match(/\/([^/]+)\/(\d{4})-(\d{2})-(\d{2})\/(\d{1,2})R(?:\/|$)/);

  // Odds: automatically run the integrated 120-combination capture and server saver; no bookmarklet action is required.
  if (oddsPage) {
    // BOATERS changes to its "締切時オッズ" view after the deadline, but may
    // require one page reload. sessionStorage guarantees at most one reload per race/tab.
    var reloadKey = 'krestiva-boaters-closing-reload:' + path;
    var stageKey = 'krestiva-boaters-capture-stage:' + path;
    var pageText = (document.body && (document.body.innerText || document.body.textContent)) || '';
    var hasClosingLabel = /締切時オッズ/.test(pageText);
    var reloadBadge = document.getElementById('krestiva-closing-reload-status');
    if (!reloadBadge) {
      reloadBadge = document.createElement('div');
      reloadBadge.id = 'krestiva-closing-reload-status';
      reloadBadge.style.cssText = 'position:fixed;z-index:2147483646;top:58px;left:10px;right:10px;padding:8px 11px;border-radius:10px;background:#173657;color:#fff;font:600 12px -apple-system,sans-serif;box-shadow:0 3px 12px #0004';
      (document.body || document.documentElement).appendChild(reloadBadge);
    }
    function tokyoDateNow() {
      return new Intl.DateTimeFormat('en-CA', {timeZone:'Asia/Tokyo',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date()).replace(/-/g,'');
    }
    function armDeadlineReload() {
      if (hasClosingLabel) {
        reloadBadge.textContent = 'BOATERS：締切時オッズ表示を確認。速報・最終オッズを取得します。';
      }
      var captureStage = 'initial';
      try { captureStage = sessionStorage.getItem(stageKey) || 'initial'; } catch (_) {}
      if (captureStage === 'final') {
        reloadBadge.textContent = 'BOATERS：締切5分後の最終取得を実行済み。';
        return;
      }
      if (!raceMatch || tokyoDateNow() !== (raceMatch[2] + raceMatch[3] + raceMatch[4])) {
        reloadBadge.textContent = 'BOATERS：当日レースの締切時刻を確認できないため、自動再読み込みは待機中です。';
        return;
      }
      var deadlineMatch = pageText.match(/締切\s*(\d{1,2}):(\d{2})/);
      if (!deadlineMatch) {
        reloadBadge.textContent = 'BOATERS：締切時刻を読み取れません。自動再読み込みは未設定です。';
        return;
      }
      var hh = Number(deadlineMatch[1]), mm = Number(deadlineMatch[2]);
      if (hh > 23 || mm > 59) return;
      var dateText = raceMatch[2] + '-' + raceMatch[3] + '-' + raceMatch[4];
      var deadlineMs = Date.parse(dateText + 'T' + String(hh).padStart(2,'0') + ':' + String(mm).padStart(2,'0') + ':00+09:00');
      if (!Number.isFinite(deadlineMs)) return;
      var reloadAt = deadlineMs + (captureStage === 'first' ? 300000 : 60000);
      var reloadStarted = false;
      function checkDeadlineAndReload() {
        if (reloadStarted) return;
        var currentText = (document.body && (document.body.innerText || document.body.textContent)) || '';
        if (/締切時オッズ/.test(currentText)) {
          try { sessionStorage.removeItem(reloadKey); } catch (_) {}
          reloadBadge.textContent = 'BOATERS：締切時オッズ表示を確認しました。';
          return;
        }
        var remaining = reloadAt - Date.now();
        if (remaining > 0) {
          reloadBadge.textContent = 'BOATERS：締切後の自動再読み込みを予約中（締切 ' + String(hh).padStart(2,'0') + ':' + String(mm).padStart(2,'0') + '）';
          return;
        }
        reloadStarted = true;
        try { sessionStorage.setItem(stageKey, captureStage === 'first' ? 'final' : 'first'); } catch (_) {}
        reloadBadge.textContent = captureStage === 'first' ? 'BOATERS：締切5分後の最終オッズを再取得します…' : 'BOATERS：締切1分後の速報オッズを取得します…';
        setTimeout(function() { location.reload(); }, 150);
      }
      reloadBadge.textContent = 'BOATERS：締切 ' + String(hh).padStart(2,'0') + ':' + String(mm).padStart(2,'0') + (captureStage === 'first' ? ' の約1分後に速報取得します。' : ' の約5分後に最終取得します。');
      var delay = Math.max(0, reloadAt - Date.now());
      window.setTimeout(checkDeadlineAndReload, delay);
      // iOS Safari may throttle timers in a background tab; check again when it becomes active.
      document.addEventListener('visibilitychange', function() {
        if (!document.hidden) checkDeadlineAndReload();
      });
      window.addEventListener('pageshow', checkDeadlineAndReload);
    }
    armDeadlineReload();


    // Integrated 120-combination odds capture. No external script or bookmarklet.
    var venueMap = {kiryu:1,toda:2,edogawa:3,heiwajima:4,tamagawa:5,hamanako:6,gamagori:7,tokoname:8,tsu:9,mikuni:10,biwako:11,suminoe:12,amagasaki:13,naruto:14,marugame:15,kojima:16,miyajima:17,tokuyama:18,shimonoseki:19,wakamatsu:20,ashiya:21,fukuoka:22,karatsu:23,omura:24};
    var oddsVenue=venueMap[raceMatch && raceMatch[1]], oddsDate=raceMatch && raceMatch[2]+raceMatch[3]+raceMatch[4], oddsRace=raceMatch && Number(raceMatch[5]);
    var tickets=[];
    for(var x=1;x<=6;x++)for(var y=1;y<=6;y++)if(y!==x)for(var z=1;z<=6;z++)if(z!==x&&z!==y)tickets.push(x+"-"+y+"-"+z);
    var oddsBusy=false,oddsLastSignature="",oddsLastCapturedAt="",oddsLastTry=0;
    function oddsStatus(message,color){reloadBadge.textContent=message;if(color)reloadBadge.style.background=color;}
    function extractOdds(){
      var result={},missing=[];
      var cells=Array.prototype.slice.call(document.querySelectorAll("div.chakra-stack.css-130bjmo"));
      if(cells.length===120){
        cells.forEach(function(el,i){
          var raw=String(el.innerText||el.textContent||"").trim();
          if(/欠場/.test(raw)){
            var sm=raw.match(/^\s*([1-6])\s*(?:\n\s*)+欠場\s*$/);
            if(!sm||tickets[i].split("-").indexOf(sm[1])<0)throw Error("欠場表示の判定不一致");
            missing.push(tickets[i]);return;
          }
          var ns=raw.replace(/,/g,"").replace(/倍/g,"").match(/\d+(?:\.\d+)?/g)||[];
          var n=ns.length?Number(ns[ns.length-1]):NaN;
          if(!Number.isFinite(n)||n<1)throw Error("組合せ"+tickets[i]+"の数値がありません");
          result[tickets[i]]=n;
        });
        var scratched=[1,2,3,4,5,6].filter(function(boat){return tickets.every(function(t){return t.split("-").indexOf(String(boat))<0||missing.indexOf(t)>=0;});});
        var expected=tickets.filter(function(t){return !t.split("-").some(function(v){return scratched.indexOf(Number(v))>=0;});});
        if(expected.length!==Object.keys(result).length||expected.some(function(t){return result[t]===undefined;}))throw Error("欠場艇とオッズ点数が一致しません");
        return {odds:result,scratched:scratched};
      }
      var tables=Array.prototype.slice.call(document.querySelectorAll("table")).map(function(tb){
        return Array.prototype.slice.call(tb.querySelectorAll("td")).map(function(td){
          var raw=String(td.textContent||"").replace(/,/g,"").replace(/倍/g,"").trim();
          if(!/^\d+(?:\.\d+)?$/.test(raw))return null;
          var n=Number(raw);return Number.isFinite(n)&&n>=1?n:null;
        }).filter(function(n){return n!==null;});
      }).filter(function(row){return row.length===120;});
      if(tables.length===1){tickets.forEach(function(t,i){result[t]=tables[0][i];});return {odds:result,scratched:[]};}
      throw Error("120点の表示を一意に特定できません（専用セル"+cells.length+"個）");
    }
    async function verifyOddsSaved(capturedAt){
      var url="https://krestiva-ai-staging.onrender.com/api/odds/safari-persistence-status/"+oddsVenue+"/"+oddsRace+"?race_date="+encodeURIComponent(oddsDate);
      var last=null;
      for(var i=0;i<10;i++){
        var response=await fetch(url,{method:"GET",mode:"cors",cache:"no-store"});
        if(!response.ok)throw Error("保存確認HTTP "+response.status);
        last=await response.json();
        var savedAt=Date.parse(last&&(last.received_at||last.completed_at||last.fetched_at)||"");
        var expectedAt=Date.parse(capturedAt||"");
        if(last&&last.snapshot_saved===true&&Number(last.odds_count||0)>=1&&Number.isFinite(savedAt)&&Number.isFinite(expectedAt)&&Math.abs(savedAt-expectedAt)<=60000)return last;
        await new Promise(function(resolve){setTimeout(resolve,1200);});
      }
      throw Error("今回送信分のDB保存を確認できません（"+(last&&last.status||"状態不明")+"）");
    }
    async function captureOdds(){
      if(oddsBusy||Date.now()-oddsLastTry<9000)return;
      oddsBusy=true;oddsLastTry=Date.now();
      try{
        var extracted=extractOdds(),count=Object.keys(extracted.odds).length;
        var expectedCount=tickets.filter(function(t){return !t.split("-").some(function(v){return extracted.scratched.indexOf(Number(v))>=0;});}).length;
        if(!count||count!==expectedCount)throw Error("点数不足："+count+"/"+expectedCount);
        var signature=tickets.filter(function(t){return extracted.odds[t]!==undefined;}).map(function(t){return t+"="+extracted.odds[t];}).join("|");
        if(signature===oddsLastSignature){
          oddsStatus("KRESTIVA AI：3連単 "+count+"/120点・変動なし／保存確認済み","#166534");return;
        }
        var payload={date:oddsDate,venue:oddsVenue,race_no:oddsRace,odds:extracted.odds,scratched_boats:extracted.scratched,source:"BOATERS Safari連携",captured_at:new Date().toISOString(),odds_phase:/締切時オッズ/.test((document.body&&document.body.innerText)||"")?"closing":"live"};
        oddsStatus("KRESTIVA AI：3連単 "+count+"/120点確認・送信中…","#8a5a12");
        var controller=new AbortController(),timeout=setTimeout(function(){controller.abort();},60000),res,data;
        try{
          res=await fetch("https://krestiva-ai-staging.onrender.com/api/odds/safari-import",{method:"POST",mode:"cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify(payload),signal:controller.signal,cache:"no-store"});
          data=await res.json().catch(function(){return {};});
        }finally{clearTimeout(timeout);}
        if(!res.ok||!data.accepted)throw Error(data.detail||"送信HTTP "+res.status);
        var saved=await verifyOddsSaved(payload.captured_at);
        oddsLastSignature=signature;oddsLastCapturedAt=payload.captured_at;
        oddsStatus("✓ KRESTIVA AI：3連単 "+count+"/120点・DB保存確認済み"+(saved.history_saved?"・履歴保存済み":""),"#166534");
      }catch(error){oddsStatus("KRESTIVA AI：3連単送信エラー "+(error&&error.message||error),"#7f1d1d");}
      finally{oddsBusy=false;}
    }
    if(!oddsVenue||!oddsRace){oddsStatus("KRESTIVA AI：レース情報を特定できません","#7f1d1d");}
    else{
      oddsStatus("KRESTIVA AI：3連単120点の表示を確認中…");
      captureOdds();
      new MutationObserver(function(){captureOdds();}).observe(document.documentElement,{childList:true,subtree:true,characterData:true});
      window.setInterval(captureOdds,15000);
    }
    return;  }

  // Confirmed race results: read only the visible BOATERS result table and send it to staging.
  var resultPage = /\/race-result\/?$/.test(path);
  if (resultPage && raceMatch) {
    var resultVenueMap = {kiryu:1,toda:2,edogawa:3,heiwajima:4,tamagawa:5,hamanako:6,gamagori:7,tokoname:8,tsu:9,mikuni:10,biwako:11,suminoe:12,amagasaki:13,naruto:14,marugame:15,kojima:16,miyajima:17,tokuyama:18,shimonoseki:19,wakamatsu:20,ashiya:21,fukuoka:22,karatsu:23,omura:24};
    var resultVenue = resultVenueMap[raceMatch[1]];
    var resultDate = raceMatch[2] + raceMatch[3] + raceMatch[4];
    var resultRaceNo = Number(raceMatch[5]);
    if (!resultVenue || !resultRaceNo) return;

    var resultBadge = document.getElementById('krestiva-result-userscript');
    if (!resultBadge) {
      resultBadge = document.createElement('div');
      resultBadge.id = 'krestiva-result-userscript';
      resultBadge.style.cssText = 'position:fixed;z-index:2147483647;top:10px;left:10px;right:10px;padding:10px 12px;border-radius:10px;background:#123b66;color:#fff;font:600 13px -apple-system,sans-serif;box-shadow:0 3px 14px #0005';
      (document.body || document.documentElement).appendChild(resultBadge);
    }
    var resultButton = document.createElement('button');
    resultButton.type = 'button';
    resultButton.textContent = '確定着順をKRESTIVAへ送信';
    resultButton.style.cssText = 'position:fixed;z-index:2147483647;top:58px;right:10px;padding:9px 12px;border:0;border-radius:8px;background:#fff;color:#123b66;font:600 12px -apple-system,sans-serif;box-shadow:0 2px 9px #0004';
    (document.body || document.documentElement).appendChild(resultButton);

    function normalizeResultText(value) {
      return String(value || '').replace(/[０-９]/g, function(ch) { return String.fromCharCode(ch.charCodeAt(0)-0xFEE0); }).replace(/[\s　]+/g, '').replace(/号艇|番艇/g, '');
    }
    function readBoatersResult() {
      var payout = null, popularity = null, order = null;
      var rowNodes = Array.prototype.slice.call(document.querySelectorAll('table tr,[role="table"] [role="row"]'));
      rowNodes.forEach(function(row) {
        var cells = Array.prototype.slice.call(row.querySelectorAll('th,td,[role="cell"],[role="columnheader"],[role="gridcell"]'));
        var parts = cells.map(function(cell) { return String(cell.innerText || cell.textContent || '').replace(/\s+/g,' ').trim(); });
        var rowText = parts.join(' ');
        if (!/3連単/.test(rowText)) return;
        var comboMatch = rowText.match(/([1-6])\s*[-－ー―−—–]\s*([1-6])\s*[-－ー―−—–]\s*([1-6])/);
        if (!comboMatch) return;
        var nums = [Number(comboMatch[1]), Number(comboMatch[2]), Number(comboMatch[3])];
        if (new Set(nums).size !== 3) return;
        order = nums;
        var yenText = rowText.match(/([0-9][0-9,]*)\s*円/);
        if (yenText) payout = Number(yenText[1].replace(/,/g,''));
        var popularityText = rowText.match(/([0-9]{1,3})\s*(?:番人気|人気)/);
        if (popularityText) popularity = Number(popularityText[1]);
        // BOATERS may render popularity as a bare final table cell (e.g. 25).
        if (popularity === null && parts.length >= 4) {
          var lastNum = parts[parts.length - 1].match(/^([0-9]{1,3})$/);
          if (lastNum) popularity = Number(lastNum[1]);
        }
      });

      // Fallback to the result-ranking table when it is present.
      if (!order) {
        var finish = {};
        rowNodes.forEach(function(row) {
          var cells = Array.prototype.slice.call(row.querySelectorAll('th,td,[role="cell"],[role="columnheader"]'));
          if (cells.length < 2) return;
          var labels = cells.map(function(cell) { return normalizeResultText(cell.innerText || cell.textContent); });
          var rankIndex = labels.findIndex(function(x) { return /^(着順|順位|着)$/.test(x); });
          var boatIndex = labels.findIndex(function(x) { return /^(艇番|艇|枠番|ボート)$/.test(x); });
          if (rankIndex < 0 || boatIndex < 0) return;
          var bodyRows = row.parentElement ? Array.prototype.slice.call(row.parentElement.querySelectorAll('tr,[role="row"]')) : [];
          bodyRows.forEach(function(dataRow) {
            if (dataRow === row) return;
            var vals = Array.prototype.slice.call(dataRow.querySelectorAll('td,th,[role="cell"],[role="gridcell"]')).map(function(cell) { return normalizeResultText(cell.innerText || cell.textContent); });
            var rank = Number((vals[rankIndex] || '').match(/^[1-6]/)?.[0]);
            var boat = Number((vals[boatIndex] || '').match(/^[1-6]/)?.[0]);
            if (rank >= 1 && rank <= 6 && boat >= 1 && boat <= 6) finish[rank] = boat;
          });
        });
        var fullOrder = [1,2,3,4,5,6].map(function(rank) { return finish[rank]; }).filter(Boolean);
        if (fullOrder.length >= 3 && new Set(fullOrder).size === fullOrder.length) order = fullOrder;
      }

      // Last fallback: BOATERS result table text can be split across separate DOM cells/lines.
      if (!order) {
        var allText = (document.body && (document.body.innerText || document.body.textContent)) || '';
        var flat = allText.replace(/[\s　]+/g,' ');
        var match = flat.match(/3連単.{0,100}?([1-6])\s*[-－ー―−—–]\s*([1-6])\s*[-－ー―−—–]\s*([1-6]).{0,100}?([0-9][0-9,]*)\s*円/);
        if (match && new Set([match[1],match[2],match[3]]).size === 3) {
          order = [Number(match[1]),Number(match[2]),Number(match[3])];
          payout = Number(match[4].replace(/,/g,''));
        }
      }
      if (!order || order.length < 3) return null;
      return {finish_order:order, payout:payout, popularity:popularity};
    }
    var resultBusy = false;
    function sendResult() {
      if (resultBusy) return;
      var parsed = readBoatersResult();
      if (!parsed) {
        resultBadge.textContent = 'KRESTIVA AI：確定着順を表から読み取れません。結果表示後に再試行してください。';
        return;
      }
      resultBusy = true;
      resultButton.disabled = true;
      resultBadge.textContent = 'KRESTIVA AI：着順 ' + parsed.finish_order.slice(0,3).join('-') + ' を送信中…';
      fetch('https://krestiva-ai-staging.onrender.com/api/result/boaters-safari-import', {
        method:'POST', mode:'cors', headers:{'Content-Type':'text/plain;charset=UTF-8'},
        body:JSON.stringify({
          date:resultDate, venue:resultVenue, race_no:resultRaceNo,
          finish_order:parsed.finish_order, payout:parsed.payout,
          popularity:parsed.popularity, source_url:location.href
        })
      }).then(function(res) {
        return res.json().then(function(body) { if (!res.ok) throw new Error(body.detail || ('HTTP '+res.status)); return body; });
      }).then(function(body) {
        if (!body.saved) throw new Error(body.message || 'DB保存未確認');
        resultBadge.textContent = '✓ KRESTIVA AI：着順 ' + body.finish_order.slice(0,3).join('-') + ' を保存' + (body.payout_saved ? '・払戻も保存' : '・払戻は未取得');
        resultButton.textContent = '保存済み';
      }).catch(function(err) {
        resultBadge.textContent = 'KRESTIVA AI：結果送信エラー ' + err.message;
        resultButton.disabled = false;
      }).finally(function() { resultBusy = false; });
    }
    resultButton.addEventListener('click', sendResult);
    window.setTimeout(function() {
      var parsed = readBoatersResult();
      resultBadge.textContent = parsed
        ? 'KRESTIVA AI：BOATERS確定着順を検出（' + parsed.finish_order.slice(0,3).join('-') + '）。送信ボタンで保存できます。'
        : 'KRESTIVA AI：BOATERS結果の表示待ち。表示後に送信ボタンを押してください。';
    }, 1000);
    return;
  }
})();

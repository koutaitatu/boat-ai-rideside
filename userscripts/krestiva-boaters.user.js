// ==UserScript==
// @name         KRESTIVA AI - BOATERS Auto Sync
// @namespace    https://krestiva-ai-staging.onrender.com/
// @updateURL  https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/staging/krestiva-integrated-ui/userscripts/krestiva-boaters.user.js?v=11028
// @downloadURL https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/staging/krestiva-integrated-ui/userscripts/krestiva-boaters.user.js?v=11027
// @version      1.10.28
// @description  BOATERSのオッズ・AI展開・連対率・確定着順をKRESTIVA AIへ送信（1本統合版）
// @match        https://boaters-boatrace.com/race/*
// @match        https://www.boaters-boatrace.com/race/*
// @run-at       document-idle
// @grant        none
// ==/UserScript==

(function () {
  'use strict';
  if (window.__KRESTIVA_BOATERS_USERSCRIPT_LOADED__) return;
  window.__KRESTIVA_BOATERS_USERSCRIPT_LOADED__ = true;

  var path = location.pathname;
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

    function loadOddsModule() {
      if (window.__KRESTIVA_ODDS_MODULE_STARTED__) return;
      window.__KRESTIVA_ODDS_MODULE_STARTED__ = true;
      var oddsScript = document.createElement('script');
      oddsScript.src = 'https://krestiva-ai-staging.onrender.com/static/odds-bookmarklet.js?v=64';
      oddsScript.onload = function() { console.info('[KRESTIVA] BOATERS odds auto-sync v64 loaded'); };
      oddsScript.onerror = function() {
        window.__KRESTIVA_ODDS_MODULE_STARTED__ = false;
        var errorBadge = document.getElementById('krestiva-closing-reload-status');
        if (errorBadge) errorBadge.textContent = 'KRESTIVA AI：オッズ自動送信モジュールを読み込めません。通信状態を確認してください。';
      };
      oddsScript.async = true;
      (document.head || document.documentElement).appendChild(oddsScript);
    }
    function hasTrifectaMode() {
      if (new URLSearchParams(location.search).get('odds-content') === '3rentan') return true;
      var text = (document.body && (document.body.innerText || document.body.textContent)) || '';
      var selected = Array.prototype.slice.call(document.querySelectorAll('button,a,[role="tab"],[role="button"],label,[tabindex]')).some(function(el) {
        var label = (el.innerText || el.textContent || '').replace(/\s+/g, '').trim();
        if (label !== '3連単' && label !== '3連単オッズ') return false;
        var cls = String(el.className || '');
        var aria = el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-pressed') === 'true';
        var active = /(^|\s)(active|selected)(\s|$)/i.test(cls);
        var bg = '';
        try { bg = window.getComputedStyle(el).backgroundColor; } catch (_) {}
        return aria || active || bg === 'rgb(34, 34, 34)' || bg === 'rgb(35, 35, 35)';
      });
      return selected && /通常/.test(text);
    }
    function selectTrifectaAndLoad(attempt) {
      if (hasTrifectaMode()) { loadOddsModule(); return; }
      var candidates = Array.prototype.slice.call(document.querySelectorAll('button,a,[role="tab"],[role="button"],label,[tabindex]'));
      var target = candidates.find(function(el) {
        var label = (el.innerText || el.textContent || '').replace(/\s+/g, '').trim();
        return label === '3連単' || label === '3連単オッズ';
      });
      if (target && attempt === 0) {
        try { target.click(); } catch (_) {}
      }
      if (hasTrifectaMode()) { loadOddsModule(); return; }
      if (attempt < 20) {
        window.setTimeout(function() { selectTrifectaAndLoad(attempt + 1); }, 500);
        return;
      }
      var status = document.getElementById('krestiva-closing-reload-status');
      if (status) status.textContent = 'KRESTIVA AI：3連単タブを自動選択できません。オッズ画面の「3連単」を一度選択してください。';
    }
    selectTrifectaAndLoad(0);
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

/* KRESTIVA AI: BOATERS AI展開・連対率自動取得 */
(function () {
  "use strict";
  const path = location.pathname;
  // BOATERSのタブ切替はURLが /odds のままのSPA構成にも対応する
  const match = path.match(/^\/race\/([^/]+)\/(\d{4})-(\d{2})-(\d{2})\/(\d{1,2})R(?:\/(?:data|odds))?\/?$/);
  if (!match) return;
  // Run the explicit metrics-tab handoff BEFORE any duplicate-script guards.
  // The separate data collector must never prevent navigation to this tab.
  if(new URLSearchParams(location.search).get('krestiva_metrics')==='1'){
    let attempts=0, clicked=false;
    const selectMetricsTab=()=>{
      if(clicked)return true;
      const candidates=Array.from(document.querySelectorAll('a,button,[role="tab"],[role="button"],[onclick],li,div'));
      const target=candidates.find(el=>{
        const label=String(el.innerText||el.textContent||'').replace(/\s+/g,' ').trim();
        const rect=el.getBoundingClientRect();
        return label.length<=24&&/連対率\s*[・･/]\s*展開/.test(label)&&rect.width>0&&rect.height>0;
      });
      if(target){
        const clickable=target.closest('a,button,[role="tab"],[role="button"],[onclick]')||target;
        clicked=true;clickable.click();badgeMetricsStatus();return true;
      }
      return false;
    };
    const badgeMetricsStatus=()=>{
      let b=document.getElementById('krestivaMetricsTabHandoff');
      if(!b){b=document.createElement('div');b.id='krestivaMetricsTabHandoff';b.style.cssText='position:fixed;z-index:2147483647;top:105px;left:8px;right:8px;padding:9px 12px;border-radius:10px;background:#174b35;color:white;font:600 12px/1.5 -apple-system,sans-serif';(document.body||document.documentElement).appendChild(b);}
      b.textContent='KRESTIVA AI：BOATERS連対率・展開タブを開きました。データ取得を確認中…';
    };
    const timer=setInterval(()=>{attempts++;if(selectMetricsTab()||attempts>=40){clearInterval(timer);if(!clicked){let b=document.getElementById('krestivaMetricsTabHandoff');if(!b){b=document.createElement('div');b.id='krestivaMetricsTabHandoff';b.style.cssText='position:fixed;z-index:2147483647;top:105px;left:8px;right:8px;padding:9px 12px;border-radius:10px;background:#78350f;color:white;font:600 12px/1.5 -apple-system,sans-serif';(document.body||document.documentElement).appendChild(b);}b.textContent='KRESTIVA AI：連対率・展開タブが見つかりません。BOATERSのタブを手動で選択してください。';}}},500);
    new MutationObserver(()=>{if(selectMetricsTab())clearInterval(timer);}).observe(document.documentElement,{childList:true,subtree:true});
  }
  if (window.__KRESTIVA_BOATERS_AI_USERSCRIPT__) return;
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
            if(/^(?:全国|当地)?(?:2連対率|連対率)/.test(x))return "top2";
            if(/^(?:全国|当地)?1着率/.test(x))return "first";
            if(/^(?:全国|当地)?2着率/.test(x))return "second";
            if(/^(?:全国|当地)?3着率/.test(x))return "third";
            return null;
          }
          // BOATERSの「AI3連対率・枠別勝率」は通常のHTML tableとして表示される。
          // まずtableの直下セルを使って列見出しと6艇の値を対応付ける。
          // ネストしたセルを重複カウントしないため、:scope > th/td を優先する。
          function directCells(row){
            var direct=Array.prototype.slice.call(row.children||[]).filter(function(el){
              return /^(TH|TD)$/.test(el.tagName||"");
            });
            return direct.length?direct:Array.prototype.slice.call(row.querySelectorAll("th,td"));
          }
          function readPercent(cell){
            var raw=norm(cell&&((cell.innerText||cell.textContent)||"")).replace(/,/g,"");
            var match=raw.match(/(\\d+(?:\\.\\d+)?)\\s*%?/);
            if(!match)return null;
            var value=Number(match[1]);
            return Number.isFinite(value)&&value>=0&&value<=100?value:null;
          }
          Array.prototype.slice.call(document.querySelectorAll("table")).forEach(function(table){
            var rows=Array.prototype.slice.call(table.querySelectorAll("tr"));
            var header=-1,columns={};
            rows.forEach(function(row,index){
              var cells=directCells(row),found={};
              cells.forEach(function(cell,col){
                var key=metricKey(cell.innerText||cell.textContent||"");
                if(key)found[key]=col;
              });
              if(Object.keys(found).length>=2){header=index;columns=found;}
            });
            if(header<0)return;
            rows.slice(header+1).forEach(function(row){
              var cells=directCells(row);if(cells.length<3)return;
              var boat=null;
              for(var i=0;i<Math.min(3,cells.length);i++){
                var match=norm(cells[i].innerText||cells[i].textContent||"").match(/^([1-6])(?:号艇)?$/);
                if(match){boat=Number(match[1]);break;}
              }
              if(!boat)return;
              var item={boat:boat};
              Object.keys(columns).forEach(function(key){
                var value=readPercent(cells[columns[key]]);
                if(value!==null)item[key]=value;
              });
              if(Object.keys(item).length>1)output.push(item);
            });
          });
          // tableで値を取れなかった場合はdiv/grid/ARIA形式を調べる。
          var rowSelector="tr,[role='row'],[class*='row'],[class*='Row'],[class*='grid-row'],[class*='GridRow']";
          var cellSelector="th,td,[role='columnheader'],[role='cell'],[role='gridcell'],[class*='cell'],[class*='Cell']";
          var rowNodes=Array.prototype.slice.call(document.querySelectorAll(rowSelector));
          var seenRows=new Set();
          rowNodes=rowNodes.filter(function(row){
            if(seenRows.has(row))return false;seenRows.add(row);
            return row.querySelectorAll(cellSelector).length>=2;
          });
          // ヘッダー行の列位置を見つけ、同じ行構造の艇データを読む。
          var headerIndex=-1,keys={};
          rowNodes.forEach(function(row,index){
            var cells=Array.prototype.slice.call(row.querySelectorAll(cellSelector));
            var found={};
            cells.forEach(function(cell,col){var key=metricKey(cell.textContent||cell.innerText||"");if(key)found[key]=col;});
            if(Object.keys(found).length>=1){headerIndex=index;keys=found;}
          });
          if(headerIndex>=0){
            rowNodes.slice(headerIndex+1).forEach(function(row){
              var cells=Array.prototype.slice.call(row.querySelectorAll(cellSelector));
              if(cells.length<2)return;
              var boatMatch=null;
              for(var bi=0;bi<Math.min(4,cells.length);bi++){
                boatMatch=norm(cells[bi].innerText||cells[bi].textContent||"").match(/^([1-6])(?:号艇)?$/);
                if(boatMatch)break;
              }
              if(!boatMatch)return;
              var item={boat:Number(boatMatch[1])};
              Object.keys(keys).forEach(function(key){
                var cell=cells[keys[key]];if(!cell)return;
                var raw=norm(cell.textContent||cell.innerText||"").replace(/,/g,"");
                var match=raw.match(/(\d+(?:\.\d+)?)%?/);
                if(match){var value=Number(match[1]);if(Number.isFinite(value)&&value>=0&&value<=100)item[key]=value;}
              });
              if(Object.keys(item).length>1)output.push(item);
            });
          }
          // 行要素が使われていない画面向けの予備処理。
          // 各艇の表示ブロック内にあるパーセント値を列順で対応付ける。
          if(!output.length){
            var all=Array.prototype.slice.call(document.querySelectorAll("div,li,section,article"));
            var candidates=all.filter(function(el){
              var text=norm(el.innerText||el.textContent||"");
              return /^([1-6])(?:号艇)?/.test(text)&&/%/.test(text)&&text.length<1200&&el.children.length>=2;
            }).sort(function(a,b){return (a.innerText||"").length-(b.innerText||"").length;});
            var byBoat={};
            candidates.forEach(function(el){
              var text=String(el.innerText||el.textContent||"");
              var head=norm(text).match(/^([1-6])(?:号艇)?/);if(!head)return;
              var vals=(text.match(/\d+(?:\.\d+)?\s*%/g)||[]).map(function(v){return Number(v.replace(/[^0-9.]/g,""));}).filter(function(v){return Number.isFinite(v)&&v>=0&&v<=100;});
              if(vals.length<2)return;
              var item={boat:Number(head[1])};
              // BOATERSの表列順：AI3連対率、3連対率、1着率、2着率、3着率
              ["ai_top3","top3","first","second","third"].forEach(function(key,index){if(vals[index]!==undefined)item[key]=vals[index];});
              if(!byBoat[item.boat]||Object.keys(item).length>Object.keys(byBoat[item.boat]).length)byBoat[item.boat]=item;
            });
            output=Object.keys(byBoat).map(function(k){return byBoat[k];});
          }
          var byBoat={};
          output.forEach(function(item){
            if(!byBoat[item.boat])byBoat[item.boat]=item;
            else Object.keys(item).forEach(function(key){if(key!=="boat")byBoat[item.boat][key]=item[key];});
          });
          var boats=[1,2,3,4,5,6].filter(function(boat){return !!byBoat[boat];}).map(function(boat){return byBoat[boat];});
          var fieldCounts={ai_top3:0,top2:0,top3:0,first:0,second:0,third:0};
          boats.forEach(function(item){Object.keys(fieldCounts).forEach(function(key){if(item[key]!==undefined)fieldCounts[key]++;});});
          return {period:period,boats:boats,field_counts:fieldCounts};
        }

  let busy = false, lastSignature = "", cachedMetrics = null, metricsSent = false;
  function readAndSend() {
    if (busy) return;
    const aiText = bodyText().replace(/\s+/g, " ");
    const aiPattern = /([1-6])\s*が\s*[「『]([^」』]+)[」』]\s*の確率\s*今レース\s*(\d+(?:\.\d+)?)\s*%\s*場平均\s*(\d+(?:\.\d+)?)\s*%/g;
    const events = [];
    let item;
    while ((item = aiPattern.exec(aiText)) !== null) events.push({boat:Number(item[1]),method:item[2].trim(),probability:Number(item[3]),venue_average:Number(item[4])});

    // 連対率はBOATERS上で変化しないため、6艇分を一度取得したら保持し、再読込しない。
    if (!cachedMetrics) {
      const found = readBoatersMetrics();
      if ((found.boats || []).length === 6) cachedMetrics = found;
    }
    const metricsForPayload = metricsSent ? undefined : cachedMetrics;
    const signature = JSON.stringify({events,metrics:metricsForPayload || null});
    if (!events.length && !(metricsForPayload && (metricsForPayload.boats || []).length)) {
      badge.textContent = "KRESTIVA AI：対象データの表示待ち（連対率は取得後に固定）";
      return;
    }
    if (signature === lastSignature) {
      badge.textContent = "KRESTIVA AI：送信済み・新しいAI展開データ待ち";
      return;
    }
    busy = true;
    badge.textContent = "KRESTIVA AI：取得データを送信中…";
    const payload = {date,venue,race_no:raceNo,events,source_url:location.href};
    if (metricsForPayload) payload.metrics = metricsForPayload;
    fetch(API,{method:"POST",mode:"cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify(payload)})
      .then(async response => { let data={}; try { data=await response.json(); } catch(e) {} if(!response.ok) throw new Error("HTTP "+response.status+(data.detail?"："+data.detail:"")); return data; })
      .then(data => {
        if (!data.accepted) throw new Error("サーバーがデータを受理しませんでした");
        lastSignature = signature;
        if (metricsForPayload && (metricsForPayload.boats || []).length) metricsSent = true;
        const fc = (cachedMetrics && cachedMetrics.field_counts) || {};
        badge.textContent = "✓ KRESTIVA AI："+(data.persisted?"DB保存済み":"サーバー受信済み・保存確認中")+"／AI展開 "+events.length+"項目／連対率 "+(fc.top2||0)+"/6艇（初回取得・固定）";
        badge.style.background = "#166534";
      })
      .catch(error => { badge.textContent = "KRESTIVA AI：送信失敗 "+error.message+"（30秒後に再試行）"; badge.style.background="#7f1d1d"; })
      .finally(() => { busy=false; });
  }
  readAndSend();
  window.__KRESTIVA_BOATERS_AI_TIMER__ = setInterval(readAndSend,30000);
  let observerTimer = null;
  new MutationObserver(() => {
    clearTimeout(observerTimer);
    observerTimer = setTimeout(readAndSend,1200);
  }).observe(document.documentElement,{childList:true,subtree:true,characterData:true});
})();


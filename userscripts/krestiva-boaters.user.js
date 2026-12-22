// ==UserScript==
// @name         KRESTIVA AI - BOATERS Auto Sync
// @namespace    https://krestiva-ai-staging.onrender.com/
// @updateURL    https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/staging/krestiva-integrated-ui/userscripts/krestiva-boaters.user.js?v=11018
// @downloadURL  https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/staging/krestiva-integrated-ui/userscripts/krestiva-boaters.user.js?v=11018
// @version      1.10.18
// @description  BOATERSのオッズ・連対率・確定着順をKRESTIVA AIへ送信（ブックマークレット不要）
// @match        https://boaters-boatrace.com/race/*/*/*R*
// @match        https://www.boaters-boatrace.com/race/*/*/*R*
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
      oddsScript.src = 'https://krestiva-ai-staging.onrender.com/static/odds-bookmarklet.js?v=62';
      oddsScript.onload = function() { console.info('[KRESTIVA] BOATERS odds auto-sync v62 loaded'); };
      oddsScript.onerror = function() {
        window.__KRESTIVA_ODDS_MODULE_STARTED__ = false;
        var errorBadge = document.getElementById('krestiva-closing-reload-status');
        if (errorBadge) errorBadge.textContent = 'KRESTIVA AI：オッズ自動送信モジュールを読み込めません。通信状態を確認してください。';
      };
      oddsScript.async = true;
      (document.head || document.documentElement).appendChild(oddsScript);
    }
    function hasTrifectaMode() {
      return new URLSearchParams(location.search).get('odds-content') === '3rentan';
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

  // Metrics only: do not read or submit AI展開予想 events.
  if (!raceMatch) return;
  var venueMap = {kiryu:1,toda:2,edogawa:3,heiwajima:4,tamagawa:5,hamanako:6,gamagori:7,tokoname:8,tsu:9,mikuni:10,biwako:11,suminoe:12,amagasaki:13,naruto:14,marugame:15,kojima:16,miyajima:17,tokuyama:18,shimonoseki:19,wakamatsu:20,ashiya:21,fukuoka:22,karatsu:23,omura:24};
  var venue = venueMap[raceMatch[1]];
  var date = raceMatch[2] + raceMatch[3] + raceMatch[4];
  var raceNo = Number(raceMatch[5]);
  if (!venue) return;

  function readMetrics() {
    var tables = Array.prototype.slice.call(document.querySelectorAll('table,[role="table"]'));
    var output = [], period = '期間未判定';
    var periodLabels = ['直近10走','直近6ヶ月','当地','今期','SG/G1〜3','全国'];
    var periodButtons = Array.prototype.slice.call(document.querySelectorAll('button,[role="tab"],[role="button"]'));
    var active = periodButtons.find(function(el) {
      var label = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      if (!periodLabels.some(function(x) { return label.indexOf(x) >= 0; })) return false;
      var cls = String(el.className || '');
      if (el.getAttribute('aria-pressed') === 'true' || el.getAttribute('aria-selected') === 'true' ||
          /(^|\s)(active|selected)(\s|$)/i.test(cls)) return true;
      try {
        var st = window.getComputedStyle(el);
        var bg = st.backgroundColor.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
        if (bg) {
          var brightness = (Number(bg[1]) * 299 + Number(bg[2]) * 587 + Number(bg[3]) * 114) / 1000;
          return brightness < 125;
        }
      } catch (_) {}
      return false;
    });
    if (active) {
      var activeLabel = (active.innerText || active.textContent || '').replace(/\s+/g, ' ').trim();
      period = periodLabels.find(function(x) { return activeLabel.indexOf(x) >= 0; }) || activeLabel.slice(0, 30);
    }
    function norm(v) { return String(v || '').replace(/[\s　]/g, '').replace(/[％]/g, '%').replace(/[Ａ-Ｚａ-ｚ０-９]/g, function(ch) { return String.fromCharCode(ch.charCodeAt(0) - 0xFEE0); }); }
    function key(label) {
      var x = norm(label);
      if (/^(?:全国|当地|モーター|ボート)?3連対率/.test(x) || /^3連率/.test(x)) return 'top3';
      if (/^(?:全国|当地)?1着率/.test(x)) return 'first';
      if (/^(?:全国|当地)?2着率/.test(x)) return 'second';
      if (/^(?:全国|当地)?3着率/.test(x)) return 'third';
      return null;
    }
    tables.forEach(function(table) {
      var rows = Array.prototype.slice.call(table.querySelectorAll('tr,[role="row"]'));
      var header = -1, columns = {};
      rows.forEach(function(row, index) {
        var cells = Array.prototype.slice.call(row.querySelectorAll('th,td,[role="columnheader"],[role="cell"]'));
        var found = {};
        cells.forEach(function(cell, col) { var k = key(cell.textContent || cell.innerText || ''); if (k) found[k] = col; });
        if (Object.keys(found).length) { header = index; columns = found; }
      });
      if (header < 0) return;
      rows.slice(header + 1).forEach(function(row) {
        var cells = Array.prototype.slice.call(row.querySelectorAll('td,th,[role="cell"],[role="gridcell"]'));
        var boat = null;
        for (var i = 0; i < Math.min(3, cells.length); i++) {
          var m = norm(cells[i].innerText || cells[i].textContent || '').match(/^([1-6])(?:号艇)?$/);
          if (m) { boat = Number(m[1]); break; }
        }
        if (!boat) return;
        var item = {boat: boat};
        Object.keys(columns).forEach(function(k) {
          var cell = cells[columns[k]];
          if (!cell) return;
          var m = norm(cell.textContent || cell.innerText || '').replace(/,/g, '').match(/(\d+(?:\.\d+)?)%?/);
          if (m && Number(m[1]) >= 0 && Number(m[1]) <= 100) item[k] = Number(m[1]);
        });
        if (Object.keys(item).length > 1) output.push(item);
      });
    });
    // BOATERS may render this statistics grid with divs instead of table/tr elements.
    // Fallback: read compact visible row containers containing boat number and percentage cells.
    if (output.length < 6) {
      var rowNodes = Array.prototype.slice.call(document.querySelectorAll('tr,[role="row"],li,section,article,div'));
      var candidates = [];
      rowNodes.forEach(function(node) {
        var rawText = (node.innerText || node.textContent || '').replace(/\s+/g, ' ').trim();
        if (!rawText || rawText.length > 260 || !/^([1-6])\s+/.test(rawText)) return;
        var nums = Array.from(rawText.matchAll(/(\d+(?:\.\d+)?)\s*%/g)).map(function(m) { return Number(m[1]); });
        if (nums.length < 4) return;
        var boat = Number(rawText.match(/^([1-6])\s+/)[1]);
        candidates.push({boat:boat, nums:nums, node:node});
      });
      // Prefer the most compact matching row for each boat to avoid parent/container duplicates.
      var best = {};
      candidates.forEach(function(c) {
        if (!best[c.boat] || c.node.querySelectorAll('*').length < best[c.boat].node.querySelectorAll('*').length) best[c.boat] = c;
      });
      Object.keys(best).forEach(function(key) {
        var c = best[key], item = {boat:c.boat};
        // Column order on BOATERS: AI3連対率, 3連対率, 1着率, 2着率, 3着率.
        ['ai_top3','top3','first','second','third'].forEach(function(field,index) {
          if (c.nums[index] !== undefined && c.nums[index] >= 0 && c.nums[index] <= 100) item[field] = c.nums[index];
        });
        // BOATERS exposes 1着率 and 2着率 separately; derive top2 only when both exist.
        if (typeof item.first === 'number' && typeof item.second === 'number') {
          item.top2 = Math.round((item.first + item.second) * 10) / 10;
          if (item.top2 > 100) delete item.top2;
        }
        if (Object.keys(item).length > 1) output.push(item);
      });
    }
    // Final fallback: parse the visible BOATERS statistics section as rendered text.
    // This handles layouts where the six lane rows are CSS grid/flex divs, not table rows.
    if (output.length < 6) {
      var bodyText = (document.body && (document.body.innerText || document.body.textContent)) || '';
      bodyText = bodyText.replace(/\r/g, '');
      var sectionStart = bodyText.indexOf('AI3連対率・枠別勝率');
      if (sectionStart >= 0) {
        var section = bodyText.slice(sectionStart);
        var sectionEnd = section.indexOf('AI3連対率の着順別表示');
        if (sectionEnd >= 0) section = section.slice(0, sectionEnd);
        var lines = section.split(/\n+/).map(function(x) { return x.trim(); }).filter(Boolean);
        var activeBoat = 0, lineData = {};
        lines.forEach(function(line) {
          if (/^[1-6]$/.test(line)) {
            var n = Number(line);
            // Only begin a row when a racer name follows, avoiding headings/buttons.
            activeBoat = n;
            if (!lineData[n]) lineData[n] = [];
            return;
          }
          if (!activeBoat) return;
          var vals = Array.from(line.matchAll(/(\d+(?:\.\d+)?)\s*%/g)).map(function(m) { return Number(m[1]); });
          if (vals.length) lineData[activeBoat] = lineData[activeBoat].concat(vals);
          // Rows are sequential; a new boat number resets the current target.
          if (lineData[activeBoat].length >= 5) activeBoat = 0;
        });
        [1,2,3,4,5,6].forEach(function(boat) {
          var vals = lineData[boat] || [];
          if (vals.length >= 5) {
            var top2 = vals[2] + vals[3];
            var metric = {boat:boat, ai_top3:vals[0], top3:vals[1], first:vals[2], second:vals[3], third:vals[4]};
            if (top2 >= 0 && top2 <= 100) metric.top2 = Math.round(top2 * 10) / 10;
            output.push(metric);
          }
        });
      }
    }
    var byBoat = {};
    output.forEach(function(item) {
      if (!byBoat[item.boat]) byBoat[item.boat] = item;
      else Object.keys(item).forEach(function(k) { if (k !== 'boat') byBoat[item.boat][k] = item[k]; });
    });
    var boats = [1,2,3,4,5,6].filter(function(b) { return !!byBoat[b]; }).map(function(b) {
      var item = byBoat[b];
      // Normalize 2連対率 for table-based and div-based BOATERS layouts.
      if (typeof item.top2 !== 'number' && typeof item.first === 'number' && typeof item.second === 'number') {
        var combined = Math.round((item.first + item.second) * 10) / 10;
        if (combined >= 0 && combined <= 100) item.top2 = combined;
      }
      return item;
    });
    return {period: period, boats: boats};
  }

  var last = '', busy = false, badge = document.getElementById('krestiva-metrics-userscript');
  if (!badge) {
    badge = document.createElement('div');
    badge.id = 'krestiva-metrics-userscript';
    badge.style.cssText = 'position:fixed;z-index:2147483647;top:10px;left:10px;right:10px;padding:10px 12px;border-radius:10px;background:#123b66;color:#fff;font:600 13px -apple-system,sans-serif;box-shadow:0 3px 14px #0005';
    (document.body || document.documentElement).appendChild(badge);
  }
  var refreshButton = document.getElementById('krestiva-metrics-refresh');
  if (!refreshButton) {
    refreshButton = document.createElement('button');
    refreshButton.id = 'krestiva-metrics-refresh';
    refreshButton.type = 'button';
    refreshButton.textContent = '連対率を手動更新';
    refreshButton.style.cssText = 'position:fixed;z-index:2147483647;top:54px;right:10px;padding:7px 11px;border:0;border-radius:8px;background:#fff;color:#123b66;font:600 12px -apple-system,sans-serif;box-shadow:0 2px 9px #0004';
    (document.body || document.documentElement).appendChild(refreshButton);
  }

  function poll() {
    if (busy) return;
    var metrics = readMetrics();
    if (metrics.boats.length !== 6) {
      badge.textContent = 'KRESTIVA AI：連対率取得待ち（' + metrics.boats.length + '/6艇）';
      return;
    }
    var incomplete = metrics.boats.filter(function(item) {
      return !['ai_top3','top3','first','second','third'].some(function(k) {
        return typeof item[k] === 'number' && isFinite(item[k]) && item[k] >= 0 && item[k] <= 100;
      });
    });
    if (incomplete.length) {
      badge.textContent = 'KRESTIVA AI：連対率データ不足（' + incomplete.map(function(x){return x.boat;}).join(',') + '号艇）';
      return;
    }
    var signature = JSON.stringify(metrics);
    if (signature === last) { badge.textContent = 'KRESTIVA AI：連対率 ' + metrics.boats.length + '/6艇・変更なし'; return; }
    busy = true;
    badge.textContent = 'KRESTIVA AI：連対率を送信中…';
    fetch('https://krestiva-ai-staging.onrender.com/api/boaters-ai/safari-import', {
      method: 'POST', mode: 'cors', headers: {'Content-Type':'text/plain;charset=UTF-8'},
      body: JSON.stringify({date:date, venue:venue, race_no:raceNo, events:[], metrics:metrics, source_url:location.href})
    }).then(function(res) {
      return res.json().then(function(body) { if (!res.ok) throw new Error(body.detail || ('HTTP ' + res.status)); return body; });
    }).then(function(body) {
      if (!body.accepted) throw new Error('サーバー未受理');
      last = signature;
      badge.textContent = '✓ KRESTIVA AI：連対率 ' + metrics.boats.length + '/6艇を保存' + (body.persisted ? '・DB保存済み' : '・DB保存未確認');
    }).catch(function(err) {
      badge.textContent = 'KRESTIVA AI：連対率送信エラー ' + err.message;
    }).finally(function() { busy = false; });
  }
  refreshButton.addEventListener('click', function() { last = ''; poll(); });
  // The combined autosave userscript already sends both AI expansion and metrics.
  // Wait briefly for it to initialize so this legacy metrics-only script does not
  // issue a duplicate request or show a second "sending" banner.
  window.setTimeout(function() {
    if (window.__KRESTIVA_BOATERS_AI_USERSCRIPT__) {
      badge.textContent = 'KRESTIVA AI：統合Userscriptが連対率・展開データを送信します';
      refreshButton.style.display = 'none';
      return;
    }
    poll();
    window.__KRESTIVA_METRICS_TIMER__ = setInterval(poll, 30000);
  }, 1200);
})();

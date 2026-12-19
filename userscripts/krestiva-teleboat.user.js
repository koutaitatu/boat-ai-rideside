// ==UserScript==
// @name         KRESTIVA AI - テレボート入力補助
// @namespace    https://boat-ai-rideside.onrender.com/
// @version      0.6.6
// @description  KRESTIVA AIの3連単買い目をテレボート入力欄へ1点ずつセットする補助ツール。ベットリスト追加・投票確定は手動。
// @match        https://spweb.brtb.jp/*
// @updateURL    https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/main/userscripts/krestiva-teleboat.user.js
// @downloadURL  https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/main/userscripts/krestiva-teleboat.user.js
// @run-at       document-idle
// @grant        none
// ==/UserScript==

(() => {
  'use strict';
  if (window.__krestivaTeleboatHelperLoaded) return;
  window.__krestivaTeleboatHelperLoaded = true;

  const state = { tickets: [], index: 0, awaitingManualAdd: false, running: false };
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const visible = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  const norm = (s) => String(s || '').replace(/[\s　]+/g, '').trim();

  const panel = document.createElement('section');
  panel.id = 'krestiva-teleboat-helper';
  panel.innerHTML = `
    <header><strong>KRESTIVA AI ⇄ テレボート <span id="kt-version" style="display:inline-block;margin-left:5px;padding:2px 6px;border-radius:6px;background:#e8eef8;color:#17417e;font-size:11px;font-weight:700">v0.6.6</span></strong><button type="button" id="kt-close" aria-label="閉じる">×</button></header>
    <p class="kt-note">買い目を貼り付け、艇番はテレボート画面で手動選択。金額のみ確認してセットします。追加・投票は手動です。</p>
    <textarea id="kt-input" rows="5" placeholder="1-2-3,100\n1-3-2,200\n4-5-6,100"></textarea>
    <div class="kt-actions"><button type="button" id="kt-load">買い目を読み込む</button><button type="button" id="kt-start">自動入力開始</button></div><button type="button" id="kt-stop" style="width:100%;margin-top:7px;background:#b42318">自動入力を停止</button><button type="button" id="kt-delete-all" style="width:100%;margin-top:7px;background:#b42318">メモを全削除</button>
    <div id="kt-status" role="status">形式：1-2-3,100（1着-2着-3着,金額）</div>
    <button type="button" id="kt-diagnose" style="width:100%;margin-top:7px;background:#475467">選択欄を診断（操作しません）</button><button type="button" id="kt-list-diagnose" style="width:100%;margin-top:7px;background:#475467">既存ベットリストを診断（操作しません）</button>
    <textarea id="kt-debug" rows="12" readonly placeholder="診断結果がここに表示されます" style="display:none;width:100%;box-sizing:border-box;font-size:13px;line-height:1.45;white-space:pre-wrap;overflow-wrap:anywhere;max-height:360px"></textarea>
    <button type="button" id="kt-copy-debug" style="display:none;width:100%;margin-top:7px;background:#16804a">診断結果をコピー</button>
    <div id="kt-progress"></div>
  `;
  document.documentElement.appendChild(panel);

  // Keep a small launcher on the page so closing the panel never requires a Safari refresh.
  const launcher = document.createElement('button');
  launcher.id = 'kt-reopen';
  launcher.type = 'button';
  launcher.textContent = 'KRESTIVA AI';
  launcher.setAttribute('aria-label', 'KRESTIVA AIパネルを開く');
  launcher.style.cssText = 'display:none;position:fixed;z-index:2147483647;right:12px;bottom:90px;padding:12px 15px;border:0;border-radius:999px;background:#175cd3;color:#fff;font:700 14px -apple-system,BlinkMacSystemFont,sans-serif;box-shadow:0 3px 12px #0005;';
  document.documentElement.appendChild(launcher);
  launcher.addEventListener('click', () => { panel.style.display = 'block'; launcher.style.display = 'none'; });

  const style = document.createElement('style');
  style.textContent = `
    #krestiva-teleboat-helper{position:fixed;z-index:2147483646;top:8px;right:8px;width:min(340px,calc(100vw - 16px));box-sizing:border-box;background:#fff;color:#172033;border:2px solid #175cd3;border-radius:13px;box-shadow:0 5px 24px #0004;padding:10px;font:14px/1.45 -apple-system,BlinkMacSystemFont,sans-serif}
    #krestiva-teleboat-helper *{box-sizing:border-box}
    #krestiva-teleboat-helper header{display:flex;justify-content:space-between;align-items:center;gap:8px;color:#17417e}
    #krestiva-teleboat-helper header strong{font-size:14px}
    #krestiva-teleboat-helper button{border:0;border-radius:8px;padding:9px 10px;background:#175cd3;color:#fff;font-weight:700;font-size:13px}
    #krestiva-teleboat-helper #kt-close{background:#e8eef8;color:#17417e;font-size:20px;padding:2px 9px}
    #krestiva-teleboat-helper textarea{display:block;width:100%;margin:8px 0;padding:9px;border:1px solid #b9c8dc;border-radius:8px;font:13px/1.4 ui-monospace,monospace;resize:vertical}
    #krestiva-teleboat-helper .kt-actions{display:grid;grid-template-columns:1fr 1fr;gap:7px}
    #krestiva-teleboat-helper .kt-note{margin:7px 0;color:#526078;font-size:12px}
    #krestiva-teleboat-helper #kt-status{margin-top:8px;padding:8px;background:#f1f5fb;border-radius:7px;font-size:12px;overflow-wrap:anywhere}
    #krestiva-teleboat-helper #kt-progress{margin-top:6px;font-size:12px;color:#344054}
  `;
  document.documentElement.appendChild(style);

  const status = (message, error = false) => {
    const el = $('#kt-status');
    el.textContent = message;
    el.style.background = error ? '#fff0ef' : '#f1f5fb';
    el.style.color = error ? '#a12b20' : '#344054';
  };
  const renderProgress = () => {
    $('#kt-progress').textContent = state.tickets.length
      ? `読み込み：${state.tickets.length}点 ／ 対象：${Math.min(state.index + 1, state.tickets.length)}点目${state.awaitingManualAdd ? '（ベットリスト追加の確認待ち）' : ''}`
      : '買い目はまだ読み込まれていません。';
    $('#kt-start').disabled = state.running || !state.tickets.length || state.index >= state.tickets.length;
    $('#kt-stop').disabled = !state.running;
  };

  function pageSafetyError() {
    const body = norm(document.body?.innerText || '');
    if (/処理異常|再度ログイン|ログイン画面|セッション.*切れ|エラーが発生/.test(body)) {
      return 'テレボートのエラー／ログイン画面を検知しました。自動操作を停止しました。再ログイン後にページを開き直してください。';
    }
    if (!body.includes('3連単') || !body.includes('購入金額')) {
      return '3連単の通常投票画面ではないため操作を停止しました。';
    }
    return '';
  }

  const BET_CACHE_KEY = 'krestiva_teleboat_bet_cache_v1';
  const VENUES = '桐生|戸田|江戸川|平和島|多摩川|浜名湖|蒲郡|常滑|津|三国|びわこ|住之江|尼崎|鳴門|丸亀|児島|宮島|徳山|下関|若松|芦屋|福岡|唐津|大村';

  function extractRaceKey(text) {
    const compact = norm(text);
    const match = compact.match(new RegExp('(' + VENUES + ')\\d{1,2}R'));
    return match ? match[0] : '';
  }
  function readBetCache() {
    try {
      const value = JSON.parse(localStorage.getItem(BET_CACHE_KEY) || '{}');
      return value && typeof value === 'object' ? value : {};
    } catch (error) { return {}; }
  }
  function writeBetCache(cache) {
    try { localStorage.setItem(BET_CACHE_KEY, JSON.stringify(cache)); return true; }
    catch (error) { return false; }
  }
  function captureVisibleBetList() {
    const rows = Array.from(document.querySelectorAll('tbody.table-group'));
    const pageText = norm(document.body?.innerText || document.body?.textContent || '');
    const isBetListPage = /投票はまだ完了していません/.test(pageText) &&
      /購入金額/.test(pageText) && /全削除/.test(pageText);
    if (!isBetListPage) return false;
    const cache = readBetCache();
    // Rebuild the cache from the current visible bet-list snapshot.
    // Appending to an old cache leaves removed tickets marked as duplicates,
    // which can incorrectly reduce a newly pasted batch to only a few points.
    const raceKeys = new Set();
    const raceRe = new RegExp('(' + VENUES + ')\\d{1,2}R', 'g');
    let pageRace;
    while ((pageRace = raceRe.exec(pageText)) !== null) raceKeys.add(pageRace[0]);
    let raceKey = '';
    for (const row of rows) {
      const rowText = String(row.innerText || row.textContent || '');
      const rowRace = extractRaceKey(rowText);
      if (rowRace) { raceKeys.add(rowRace); raceKey = rowRace; }
    }
    if (!raceKeys.size) return false;
    // Replace, rather than append, each race's registered tickets.
    for (const key of raceKeys) {
      cache[key] = [];
      cache[key + '__synced'] = true;
    }
    const singleRace = raceKeys.size === 1 ? Array.from(raceKeys)[0] : '';
    raceKey = '';
    for (const row of rows) {
      const rowText = String(row.innerText || row.textContent || '');
      const rowRace = extractRaceKey(rowText) || singleRace || raceKey;
      if (rowRace) raceKey = rowRace;
      const match = norm(rowText).match(/3連単([1-6])-([1-6])-([1-6])/);
      if (!match || !rowRace || !raceKeys.has(rowRace)) continue;
      const combo = match[1] + '-' + match[2] + '-' + match[3];
      if (!cache[rowRace].includes(combo)) cache[rowRace].push(combo);
    }
    cache.updatedAt = new Date().toISOString();
    return writeBetCache(cache);
  }
  function readExistingBetCombos() {
    // On the bet-list page, capture all registered combinations by race.
    captureVisibleBetList();

    // On the normal trifecta-entry page, use the previously captured cache.
    const currentRace = extractRaceKey(document.body?.innerText || document.body?.textContent || '');
    if (!currentRace) {
      throw new Error('現在の場・レースを特定できません。重複防止のため停止しました。');
    }
    const cache = readBetCache();
    // Initialize an empty race-specific cache on first use so the user
    // can work directly from the trifecta-entry screen without opening
    // the bet-list page. Tickets added by this helper are recorded below.
    // Note: tickets entered manually outside this helper cannot be detected
    // unless the bet list is opened and synchronized.
    if (!Array.isArray(cache[currentRace])) {
      cache[currentRace] = [];
      cache[currentRace + '__synced'] = true;
      cache.updatedAt = new Date().toISOString();
      if (!writeBetCache(cache)) {
        throw new Error('買い目の重複チェック情報を保存できません。安全のため停止しました。');
      }
    }
    return new Set(cache[currentRace]);
  }
  function findExistingDuplicates(tickets) {
    const existing = readExistingBetCombos();
    return tickets.filter(ticket => existing.has(ticket.lanes.join('-')));
  }
  function assertNoExistingDuplicates(tickets) {
    const duplicates = findExistingDuplicates(tickets);
    if (duplicates.length) {
      const combos = duplicates.map(ticket => ticket.lanes.join('-')).join(', ');
      throw new Error('既に追加済みの買い目「' + combos + '」を検出しました。重複入力を防ぐため、この買い目だけスキップしてください。');
    }
  }

  async function deleteAllBetList() {
    if (state.running) {
      status('自動入力中は全削除できません。先に自動入力を停止してください。', true);
      return;
    }
    const pageText = norm(document.body?.innerText || document.body?.textContent || '');
    const isBetListPage = /投票はまだ完了していません/.test(pageText) &&
      /購入金額/.test(pageText) && /全削除/.test(pageText);
    if (!isBetListPage) {
      status('テレボートの未確定ベットリスト画面でのみ使用できます。投票画面では実行しません。', true);
      return;
    }
    const nativeButton = $$('button,a,input[type="button"],input[type="submit"],[role="button"]')
      .filter(visible)
      .find(el => norm(el.innerText || el.value || el.textContent || '').includes('全削除'));
    if (!nativeButton) {
      status('テレボート画面の「全削除」ボタンを特定できません。画面は変更していません。', true);
      return;
    }
    const raceKeys = new Set();
    const raceRe = new RegExp('(' + VENUES + ')\\d{1,2}R', 'g');
    let raceMatch;
    while ((raceMatch = raceRe.exec(pageText)) !== null) raceKeys.add(raceMatch[0]);
    if (!raceKeys.size) {
      status('開催場・レースを特定できないため削除を中止しました。', true);
      return;
    }
    const ticketCount = $$('tbody.table-group').reduce((sum, row) => {
      const t = norm(row.innerText || row.textContent || '');
      return sum + (/3連単[1-6][1-6][1-6]/.test(t) ? 1 : 0);
    }, 0);
    if (!window.confirm('テレボートの未確定ベットリストを全削除します。\n対象買い目：約' + ticketCount +
      '点／対象レース：' + Array.from(raceKeys).join('、') +
      '\n\n投票確定・購入履歴・KRESTIVA AIの予想や成績データは削除しません。実行しますか？')) {
      status('全削除をキャンセルしました。');
      return;
    }
    try {
      nativeButton.click();
      status('テレボートの全削除を実行しました。リストが空になったことを確認しています…');
      const deadline = Date.now() + 8000;
      let cleared = false;
      while (Date.now() < deadline) {
        await sleep(250);
        const remaining = $$('tbody.table-group').some(row =>
          /3連単[1-6][1-6][1-6]/.test(norm(row.innerText || row.textContent || ''))
        );
        if (!remaining) { cleared = true; break; }
      }
      if (!cleared) {
        status('削除操作後も買い目が残っている可能性があります。キャッシュは消していません。テレボート画面を確認してください。', true);
        return;
      }
      const cache = readBetCache();
      raceKeys.forEach(key => {
        cache[key] = [];
        cache[key + '__synced'] = true;
      });
      cache.updatedAt = new Date().toISOString();
      if (!writeBetCache(cache)) {
        status('ベットリストは空になりましたが、重複防止キャッシュを更新できませんでした。ページを再読み込みする前に画面を確認してください。', true);
        return;
      }
      state.tickets = [];
      state.index = 0;
      state.awaitingManualAdd = false;
      renderProgress();
      status('全削除を確認しました。未確定ベットリスト ' + ticketCount + '点を削除し、対象レースの重複防止キャッシュも更新しました。');
    } catch (error) {
      status('全削除を確認できませんでした：' + (error?.message || String(error)), true);
    }
  }

  function parseTickets(raw) {
    const rows = raw.split(/\n|;/).map(x => x.trim()).filter(Boolean);
    const parsed = [];
    const seenTickets = new Set();
    for (const row of rows) {
      const m = row.match(/^([1-6])\s*[-－ー]\s*([1-6])\s*[-－ー]\s*([1-6])\s*[,，;:\s]\s*(\d{1,7})\s*(?:円)?$/);
      if (!m) throw new Error(`形式を確認してください：「${row}」`);
      const [a,b,c] = m.slice(1,4).map(Number);
      const amount = Number(m[4]);
      if (new Set([a,b,c]).size !== 3) throw new Error(`同じ艇番が重複しています：「${row}」`);
      const combo = a + '-' + b + '-' + c;
      if (seenTickets.has(combo)) throw new Error(`同じ買い目が複数あります：「${combo}」。重複を削除してから読み込んでください。`);
      seenTickets.add(combo);
      if (amount < 100 || amount > 9999900 || amount % 100 !== 0) throw new Error(`金額は100円～9,999,900円の100円単位で入力してください：「${row}」`);
      parsed.push({ lanes:[a,b,c], amount, raw:row });
    }
    if (!parsed.length) throw new Error('買い目がありません。');
    const duplicates = findExistingDuplicates(parsed);
    const duplicateSet = new Set(duplicates.map(ticket => ticket.lanes.join('-')));
    const fresh = parsed.filter(ticket => !duplicateSet.has(ticket.lanes.join('-')));
    state.skippedDuplicates = duplicates.map(ticket => ticket.lanes.join('-'));
    if (!fresh.length) {
      throw new Error('入力した買い目はすべて追加済みです。重複分は追加しません。別の買い目を読み込んでください。');
    }
    return fresh;
  }

  function diagnoseExistingBetList() {
    const lines = ['既存ベットリスト診断（読み取りのみ・操作なし）'];
    const bodyText = norm(document.body?.innerText || '');
    const ticketRe = /([1-6])-([1-6])-([1-6])/g;
    const found = new Set();
    let match;
    while ((match = ticketRe.exec(bodyText)) !== null) found.add(match[0]);
    lines.push('画面本文で見つかった3連単形式=' + (Array.from(found).join(', ') || 'なし'));
    lines.push('ページ見出し=' + norm(document.title));
    const candidates = [];
    const elements = Array.from(document.querySelectorAll('body *')).filter(el => visible(el));
    for (const el of elements) {
      const t = norm(el.innerText || el.textContent || '');
      if (!t || t.length > 650 || !/3連単/.test(t) || !/[1-6]-[1-6]-[1-6]/.test(t)) continue;
      const combos = [];
      const comboRe = /([1-6]-[1-6]-[1-6])/g;
      let comboMatch;
      while ((comboMatch = comboRe.exec(t)) !== null) combos.push(comboMatch[1]);
      if (!combos.length) continue;
      const parent = el.parentElement;
      const parentText = norm(parent?.innerText || '');
      if (parentText.length > 900) continue;
      candidates.push({el, text:t, combos:Array.from(new Set(combos))});
    }
    // Prefer compact item containers; remove nested duplicates with identical ticket sets.
    const seen = new Set();
    let n = 0;
    for (const item of candidates) {
      const key = item.combos.join(',') + '|' + item.text.slice(0,180);
      if (seen.has(key)) continue;
      seen.add(key);
      const el = item.el;
      lines.push('候補' + (++n) + ': tag=' + el.tagName +
        ' class=' + String(el.className || '').slice(0,100) +
        ' combos=' + item.combos.join(',') +
        ' text=' + item.text.slice(0,220));
      if (n >= 12) break;
    }
    if (!n) lines.push('ベットリスト項目らしい表示要素を特定できません。ベットリスト画面で実行したか確認してください。');
    lines.push('※この診断は画面構造の確認用です。重複判定・入力・削除・投票操作はしていません。');
    const box=$('#kt-debug');
    box.style.display='block';
    $('#kt-copy-debug').style.display='block';
    box.value=lines.join('\\n').slice(0,9000);
    status('既存ベットリストの診断が完了しました。読み取りのみで、何も操作していません。');
    renderProgress();
  }

  function diagnoseSelectionTable() {
    const lines = [];
    const tables = $$('table');
    let visibleTableCount = 0;
    for (let ti = 0; ti < tables.length; ti++) {
      const table = tables[ti];
      if (!visible(table)) continue;
      visibleTableCount++;
    }
    lines.push('表示中table数=' + visibleTableCount);

    for (let ti = 0; ti < tables.length; ti++) {
      const table = tables[ti];
      if (!visible(table)) continue;
      const rows = $$('tr', table);
      let header = null;
      for (let ri = 0; ri < rows.length; ri++) {
        const rowText = norm(rows[ri].innerText || rows[ri].textContent);
        if (rowText.includes('1着') && rowText.includes('2着') && rowText.includes('3着')) {
          header = rows[ri];
          break;
        }
      }
      if (!header) continue;

      const headerCells = Array.from(header.cells || []);
      const labels = ['1着', '2着', '3着'];
      const indexes = [];
      for (let pi = 0; pi < labels.length; pi++) {
        let found = -1;
        for (let ci = 0; ci < headerCells.length; ci++) {
          if (norm(headerCells[ci].innerText || headerCells[ci].textContent).includes(labels[pi])) {
            found = ci;
            break;
          }
        }
        indexes.push(found);
      }
      lines.push('候補table#' + ti + ': rows=' + rows.length + ', headerCells=' + headerCells.length + ', indexes=' + indexes.join('/'));

      let first = null;
      for (let ri = 0; ri < rows.length; ri++) {
        const row = rows[ri];
        if (row === header || !row.cells || !row.cells.length) continue;
        if (norm(row.cells[0].innerText || row.cells[0].textContent).startsWith('1')) {
          first = row;
          break;
        }
      }
      if (first) {
        lines.push('1号艇行: cells=' + first.cells.length + ', row=' + norm(first.innerText || first.textContent).slice(0,100));
        for (let pos = 0; pos < indexes.length; pos++) {
          const cell = indexes[pos] >= 0 ? first.cells[indexes[pos]] : null;
          if (!cell) {
            lines.push((pos + 1) + '着: cellなし');
            continue;
          }
          lines.push((pos + 1) + '着cell: ' + String(cell.outerHTML || '').slice(0,350));
          const descendants = $$('*', cell);
          let shown = 0;
          for (let ei = -1; ei < descendants.length && shown < 10; ei++) {
            const el = ei < 0 ? cell : descendants[ei];
            if (!visible(el)) continue;
            let bg = '';
            try { bg = getComputedStyle(el).backgroundColor; } catch (error) {}
            lines.push(' el' + shown + ' ' + el.tagName + ' role=' + (el.getAttribute('role') || '') +
              ' aria=' + (el.getAttribute('aria-pressed') || '') +
              ' class=' + String(el.className || '').slice(0,55) +
              ' bg=' + bg + ' text=' + norm(el.innerText || el.value || el.textContent).slice(0,20));
            shown++;
          }
        }
      } else {
        lines.push('1号艇行なし');
      }
    }

    const addRelated = [];
    const allElements = $$('*');
    for (let i = 0; i < allElements.length; i++) {
      const el = allElements[i];
      if (!visible(el)) continue;
      const own = norm(el.innerText || el.textContent || el.value || '');
      if (own.includes('ベットリストに追加') || own.includes('入力を続ける')) addRelated.push(el);
    }

    lines.push('--- 選択状態・購入金額の確認（読み取りのみ）---');
    const names = ['bet1', 'bet2', 'bet3'];
    for (let ni = 0; ni < names.length; ni++) {
      const found = $$('input[type="checkbox"][name="' + names[ni] + '"]');
      let visibleCount = 0;
      let checkedCount = 0;
      const ids = [];
      for (let j = 0; j < found.length; j++) {
        const el = found[j];
        if (!visible(el)) continue;
        visibleCount++;
        if (el.checked) {
          checkedCount++;
          ids.push(el.id);
        }
      }
      lines.push(names[ni] + ': 表示=' + visibleCount + ' / checked=' + checkedCount + ' / IDs=' + ids.join(','));
    }

    const amountNow = findAmountInput();
    lines.push('購入金額input: ' + (amountNow ? '発見 value=' + JSON.stringify(amountNow.value) + ' type=' + amountNow.type + ' class=' + amountNow.className : '未発見'));
    const footerNow = $('.table-footer');
    lines.push('table-footer: ' + (footerNow ? '発見' : '未発見'));
    if (footerNow) {
      const footerButtons = $$('.btn', footerNow);
      for (let i = 0; i < footerButtons.length; i++) {
        const el = footerButtons[i];
        lines.push('footer button#' + i + ': class=' + el.className +
          ' disabled=' + !!el.disabled +
          ' text=' + norm(el.innerText || el.textContent) +
          ' html=' + String(el.outerHTML || '').slice(0,700));
      }
    }

    lines.push('--- ベットリスト追加ボタン診断（クリックなし）---');
    lines.push('関連表示要素数=' + addRelated.length);
    for (let i = 0; i < addRelated.length && i < 18; i++) {
      const el = addRelated[i];
      let bg = '';
      try { bg = getComputedStyle(el).backgroundColor; } catch (error) {}
      lines.push('候補' + i + ': tag=' + el.tagName +
        ' type=' + (el.getAttribute('type') || '') +
        ' role=' + (el.getAttribute('role') || '') +
        ' disabled=' + String(!!el.disabled) +
        ' aria-disabled=' + (el.getAttribute('aria-disabled') || '') +
        ' class=' + String(el.className || '').slice(0,80) +
        ' text=' + norm(el.innerText || el.textContent || el.value).slice(0,100) +
        ' bg=' + bg);
      lines.push(' html=' + String(el.outerHTML || '').slice(0,500));
    }
    if (!addRelated.length) lines.push('追加ボタンに関連する文字を持つ表示要素なし');

    const box = $('#kt-debug');
    box.style.display = 'block';
    $('#kt-copy-debug').style.display = 'block';
    box.value = lines.join('\\n').slice(0,9000) || '3連単の表を特定できませんでした。';
    status('診断のみ完了しました。入力・クリック・投票操作はしていません。');
    renderProgress();
  }
  function findRaceTable() {
    const tables = $$('table').filter(visible);
    for (const table of tables) {
      const rows = $$('tr', table);
      if (!rows.length) continue;
      const header = rows.find(row => {
        const t = norm(row.innerText);
        return t.includes('1着') && t.includes('2着') && t.includes('3着');
      });
      if (!header) continue;
      const cells = Array.from(header.cells || []);
      const indexes = ['1着','2着','3着'].map(label =>
        cells.findIndex(cell => norm(cell.innerText).includes(label))
      );
      if (indexes.every(i => i >= 0)) return { table, rows, indexes };
    }
    return null;
  }

  function findLaneControl(cell, lane) {
    if (!cell) return null;
    // Teleboat's actual controls are checkbox inputs (e.g. name=bet1, id=bet1-1).
    const checkbox = $$('input[type="checkbox"]', cell).find(el => visible(el));
    if (checkbox) return checkbox;
    const label = $$('label', cell).find(el => visible(el) && norm(el.innerText) === String(lane));
    return label || null;
  }

  function isSelectedControl(el, boundary) {
    if (!el) return false;
    if (el.matches && el.matches('input[type="checkbox"]')) return el.checked === true;
    const checkbox = el.querySelector && el.querySelector('input[type="checkbox"]');
    if (checkbox) return checkbox.checked === true;
    for (let node = el; node; node = node.parentElement) {
      if (node.matches && node.matches('input[type="checkbox"]') && node.checked) return true;
      if (visible(node)) {
        const aria = node.getAttribute('aria-pressed') || node.getAttribute('aria-selected') || node.getAttribute('data-selected');
        if (aria === 'true' || aria === '1') return true;
        const cls = typeof node.className === 'string' ? node.className : '';
        if (/(^|[\s_-])(selected|active|checked|on)([\s_-]|$)/i.test(cls)) return true;
      }
      if (node === boundary) break;
    }
    return false;
  }
  function setNativeValue(input, value) {
    const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    if (setter) setter.call(input, String(value)); else input.value = String(value);
    input.dispatchEvent(new Event('input', { bubbles:true }));
    input.dispatchEvent(new Event('change', { bubbles:true }));
  }

  function findAmountInput() {
    // Read-only lookup: never use querySelector's single-element result as an array.
    const footerField = $('.table-footer input[type="tel"].textbox');
    if (footerField && visible(footerField)) return footerField;
    const footerInputs = $$('.table-footer input[type="tel"]').filter(visible);
    if (footerInputs.length === 1) return footerInputs[0];
    const labels = $$('label').filter(visible);
    for (const label of labels) {
      if (!norm(label.innerText).includes('購入金額')) continue;
      const id = label.getAttribute('for');
      if (id) {
        const byId = document.getElementById(id);
        if (byId && visible(byId)) return byId;
      }
      const parent = label.parentElement;
      const nested = parent ? $$('input', parent).find(visible) : null;
      if (nested) return nested;
      const near = parent?.parentElement;
      const nearby = near ? $$('input', near).find(visible) : null;
      if (nearby) return nearby;
    }
    return $$('input').filter(visible).find(input => {
      const around = norm(input.parentElement?.parentElement?.innerText);
      return around.includes('購入金額');
    }) || null;
  }

  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  function laneInput(pos, lane) {
    const el = document.getElementById('bet' + pos + '-' + lane);
    return el && visible(el) && el.name === 'bet' + pos ? el : null;
  }
  function lanesClear() {
    for (let p=1;p<=3;p++) if ($$('input[type="checkbox"][name="bet'+p+'"]').some(x=>visible(x)&&x.checked)) return false;
    return true;
  }
  function addContinueButton() {
    const footer=$('.table-footer');
    if (!footer) return null;
    return $$('.btn.btn-break.btn-bold',footer).find(el =>
      !el.classList.contains('btn-inverse') &&
      norm(el.innerText||el.textContent).includes('ベットリストに追加') &&
      norm(el.innerText||el.textContent).includes('入力を続ける')
    ) || null;
  }
  async function waitReset(ms=9000) {
    const until=Date.now()+ms;
    while(Date.now()<until) {
      if(pageSafetyError()) return false;
      const amount=findAmountInput();
      if(lanesClear() && amount && !String(amount.value).trim()) return true;
      await sleep(200);
    }
    return false;
  }
  async function runAutomatic() {
    const err=pageSafetyError();
    if(err) return status(err,true);
    if(!state.tickets.length) return status('先に買い目を読み込んでください。',true);
    if(state.running) return;
    if(!lanesClear()) return status('艇番選択が残っています。画面を初期状態に戻してください。',true);
    const initial=findAmountInput();
    if(!initial || String(initial.value).trim()) return status('購入金額欄が空ではありません。画面を初期状態にしてください。',true);
    state.running=true; renderProgress();
    status('自動入力を開始しました。追加後の画面リセットを確認しながら進めます。');
    try {
      while(state.index<state.tickets.length && state.running) {
        const t=state.tickets[state.index];
        assertNoExistingDuplicates([t]);
        const safety=pageSafetyError();
        if(safety) throw new Error(safety);
        if(!lanesClear()) throw new Error('前の艇番選択が残っています。誤入力防止のため停止しました。');
        for(let p=1;p<=3;p++) {
          const input=laneInput(p,t.lanes[p-1]);
          if(!input) throw new Error(p+'着 '+t.lanes[p-1]+'号艇が見つかりません。');
          const label=document.querySelector('label[for="'+input.id+'"]');
          if(!label||!visible(label)) throw new Error(input.id+'のラベルがありません。');
          label.click(); await sleep(180);
          if(!input.checked) throw new Error(input.id+'の選択を確認できません。停止しました。');
        }
        const amount=findAmountInput();
        if(!amount) throw new Error('購入金額欄が見つかりません。');
        const value=String(t.amount/100);
        setNativeValue(amount,value); await sleep(250);
        const check=findAmountInput();
        if(!check||String(check.value).trim()!==value) throw new Error('金額反映を確認できません。追加せず停止しました。');
        // Re-read the live bet list immediately before adding each ticket.
        assertNoExistingDuplicates([t]);
        const add=addContinueButton();
        if(!add||add.classList.contains('is-disabled')||add.getAttribute('aria-disabled')==='true') throw new Error('「ベットリストに追加して入力を続ける」が有効ではありません。停止しました。');
        add.click();
        status((state.index+1)+'/'+state.tickets.length+'点目を追加操作。入力欄のリセットを確認中…');
        if(!await waitReset()) throw new Error('追加後の入力欄リセットを確認できません。重複防止のため停止しました。ベットリストを確認してください。');
        // Keep the local race-specific cache in sync after Teleboat confirms the form reset.
        const raceKey = extractRaceKey(document.body?.innerText || document.body?.textContent || '');
        if (raceKey) {
          const cache = readBetCache();
          if (!Array.isArray(cache[raceKey])) cache[raceKey] = [];
          const combo = t.lanes.join('-');
          if (!cache[raceKey].includes(combo)) cache[raceKey].push(combo);
          cache.updatedAt = new Date().toISOString();
          writeBetCache(cache);
        }
        state.index++; renderProgress();
        status(state.index+'点目まで追加完了。'+(state.index<state.tickets.length?'次の買い目へ進みます。':'全点の入力が完了しました。'));
        await sleep(450);
      }
    } catch(e) { status(String(e.message||e),true); }
    state.running=false; renderProgress();
    if(state.index>=state.tickets.length) status('全'+state.tickets.length+'点の自動入力が完了しました。ベットリストの点数・合計金額を確認してください。投票確定は手動です。');
  }

  $('#kt-load').addEventListener('click', () => {
    try {
      state.tickets = parseTickets($('#kt-input').value);
      state.index = 0;
      state.awaitingManualAdd = false;
      const skipped = state.skippedDuplicates || [];
      const inputCount = $('#kt-input').value.split(/\\n|;/).map(x => x.trim()).filter(Boolean).length;
      status(`入力 ${inputCount}点／読み込み ${state.tickets.length}点。${skipped.length ? ' 既存リストとの重複 ' + skipped.length + '点（' + skipped.join(', ') + '）を除外しました。' : ''}最初の1点から入力できます。`);
      renderProgress();
    } catch (error) {
      state.tickets = [];
      state.index = 0;
      state.awaitingManualAdd = false;
      renderProgress();
      status(error.message, true);
    }
  });
  $('#kt-start').addEventListener('click', () => { void runAutomatic(); });
  $('#kt-stop').addEventListener('click', () => { state.running=false; status('停止要求を受け付けました。'); renderProgress(); });
  $('#kt-delete-all').addEventListener('click', () => {
    if (state.running) {
      status('自動入力中はメモを削除できません。先に自動入力を停止してください。', true);
      return;
    }
    if (!window.confirm('このポップアップのメモ欄と読み込み済み買い目を全削除します。\\nテレボートの未確定ベットリストや購入履歴は削除しません。よろしいですか？')) {
      status('メモの削除をキャンセルしました。');
      return;
    }
    $('#kt-input').value = '';
    state.tickets = [];
    state.index = 0;
    state.awaitingManualAdd = false;
    state.skippedDuplicates = [];
    renderProgress();
    status('このポップアップのメモ欄と読み込み済み買い目を削除しました。テレボート側は変更していません。');
  });
  $('#kt-list-diagnose').addEventListener('click', () => { try { diagnoseExistingBetList(); } catch (error) { const box=$('#kt-debug'); box.style.display='block'; $('#kt-copy-debug').style.display='block'; box.value='診断エラー：'+String(error?.stack||error); status('診断でエラーが発生しました。',true); } });
  $('#kt-diagnose').addEventListener('click', () => {
    try { diagnoseSelectionTable(); }
    catch (error) {
      const box = $('#kt-debug');
      box.style.display = 'block';
      $('#kt-copy-debug').style.display = 'block';
      box.value = '診断処理エラー：' + String(error?.stack || error);
      status('診断処理でエラーが発生しました。結果欄を確認してください。', true);
    }
  });
  $('#kt-copy-debug').addEventListener('click', async () => {
    const box = $('#kt-debug');
    const value = box.value || '';
    if (!value.trim()) { status('コピーする診断結果がありません。先に診断してください。', true); return; }

    // Try the legacy iOS/Safari copy command synchronously during the tap.
    box.style.display = 'block';
    box.removeAttribute('readonly');
    box.focus();
    box.select();
    box.setSelectionRange(0, value.length);
    let legacyCopied = false;
    try { legacyCopied = document.execCommand('copy'); } catch (error) {}
    if (legacyCopied) {
      status('コピー処理が完了しました。メモに貼り付けて確認してください。');
      return;
    }

    // Clipboard API is available only in some Safari/userscript contexts.
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(value);
        status('クリップボードにコピーしました。メモに貼り付けて確認してください。');
        return;
      }
    } catch (error) {}

    // Last-resort manual route: leave all text selected for iOS native Copy menu.
    box.focus();
    box.select();
    box.setSelectionRange(0, value.length);
    status('自動コピーはSafariに拒否されました。青く選択された文字を長押しして「コピー」を押してください。', true);
  });

  $('#kt-close').addEventListener('click', () => { panel.style.display = 'none'; launcher.style.display = 'block'; });
  // Capture existing tickets automatically whenever the bet-list page is opened.
  captureVisibleBetList();
  const cacheObserver = new MutationObserver(() => {
    if (document.querySelector('tbody.table-group')) captureVisibleBetList();
  });
  cacheObserver.observe(document.documentElement, { childList:true, subtree:true });
  renderProgress();
})();

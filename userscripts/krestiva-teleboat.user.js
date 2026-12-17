// ==UserScript==
// @name         KRESTIVA AI - テレボート入力補助
// @namespace    https://boat-ai-rideside.onrender.com/
// @version      0.3.7
// @description  KRESTIVA AIの3連単買い目をテレボート入力欄へ1点ずつセットする補助ツール。ベットリスト追加・投票確定は手動。
// @match        https://spweb.brtb.jp/*
// @run-at       document-idle
// @grant        none
// ==/UserScript==

(() => {
  'use strict';
  if (window.__krestivaTeleboatHelperLoaded) return;
  window.__krestivaTeleboatHelperLoaded = true;

  const state = { tickets: [], index: 0, awaitingManualAdd: false };
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const visible = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  const norm = (s) => String(s || '').replace(/[\s　]+/g, '').trim();

  const panel = document.createElement('section');
  panel.id = 'krestiva-teleboat-helper';
  panel.innerHTML = `
    <header><strong>KRESTIVA AI ⇄ テレボート <span id="kt-version" style="display:inline-block;margin-left:5px;padding:2px 6px;border-radius:6px;background:#e8eef8;color:#17417e;font-size:11px;font-weight:700">v0.3.7</span></strong><button type="button" id="kt-close" aria-label="閉じる">×</button></header>
    <p class="kt-note">買い目を貼り付けて、1点ずつ入力欄へセットします。追加・投票は自分で確認して操作してください。</p>
    <textarea id="kt-input" rows="5" placeholder="1-2-3,100\n1-3-2,200\n4-5-6,100"></textarea>
    <div class="kt-actions"><button type="button" id="kt-load">買い目を読み込む</button><button type="button" id="kt-next">この1点をセット</button></div><button type="button" id="kt-confirm" style="width:100%;margin-top:7px;background:#16804a" disabled>追加ボタンが見つからない場合は手動確認</button>
    <div id="kt-status" role="status">形式：1-2-3,100（1着-2着-3着,金額）</div>
    <button type="button" id="kt-diagnose" style="width:100%;margin-top:7px;background:#475467">選択欄を診断（操作しません）</button>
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
    $('#kt-confirm').disabled = !state.awaitingManualAdd;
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

  function parseTickets(raw) {
    const rows = raw.split(/\n|;/).map(x => x.trim()).filter(Boolean);
    const parsed = [];
    for (const row of rows) {
      const m = row.match(/^([1-6])\s*[-－ー]\s*([1-6])\s*[-－ー]\s*([1-6])\s*[,，;:\s]\s*(\d{1,7})\s*(?:円)?$/);
      if (!m) throw new Error(`形式を確認してください：「${row}」`);
      const [a,b,c] = m.slice(1,4).map(Number);
      const amount = Number(m[4]);
      if (new Set([a,b,c]).size !== 3) throw new Error(`同じ艇番が重複しています：「${row}」`);
      if (amount < 100 || amount > 9999900 || amount % 100 !== 0) throw new Error(`金額は100円～9,999,900円の100円単位で入力してください：「${row}」`);
      parsed.push({ lanes:[a,b,c], amount, raw:row });
    }
    if (!parsed.length) throw new Error('買い目がありません。');
    return parsed;
  }

  function diagnoseSelectionTable() {
    const tables = $$('table').filter(visible);
    const lines = ['表示中table数=' + tables.length];
    tables.forEach((table, ti) => {
      const rows = $$('tr', table);
      const header = rows.find(row => { const t = norm(row.innerText); return t.includes('1着') && t.includes('2着') && t.includes('3着'); });
      if (!header) return;
      const cells = Array.from(header.cells || []);
      const indexes = ['1着','2着','3着'].map(label => cells.findIndex(cell => norm(cell.innerText).includes(label)));
      lines.push('候補table#' + ti + ': rows=' + rows.length + ', headerCells=' + cells.length + ', indexes=' + indexes.join('/'));
      const dataRows = rows.filter(row => row !== header && row.cells && row.cells.length);
      const first = dataRows.find(row => norm(row.cells[0] && row.cells[0].innerText).startsWith('1'));
      if (!first) { lines.push('1号艇行なし'); return; }
      lines.push('1号艇行: cells=' + first.cells.length + ', row=' + norm(first.innerText).slice(0,100));
      indexes.forEach((col, pos) => {
        const cell = first.cells[col];
        if (!cell) { lines.push((pos+1) + '着: cellなし'); return; }
        const elements = [cell].concat($$('*', cell)).filter(visible).slice(0,10);
        lines.push((pos+1) + '着cell: ' + cell.outerHTML.slice(0,350));
        elements.forEach((el, ei) => {
          const cs = getComputedStyle(el);
          lines.push(' el' + ei + ' ' + el.tagName + ' role=' + el.getAttribute('role') + ' aria=' + el.getAttribute('aria-pressed') + ' class=' + String(el.className || '').slice(0,55) + ' bg=' + cs.backgroundColor + ' text=' + norm(el.innerText || el.value).slice(0,20));
        });
      });
    });
    // Inspect Teleboat's real add-to-list controls without clicking anything.
    const addText = norm('ベットリストに追加して入力を続ける');
    const addRelated = $$('*').filter(visible).filter(el => {
      const own = norm(el.innerText || el.textContent || el.value || '');
      return own.includes('ベットリストに追加') || own.includes('入力を続ける');
    });
    lines.push('--- 選択状態・購入金額の確認（読み取りのみ）---');
    ['bet1','bet2','bet3'].forEach(name => {
      const checked = $$('input[type="checkbox"][name="' + name + '"]').filter(visible);
      lines.push(name + ': 表示=' + checked.length + ' / checked=' + checked.filter(el => el.checked).length +
        ' / IDs=' + checked.filter(el => el.checked).map(el => el.id).join(','));
    });
    const amountNow = findAmountInput();
    lines.push('購入金額input: ' + (amountNow ? '発見 value=' + JSON.stringify(amountNow.value) + ' type=' + amountNow.type + ' class=' + amountNow.className : '未発見'));
    const footerNow = $('.table-footer');
    lines.push('table-footer: ' + (footerNow ? '発見' : '未発見'));
    if (footerNow) {
      $$('.btn', footerNow).forEach((el, i) => {
        lines.push('footer button#' + i + ': class=' + el.className +
          ' disabled=' + !!el.disabled +
          ' text=' + norm(el.innerText) +
          ' html=' + el.outerHTML.slice(0,700));
      });
    }
    lines.push('--- ベットリスト追加ボタン診断（クリックなし）---');
    lines.push('関連表示要素数=' + addRelated.length);
    addRelated.slice(0,18).forEach((el, i) => {
      const cs = getComputedStyle(el);
      lines.push('候補' + i + ': tag=' + el.tagName +
        ' type=' + (el.getAttribute('type') || '') +
        ' role=' + (el.getAttribute('role') || '') +
        ' disabled=' + String(!!el.disabled) +
        ' aria-disabled=' + (el.getAttribute('aria-disabled') || '') +
        ' class=' + String(el.className || '').slice(0,80) +
        ' text=' + norm(el.innerText || el.textContent || el.value).slice(0,100) +
        ' bg=' + cs.backgroundColor);
      lines.push(' html=' + String(el.outerHTML || '').slice(0,500));
    });
    if (!addRelated.length) lines.push('追加ボタンに関連する文字を持つ表示要素なし');
    const box = $('#kt-debug');
    box.style.display = 'block';
    $('#kt-copy-debug').style.display = 'block';
    box.value = lines.join('\n').slice(0,9000) || '3連単の表を特定できませんでした。';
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

  async function setOneTicket() {
    const safetyError = pageSafetyError();
    if (safetyError) return status(safetyError, true);
    if (state.awaitingManualAdd) return status('前の1点を手動でベットリストに追加し、緑の確認ボタンを押してください。', true);
    if (!state.tickets.length) return status('先に買い目を読み込んでください。', true);
    if (state.index >= state.tickets.length) return status('全点の入力セットが終わりました。', true);
    const grid = findRaceTable();
    if (!grid) return status('3連単の選択表を特定できません。入力を中止しました。', true);

    const ticket = state.tickets[state.index];
    const headerRow = grid.rows.find(row => {
      const t = norm(row.innerText);
      return t.includes('1着') && t.includes('2着') && t.includes('3着');
    });
    const dataRows = grid.rows.filter(row => row !== headerRow && row.cells?.length);
    const selectedControls = [];

    for (let col = 0; col < 3; col++) {
      const lane = ticket.lanes[col];
      const row = dataRows.find(r => norm(r.cells[0]?.innerText).match(new RegExp('^' + lane + '(?:$|[^0-9])')));
      if (!row) return status(`${col+1}着の${lane}号艇行を特定できません。何も追加せず中止しました。`, true);
      // Use the exact checkbox identity observed in the live Teleboat DOM:
      // name=bet1 / id=bet1-1 for 1st place, then bet2/bet3 by column.
      const controlName = 'bet' + (col + 1);
      const controlId = controlName + '-' + lane;
      const control = document.querySelector('input[type="checkbox"][name="' + controlName + '"][id="' + controlId + '"]');
      if (!control) return status(`${col+1}着の${lane}号艇チェックボックス（${controlId}）を特定できません。中止しました。`, true);

      // Read the actual checkbox state; do not infer selection from background color.
      if (!control.checked) control.click();
      await new Promise(resolve => setTimeout(resolve, 250));
      if (!control.checked) {
        return status(`${col+1}着の${lane}号艇が未選択のままです。誤入力防止のため中止しました。`, true);
      }
      selectedControls.push(control);
    }

    const amountInput = findAmountInput();
    if (!amountInput) return status('購入金額欄を特定できません。艇番選択の確認までで停止しました。', true);
    const teleboatAmount = String(ticket.amount / 100);
    setNativeValue(amountInput, teleboatAmount);
    await new Promise(resolve => setTimeout(resolve, 120));
    if (String(amountInput.value).trim() !== teleboatAmount) {
      return status(`金額欄の値を確認できません（期待値：${teleboatAmount}）。追加せず中止してください。`, true);
    }

    // Add only to the Teleboat bet list. Never choose the separate button that proceeds to voting.
    const addLabel = norm('ベットリストに追加して入力を続ける');
    // Teleboat may render the add control as a button, anchor, role=button,
    // or a styled element handled by a delegated click listener.
    const addCandidates = $$('*')
      .filter(visible)
      .filter(el => {
        const label = norm(el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || el.getAttribute('title'));
        return label === addLabel;
      });
    const addButton = addCandidates.find(el =>
      !el.disabled &&
      el.getAttribute('aria-disabled') !== 'true' &&
      !/(^|\\s)(disabled|is-disabled)(\\s|$)/i.test(String(el.className || ''))
    ) || null;
    if (!addButton || addButton.disabled) {
      return status('買い目と金額はセットしましたが、「ベットリストに追加して入力を続ける」ボタンを特定できない／無効です。追加は実行していません。画面を確認してください。', true);
    }
    addButton.click();
    await new Promise(resolve => setTimeout(resolve, 900));
    const afterError = pageSafetyError();
    if (afterError) return status(afterError, true);

    state.index += 1;
    state.awaitingManualAdd = false;
    renderProgress();
    status(`${ticket.lanes.join('-')}・${ticket.amount.toLocaleString('ja-JP')}円について、ベットリスト追加ボタンを押しました。ベットリストの点数・金額を確認してください。${state.index >= state.tickets.length ? ' 全点の処理が終了しました。投票確定は手動です。' : ' 次の1点は「この1点をセット」を押してください。'}`);
  }

  $('#kt-load').addEventListener('click', () => {
    try {
      state.tickets = parseTickets($('#kt-input').value);
      state.index = 0;
      state.awaitingManualAdd = false;
      status(`${state.tickets.length}点を読み込みました。最初の1点から入力できます。`);
      renderProgress();
    } catch (error) {
      state.tickets = [];
      state.index = 0;
      state.awaitingManualAdd = false;
      renderProgress();
      status(error.message, true);
    }
  });
  $('#kt-next').addEventListener('click', () => { void setOneTicket(); });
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
  $('#kt-confirm').addEventListener('click', () => {
    if (!state.awaitingManualAdd) return;
    state.index += 1;
    state.awaitingManualAdd = false;
    renderProgress();
    status(state.index >= state.tickets.length
      ? '全点の入力が完了しました。ベットリストと合計金額を必ず確認してください。投票確定は手動です。'
      : '前の1点を追加済みとして進めました。次は青い「この1点をセット」を押してください。');
  });
  $('#kt-close').addEventListener('click', () => { panel.style.display = 'none'; launcher.style.display = 'block'; });
  renderProgress();
})();

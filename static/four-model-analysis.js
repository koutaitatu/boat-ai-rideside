/* KRESTIVA AI 4-model ROI panel — read-only, staging UI */
(function () {
  'use strict';
  const MODEL_ORDER = [
    ['new_ai_v2', '新AI v2'],
    ['legacy_ai', '従来AI'],
    ['rideside', 'RIDE SIDE'],
    ['krestiva_character', 'KRESTIVA AI']
  ];
  const yen = value => '¥' + Number(value || 0).toLocaleString('ja-JP');
  const pct = value => value == null ? '—' : Number(value).toFixed(1) + '%';
  const safe = value => String(value == null ? '—' : value).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  function mount() {
    const panel = document.querySelector('[data-panel="analysis"]');
    if (!panel || document.getElementById('fourModelRoiPanel')) return;
    const section = document.createElement('section');
    section.id = 'fourModelRoiPanel';
    section.className = 'analysis-chart-card';
    section.style.cssText = 'margin:16px 0;padding:14px;border:1px solid #527a99;border-radius:14px;background:#102b43;color:#f4f8ff';
    section.innerHTML = '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap"><div><h3 style="margin:0;color:#f4f8ff">4モデル買い目収支比較</h3><p style="margin:5px 0;color:#c6d8e8;font-size:12px">公式確定払戻を使った理論比較｜1レース5,000円・28点</p></div><button type="button" id="fourModelRoiRefresh" class="secondary">比較を更新</button></div><div id="fourModelRoiStatus" role="status" style="font-size:12px;color:#c6d8e8;margin:8px 0">更新ボタンで4モデルの共通レースを集計します。</div><div id="fourModelRoiCards" style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px"></div><p id="fourModelRoiNote" style="font-size:11px;line-height:1.6;color:#b9cde0;margin:10px 0 0">この値は保存済み独立予想・公式払戻による仮想シミュレーションです。実購入の回収率ではありません。</p>';
    panel.appendChild(section);
    section.addEventListener('click', async event => {
      if (!event.target.closest('#fourModelRoiRefresh')) return;
      const button = section.querySelector('#fourModelRoiRefresh');
      const status = section.querySelector('#fourModelRoiStatus');
      const cards = section.querySelector('#fourModelRoiCards');
      const note = section.querySelector('#fourModelRoiNote');
      if (button.disabled) return;
      button.disabled = true;
      button.textContent = '集計中…';
      status.textContent = '4モデル共通の確定レースと公式払戻を集計しています…';
      cards.innerHTML = '';
      try {
        const response = await fetch('/api/verification/four-model-duel', { cache: 'no-store' });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || ('HTTP ' + response.status));
        if (data.error) throw new Error(data.error);
        const comparison = data.four_model_comparison || {};
        const simulation = data.four_model_ticket_simulation || {};
        const comparisonN = Number(comparison.evaluated_races || 0);
        const simulationN = Number(simulation.evaluated_races || 0);
        const models = simulation.models || {};
        const ranking = comparison.models || {};
        cards.innerHTML = MODEL_ORDER.map(([key, label]) => {
          const s = models[key] || {};
          const r = ranking[key] || {};
          return '<article style="min-width:0;padding:11px;border:1px solid #466a87;border-radius:11px;background:#0b2135">' +
            '<strong style="display:block;font-size:14px;color:#f4f8ff;margin-bottom:8px">' + label + '</strong>' +
            '<div style="font-size:11px;color:#c6d8e8">1着率｜頭候補内</div>' +
            '<div style="font-size:15px;font-weight:800;color:#fff">' + pct(r.head_hit_rate) + '｜' + pct(r.winner_in_top3_rate) + '</div>' +
            '<div style="height:1px;background:#34536d;margin:8px 0"></div>' +
            '<div style="font-size:11px;color:#c6d8e8">仮想回収率</div><div style="font-size:23px;font-weight:900;color:#7dd3fc">' + pct(s.roi) + '</div>' +
            '<div style="font-size:12px;color:#f4f8ff">収支 ' + (Number(s.net || 0) >= 0 ? '+' : '−') + yen(Math.abs(Number(s.net || 0))) + '</div>' +
            '<div style="font-size:11px;color:#c6d8e8;margin-top:4px">的中 ' + Number(s.hits || 0) + '件｜トリガミ ' + Number(s.torigami || 0) + '件</div>' +
            '</article>';
        }).join('');
        status.textContent = '順位比較 ' + comparisonN + 'レース｜買い目・払戻比較 ' + simulationN + 'レース｜各モデル同じ対象レースで比較';
        note.textContent = '条件：' + Number(simulation.budget_per_race || 5000).toLocaleString('ja-JP') + '円／レース・' + Number(simulation.ticket_count || 28) + '点。対象外 ' + Number(simulation.excluded_missing_tickets_or_payout || 0) + 'レース。公式払戻による理論値であり、実購入の回収率・平均購入オッズではありません。';
      } catch (error) {
        status.textContent = '取得できません：' + (error && error.message ? error.message : String(error));
        note.textContent = '保存済みデータ・APIの状態を確認してください。';
      } finally {
        button.disabled = false;
        button.textContent = '比較を更新';
      }
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount, { once: true });
  else mount();
  document.addEventListener('click', event => {
    if (event.target.closest('[data-panel="analysis"]') || event.target.closest('[data-tab="analysis"]')) {
      if (!document.getElementById('fourModelRoiPanel')) mount();
    }
  });
})();

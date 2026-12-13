// ==UserScript==
// @name         KRESTIVA AI - BOATERS Auto Sync
// @namespace    https://boat-ai-rideside.onrender.com/
// @version      1.0.1
// @description  BOATERSの3連単オッズ・AI展開予想・連対率をKRESTIVA AIへ自動連携
// @match        https://boaters-boatrace.com/race/*/*/*R/odds*
// @match        https://www.boaters-boatrace.com/race/*/*/*R/odds*
// @match        https://boaters-boatrace.com/race/*/*/*R/data*
// @match        https://www.boaters-boatrace.com/race/*/*/*R/data*
// @run-at       document-idle
// @grant        none
// ==/UserScript==

(function () {
  'use strict';

  // Prevent duplicate injection if the page or extension runs the script again.
  if (window.__KRESTIVA_BOATERS_USERSCRIPT_LOADED__) return;
  window.__KRESTIVA_BOATERS_USERSCRIPT_LOADED__ = true;

  // Set the marker before loading the existing v46 integration code.
  // This keeps the bookmarklet and Userscript on the same maintained logic.
  window.__KRESTIVA_USERSCRIPT__ = true;

  var script = document.createElement('script');
  script.src = 'https://boat-ai-rideside.onrender.com/static/odds-bookmarklet.js?v=46';
  script.async = true;
  script.onload = function () {
    console.info('[KRESTIVA AI] BOATERS連携 v46 を起動しました。');
  };
  script.onerror = function () {
    window.__KRESTIVA_BOATERS_USERSCRIPT_LOADED__ = false;
    console.error('[KRESTIVA AI] 連携スクリプトを読み込めません。通信またはRenderの状態を確認してください。');
  };
  (document.head || document.documentElement).appendChild(script);
})();

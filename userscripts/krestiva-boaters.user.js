// ==UserScript==
// @name         KRESTIVA AI - BOATERS Auto Sync
// @namespace    https://boat-ai-rideside.onrender.com/
// @version      1.0.0
// @description  BOATERSの3連単オッズ・AI展開予想・連対率をKRESTIVA AIへ自動連携
// @match        https://boaters-boatrace.com/race/*/*/*R/odds*
// @match        https://www.boaters-boatrace.com/race/*/*/*R/odds*
// @match        https://boaters-boatrace.com/race/*/*/*R/data*
// @match        https://www.boaters-boatrace.com/race/*/*/*R/data*
// @run-at       document-idle
// @grant        none
// @connect      boat-ai-rideside.onrender.com
// @require      https://boat-ai-rideside.onrender.com/static/odds-bookmarklet.js?v=46
// ==/UserScript==

/*
 * KRESTIVA AIの既存BOATERS連携ロジックv46をページ表示時に自動実行します。
 * Userscriptマネージャーが @require を読み込み、対象ページ上で実行します。
 * 手動お気に入り実行は不要です。
 *
 * 対象:
 * - BOATERS 3連単オッズ画面
 * - BOATERS AI展開予想/データ画面
 *
 * 注意:
 * - Safari/iOSがバックグラウンドタブを停止すると自動更新も停止します。
 * - 公開前のAI予想や未表示のオッズは取得できません。
 */

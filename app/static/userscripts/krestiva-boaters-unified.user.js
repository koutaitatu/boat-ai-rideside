// ==UserScript==
// @name         KRESTIVA AI - BOATERS統合連携
// @namespace    https://krestiva-ai-staging.onrender.com/
// @version      2.3.9
// @updateURL    https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/staging/krestiva-integrated-ui/app/static/userscripts/krestiva-boaters-unified.meta.js?v=239
// @downloadURL  https://raw.githubusercontent.com/koutaitatu/boat-ai-rideside/staging/krestiva-integrated-ui/app/static/userscripts/krestiva-boaters-unified.user.js?v=239
// @description  BOATERSの3連単オッズ・連対率・AI展開・確定着順を統合送信
// @match        https://boaters-boatrace.com/race/*
// @match        https://www.boaters-boatrace.com/race/*
// @run-at       document-idle
// @grant        none
// ==/UserScript==

(function () {
  'use strict';
  // Do not silently exit on a stale page-global flag. Re-entry is controlled by
  // the per-feature guards below; show the diagnostic before any collector starts.
  window.__KRESTIVA_BOATERS_UNIFIED_V236__ = true;
  // Always show a small boot marker so we can distinguish script injection from parser/collector failures.
  function showBootMarker(message, color) {
    try {
      ['krestivaBoatersUnifiedBoot','krestivaBoatersUnifiedBootV238'].forEach(function (id) {
        var stale = document.getElementById(id);
        if (stale && stale.parentNode) stale.parentNode.removeChild(stale);
      });
      var marker = document.getElementById('krestivaBoatersUnifiedBootV239');
      if (!marker) {
        marker = document.createElement('div');
        marker.id = 'krestivaBoatersUnifiedBootV239';
        marker.style.cssText = 'position:fixed;z-index:2147483647;top:8px;left:8px;right:8px;padding:9px 12px;border-radius:10px;background:#123b66;color:#fff;font:700 12px/1.4 -apple-system,sans-serif;box-shadow:0 2px 10px #0005;pointer-events:none';
        (document.body || document.documentElement).appendChild(marker);
      }
      marker.textContent = message;
      marker.style.background = color || '#123b66';
    } catch (_) {}
  }
  showBootMarker('KRESTIVA AI Userscript v2.3.9：起動しました', '#123b66');

  var path = location.pathname;
  // Keep the BOATERS metrics tab in the current Safari tab.
  function keepMetricsTabInSamePage() {
    var metricsClickUntil = 0;
    function normalized(el) {
      return String(el && (el.innerText || el.textContent) || '').replace(/[\s　]/g, '');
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
  // BOATERS may keep the canonical race URL while switching tabs client-side.
  // Start odds capture on either the /odds route OR the visibly selected オッズ tab.
  var oddsTabSelected = Array.from(document.querySelectorAll('a,button,[role="tab"],[role="button"]')).some(function(el){
    var label=String(el.innerText||el.textContent||'').replace(/\s+/g,'').trim();
    if(label!=='オッズ')return false;
    var state=String(el.getAttribute('aria-selected')||el.getAttribute('aria-pressed')||el.getAttribute('data-state')||'');
    var cls=String(el.className||'');
    return /^(true|active|selected)$/i.test(state)||/(^|\s)(active|selected|current|on)(\s|$)/i.test(cls);
  });
  var oddsPage = /\/odds\/?$/.test(path) || oddsTabSelected;
  var raceMatch = path.match(/\/([^/]+)\/(\d{4})-(\d{2})-(\d{2})\/(\d{1,2})R(?:\/|$)/);

  // Metrics collector starts on every race page, including /odds, so BOATERS SPA tab changes are observed.
  /* KRESTIVA AI: BOATERS AI展開・連対率自動取得 */
  (function () {
    "use strict";
    const path = location.pathname;
    // BOATERSのタブ切替はURLが /odds のままのSPA構成にも対応する
    const match = path.match(/^\/race\/([^/]+)\/(\d{4})-(\d{2})-(\d{2})\/(\d{1,2})R(?:\/(?:data|odds))?\/?$/);
    if (!match) return;
    // Metrics collection is ONLY for the explicit KRESTIVA metrics handoff.
    // Never show 0/6 or scrape metrics while the user is viewing BOATERS odds.
    if (new URLSearchParams(location.search).get('krestiva_metrics') !== '1') return;
    // Run the explicit metrics-tab handoff BEFORE any duplicate-script guards.
    // The separate data collector must never prevent navigation to this tab.
    if(new URLSearchParams(location.search).get('krestiva_metrics')==='1'){
      let attempts=0,lastClickAt=0;
      // Ensure the intended metrics tab is selected even when BOATERS renders it after hydration.
      // Retry by visible tab label and stop only after the content is actually present.
      const normalizeLabel=el=>String(el.innerText||el.textContent||'').replace(/\s+/g,' ').trim();
      const isVisible=el=>{const r=el.getBoundingClientRect(),st=getComputedStyle(el);return r.width>0&&r.height>0&&st.display!=='none'&&st.visibility!=='hidden';};
      const isMetricsSelected=el=>{
        if(!el)return false;
        const state=String(el.getAttribute('aria-selected')||el.getAttribute('aria-pressed')||el.getAttribute('data-state')||'');
        if(/^(true|active|selected)$/i.test(state))return true;
        if(/(^|\s)(active|selected|current|on)(\s|$)/i.test(String(el.className||'')))return true;
        const body=(document.body&&document.body.innerText)||'';
        return /AI展開予想/.test(body)&&/AI3連対率/.test(body);
      };
      const showMetricsStatus=(message,warning)=>{
        let badge=document.getElementById('krestivaMetricsTabHandoff');
        if(!badge){badge=document.createElement('div');badge.id='krestivaMetricsTabHandoff';badge.style.cssText='position:fixed;z-index:2147483647;top:105px;left:8px;right:8px;padding:10px 12px;border-radius:10px;color:white;font:700 13px/1.5 -apple-system,sans-serif;box-shadow:0 3px 12px rgba(0,0,0,.25)';(document.body||document.documentElement).appendChild(badge);}
        badge.style.background=warning?'#78350f':'#174b35';badge.textContent=message;
      };
      const selectMetricsTab=()=>{
        const nodes=Array.from(document.querySelectorAll('a,button,[role="tab"],[role="button"],[onclick],li,div,span'))
          .filter(el=>isVisible(el)&&/^連対率\s*[・･/]\s*展開$/.test(normalizeLabel(el)));
        if(!nodes.length)return false;
        nodes.sort((x,y)=>{
          const rank=el=>el.matches('a,button,[role="tab"],[role="button"],[onclick]')?0:el.matches('li')?1:2;
          return rank(x)-rank(y)||normalizeLabel(x).length-normalizeLabel(y).length;
        });
        let target=null;
        for(const node of nodes){
          target=node.closest('a,button,[role="tab"],[role="button"],[onclick]')||node.closest('li')||node;
          if(target&&isVisible(target))break;
        }
        if(!target)return false;
        if(isMetricsSelected(target))return true;
        if(Date.now()-lastClickAt>650){
          lastClickAt=Date.now();
          try{
            target.scrollIntoView({block:'center',inline:'center'});
            if(typeof target.click==='function')target.click();
          }catch(_){}
        }
        return isMetricsSelected(target);
      };
      showMetricsStatus('KRESTIVA AI：BOATERSの「連対率・展開」タブを選択しています…',false);
      const timer=setInterval(()=>{
        attempts++;
        if(selectMetricsTab()){
          clearInterval(timer);
          showMetricsStatus('✓ KRESTIVA AI：連対率・展開タブの表示を確認しました。',false);
        }else if(attempts>=30){
          clearInterval(timer);
          showMetricsStatus('連対率・展開タブを自動選択できませんでした。タブの表示を確認してください。',true);
        }
      },500);
      const observer=new MutationObserver(()=>{
        if(selectMetricsTab()){
          clearInterval(timer);observer.disconnect();
          showMetricsStatus('✓ KRESTIVA AI：連対率・展開タブの表示を確認しました。',false);
        }
      });
      observer.observe(document.documentElement,{childList:true,subtree:true,attributes:true,attributeFilter:['class','aria-selected','aria-pressed']});
    }
    if (window.__KRESTIVA_BOATERS_AI_USERSCRIPT_V215__) return;
    window.__KRESTIVA_BOATERS_AI_USERSCRIPT_V215__ = true;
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
      var period="不明";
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
      function visible(el){
        if(!el||!el.getClientRects||!el.getClientRects().length)return false;
        var cs=window.getComputedStyle?window.getComputedStyle(el):null;
        if(cs&&(cs.display==="none"||cs.visibility==="hidden"||Number(cs.opacity)===0))return false;
        var r=el.getBoundingClientRect();
        return r.width>0&&r.height>0;
      }
      var periodLabels=["直近10走","直近6ヶ月","当地","今期","SG/G1~3","SG/G1～3"];
      var periodNodes=Array.prototype.slice.call(document.querySelectorAll("body *")).filter(function(el){
        if(!visible(el))return false;
        var label=(el.innerText||el.textContent||"").replace(/\s+/g," ").trim().replace(/[＊*]$/,"");
        if(periodLabels.indexOf(label)<0)return false;
        return !Array.prototype.slice.call(el.children||[]).some(function(ch){return visible(ch)&&(ch.innerText||ch.textContent||"").replace(/\s+/g," ").trim().replace(/[＊*]$/,"")===label;});
      });
      function selectedPeriodScore(el){
        var score=0,node=el;
        if(el.getAttribute("aria-pressed")==="true"||el.getAttribute("aria-selected")==="true"||el.getAttribute("aria-current")==="true")score+=20;
        if(/(^|\s)(active|selected|current|checked|on)(\s|$)/i.test(String(el.className||"")))score+=12;
        if(/^(active|selected|true)$/i.test(String(el.getAttribute("data-state")||"")))score+=12;
        // iPhone BOATERS chips often put selected styling on a wrapper several levels above the label.
        for(var i=0;node&&i<7;i++,node=node.parentElement){
          var cls=String(node.className||"");
          if(/(^|\s)(active|selected|current|checked|on)(\s|$)/i.test(cls))score+=Math.max(2,10-i);
          var bg=window.getComputedStyle?window.getComputedStyle(node).backgroundColor:"";
          var m=String(bg).match(/rgba?\((\d+),\s*(\d+),\s*(\d+)\)/);
          if(m&&Number(m[1])<75&&Number(m[2])<75&&Number(m[3])<75){score+=Math.max(1,8-i);break;}
        }
        return score;
      }
      var selectedPeriod=null,selectedPeriodScoreValue=0;
      periodNodes.forEach(function(el){
        var score=selectedPeriodScore(el);
        if(score>selectedPeriodScoreValue){selectedPeriod=el;selectedPeriodScoreValue=score;}
      });
      if(selectedPeriod&&selectedPeriodScoreValue>0)period=(selectedPeriod.innerText||selectedPeriod.textContent||"").trim().replace(/[＊*]$/,"").replace(/\s+/g," ").slice(0,30);
      // BOATERS iPhone period chips may use inline background styles without active classes.
      // If no selected state can be detected, use the visibly displayed default first chip.
      if(period==="不明"){
        var firstPeriod=periodNodes.filter(function(el){return (el.innerText||el.textContent||"").replace(/\s+/g," ").trim()==="直近10走";})[0];
        if(firstPeriod)period="直近10走";
      }
  
      function cellsOf(row){
        var direct=Array.prototype.slice.call(row.children||[]).filter(function(el){return /^(TH|TD)$/.test(el.tagName||"")||/^(cell|columnheader)$/.test(el.getAttribute("role")||"");});
        return direct.length?direct:Array.prototype.slice.call(row.querySelectorAll("th,td,[role='cell'],[role='columnheader']"));
      }
      function readPercent(cell){
        var raw=norm(cell&&((cell.innerText||cell.textContent)||"")).replace(/,/g,"");
        var match=raw.match(/(\d+(?:\.\d+)?)\s*%/);
        if(!match)return null;
        var value=Number(match[1]);
        return Number.isFinite(value)&&value>=0&&value<=100?value:null;
      }
      var candidates=[];
      Array.prototype.slice.call(document.querySelectorAll("table,[role='table'],[role='grid']")).forEach(function(table){
        if(!visible(table))return;
        var rows=Array.prototype.slice.call(table.querySelectorAll("tr,[role='row']"));
        var header=-1,columns={},headerScore=0;
        rows.forEach(function(row,index){
          if(!visible(row))return;
          var found={},cells=cellsOf(row);
          cells.forEach(function(cell,col){var key=metricKey(cell.innerText||cell.textContent||"");if(key)found[key]=col;});
          var score=Object.keys(found).length;
          if(score>headerScore){header=index;columns=found;headerScore=score;}
        });
        if(header<0||headerScore<4)return;
        var byBoat={};
        rows.slice(header+1).forEach(function(row){
          if(!visible(row))return;
          var cells=cellsOf(row),boat=null;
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
          if(Object.keys(item).length>1)byBoat[boat]=item;
        });
        var boats=Object.keys(byBoat).map(function(k){return byBoat[k];});
        if(boats.length>=4){
          var rect=table.getBoundingClientRect();
          candidates.push({boats:boats,score:headerScore*100+boats.length*10+Math.min(9,Math.round(rect.width/100)),source:"semantic-table"});
        }
      });
      function isCompleteMetricsCandidate(candidate){
        if(!candidate||!Array.isArray(candidate.boats)||candidate.boats.length!==6)return false;
        if(new Set(candidate.boats.map(function(row){return row.boat;})).size!==6)return false;
        return candidate.boats.every(function(row){return ["ai_top3","top3","first","second","third"].every(function(key){return Number.isFinite(row[key]);});});
      }
      // Instrumented responsive-grid parser. No metric is accepted unless each
      // boat label and its five percentage cells share one unambiguous row container.
      var parserDebug={header_counts:{},header_set_count:0,header_spread:null,common_found:false,boat_label_count:0,percent_leaf_count:0,row_container_counts:{},reason:"初期化"};
      if(!candidates.some(isCompleteMetricsCandidate)){
        var defs=[["ai_top3",/^AI3連対率$/],["top3",/^3連対率$/],["first",/^1着率$/],["second",/^2着率$/],["third",/^3着率$/]];
        var leaves=Array.prototype.slice.call(document.querySelectorAll("body *")).filter(function(el){
          if(!visible(el))return false;
          var t=norm(el.innerText||el.textContent||"");
          return !Array.prototype.slice.call(el.children||[]).some(function(ch){return visible(ch)&&norm(ch.innerText||ch.textContent||"")===t;});
        });
        var groups=defs.map(function(def){return {key:def[0],nodes:leaves.filter(function(el){return def[1].test(norm(el.innerText||el.textContent||""));})};});
        groups.forEach(function(g){parserDebug.header_counts[g.key]=g.nodes.length;});
        var headerSet=null,headerSpread=Infinity;
        groups.forEach(function(group){
          group.nodes.forEach(function(anchor){
            var ar=anchor.getBoundingClientRect(),set=[{key:group.key,el:anchor,x:ar.left+ar.width/2,y:ar.top+ar.height/2}];
            groups.forEach(function(other){
              if(other.key===group.key)return;
              var best=null,dist=Infinity;
              other.nodes.forEach(function(el){
                var r=el.getBoundingClientRect(),d=Math.abs(r.top+r.height/2-(ar.top+ar.height/2));
                if(d<dist){dist=d;best={key:other.key,el:el,x:r.left+r.width/2,y:r.top+r.height/2};}
              });
              if(best&&dist<=45)set.push(best);
            });
            var unique={};set.forEach(function(h){unique[h.key]=h;});
            var picked=Object.keys(unique).map(function(k){return unique[k];});
            var spread=picked.length?Math.max.apply(null,picked.map(function(h){return h.y;}))-Math.min.apply(null,picked.map(function(h){return h.y;})):999;
            if(picked.length>(headerSet?headerSet.length:0)||(picked.length===(headerSet?headerSet.length:0)&&spread<headerSpread)){headerSet=picked;headerSpread=spread;}
          });
        });
        parserDebug.header_set_count=headerSet?headerSet.length:0;
        parserDebug.header_spread=Math.round(headerSpread);
        if(headerSet&&headerSet.length===5){
          headerSet.sort(function(a,b){return a.x-b.x;});
          // The lowest common ancestor of metric headings is often ONLY the
          // header row. Walk upward until the same scope also contains all six
          // boat labels and their 30 percentage cells (six boats x five metrics).
          var headerCommon=headerSet[0].el;
          while(headerCommon&&!headerSet.every(function(h){return headerCommon.contains(h.el);}))headerCommon=headerCommon.parentElement;
          var common=null,scopeNode=headerCommon,scopeDepth=0,boatLabels=[],pctLeaves=[];
          for(var scopeStep=0;scopeNode&&scopeStep<14;scopeStep++,scopeNode=scopeNode.parentElement){
            var scopedLabels=leaves.filter(function(el){return scopeNode.contains(el)&&/^([1-6])(?:号艇)?$/.test(norm(el.innerText||el.textContent||""));});
            var scopedPercents=leaves.filter(function(el){return scopeNode.contains(el)&&/^\d+(?:\.\d+)?%$/.test(norm(el.innerText||el.textContent||""));});
            var scopedBoats=new Set(scopedLabels.map(function(el){return Number(norm(el.innerText||el.textContent||"").match(/^([1-6])/)[1]);}));
            parserDebug.scope_candidates=parserDebug.scope_candidates||[];
            parserDebug.scope_candidates.push({depth:scopeStep,tag:scopeNode.tagName||"",class_name:String(scopeNode.className||"").slice(0,100),boat_labels:scopedLabels.length,unique_boats:scopedBoats.size,percent_cells:scopedPercents.length});
            if(scopedBoats.size===6&&scopedPercents.length>=30){
              common=scopeNode;boatLabels=scopedLabels;pctLeaves=scopedPercents;scopeDepth=scopeStep;break;
            }
          }
          parserDebug.common_found=!!common;
          parserDebug.header_common_tag=headerCommon&&headerCommon.tagName||"";
          parserDebug.data_scope_depth=common?scopeDepth:null;
          if(common){
            parserDebug.data_scope_tag=common.tagName||"";
            parserDebug.data_scope_class=String(common.className||"").slice(0,120);
            parserDebug.boat_label_count=boatLabels.length;
            parserDebug.percent_leaf_count=pctLeaves.length;
            var rowsByBoat={},ambiguousBoats=[];
            boatLabels.forEach(function(label){
              var boat=Number(norm(label.innerText||label.textContent||"").match(/^([1-6])/)[1]),node=label,bestRow=null,bestArea=Infinity,containerCounts=0;
              for(var depth=0;node&&node!==common&&depth<12;depth++,node=node.parentElement){
                var rowBoats=boatLabels.filter(function(x){return node.contains(x);}).map(function(x){return Number(norm(x.innerText||x.textContent||"").match(/^([1-6])/)[1]);});
                var uniqueBoats=Array.from(new Set(rowBoats));
                if(uniqueBoats.length!==1||uniqueBoats[0]!==boat)continue;
                var rowPercents=pctLeaves.filter(function(x){return node.contains(x);});
                if(rowPercents.length!==5)continue;
                containerCounts++;
                var rect=node.getBoundingClientRect(),area=rect.width*rect.height;
                if(area>0&&area<bestArea){bestArea=area;bestRow={node:node,percents:rowPercents};}
              }
              parserDebug.row_container_counts[boat]=containerCounts;
              if(!bestRow)return;
              var values={boat:boat},used={};
              bestRow.percents.forEach(function(el){
                var rr=el.getBoundingClientRect(),x=rr.left+rr.width/2;
                var nearest=headerSet.reduce(function(best,h){return !best||Math.abs(h.x-x)<Math.abs(best.x-x)?h:best;},null);
                if(!nearest)return;
                var distance=Math.abs(nearest.x-x);
                if(!used[nearest.key]||distance<used[nearest.key].distance){used[nearest.key]={distance:distance,value:Number(norm(el.innerText||el.textContent||"").replace("%",""))};}
              });
              defs.forEach(function(def){if(used[def[0]])values[def[0]]=used[def[0]].value;});
              if(Object.keys(values).length!==6)return;
              if(rowsByBoat[boat]&&JSON.stringify(rowsByBoat[boat])!==JSON.stringify(values))ambiguousBoats.push(boat);
              else rowsByBoat[boat]=values;
            });
            var rowBoats=Object.keys(rowsByBoat).map(function(k){return rowsByBoat[k];});
            if(!ambiguousBoats.length&&rowBoats.length===6&&new Set(rowBoats.map(function(x){return x.boat;})).size===6){
              candidates.push({boats:rowBoats,score:250000,source:"row-container"});
              parserDebug.reason="同一行コンテナで6艇確認";
            }else{
              parserDebug.reason="行コンテナ不足または曖昧";
              parserDebug.matched_boats=rowBoats.length;
              parserDebug.ambiguous_boats=ambiguousBoats;
            }
          }else parserDebug.reason="5見出しの共通コンテナなし";
        }else parserDebug.reason="5つの見出しを同じ行として検出できない";
      }
      if(!candidates.length)return {period:period,boats:[],field_counts:{ai_top3:0,top3:0,first:0,second:0,third:0},row_alignment_verified:false,debug:Object.assign({period_nodes:periodNodes.length,table_candidates:0},parserDebug)};
      candidates.sort(function(a,b){
        var completeA=isCompleteMetricsCandidate(a)?1:0,completeB=isCompleteMetricsCandidate(b)?1:0;
        return completeB-completeA||b.score-a.score;
      });
      var selected=candidates[0],boats=selected.boats.sort(function(a,b){return a.boat-b.boat;});
      var fieldCounts={ai_top3:0,top3:0,first:0,second:0,third:0};
      boats.forEach(function(item){Object.keys(fieldCounts).forEach(function(key){if(item[key]!==undefined)fieldCounts[key]++;});});
      var verified=isCompleteMetricsCandidate(selected)&&boats.every(function(row){return ["ai_top3","top3","first","second","third"].every(function(key){return Number.isFinite(row[key])&&row[key]>=0&&row[key]<=100;});});
      return {period:period,boats:verified?boats:[],field_counts:fieldCounts,row_alignment_verified:verified,read_mode:selected.source||"unknown",debug:Object.assign({period_nodes:periodNodes.length,table_candidates:candidates.length,selected_source:selected.source||"unknown",selected_boats:boats.length,selected_fields:fieldCounts,row_alignment_verified:verified},parserDebug)};
    }
  
    let busy = false, lastSignature = "", lastMetricsSignature = "", lastMetricsCount = 0;
    const diagnosticBadge = document.createElement("div");
    diagnosticBadge.id = "krestivaMetricsReadDiagnostic";
    // Detailed diagnostics stay available for troubleshooting but never cover the BOATERS page.
    diagnosticBadge.style.cssText = "display:none!important";
    window.__KRESTIVA_METRICS_READ_DIAGNOSTIC__ = null;
    function readAndSend() {
      if (busy) return;
      const aiText = bodyText().replace(/\s+/g, " ");
      const aiPattern = /([1-6])\s*が\s*[「『]([^」』]+)[」』]\s*の確率\s*今レース\s*(\d+(?:\.\d+)?)\s*%\s*場平均\s*(\d+(?:\.\d+)?)\s*%/g;
      const events = [];
      let item;
      while ((item = aiPattern.exec(aiText)) !== null) events.push({boat:Number(item[1]),method:item[2].trim(),probability:Number(item[3]),venue_average:Number(item[4])});
  
      // 毎回BOATERSの表示中テーブルを再読込し、期間や数値が変われば再送する。
      const found = readBoatersMetrics();
      lastMetricsCount = (found.boats || []).length;
      window.__KRESTIVA_METRICS_READ_DIAGNOSTIC__ = {
        version:"2.3.9",period:found.period,boat_count:lastMetricsCount,
        field_counts:found.field_counts||{},row_alignment_verified:found.row_alignment_verified===true,
        read_mode:found.read_mode||null,debug:found.debug||{}
      };
      // Persist six-boat metric snapshots even when BOATERS omits a clipped
      // rightmost column on iPhone. Preserve every field actually read; don't
      // discard the entire snapshot because one metric column is off-screen.
      const completeMetrics = lastMetricsCount === 6 && found.row_alignment_verified === true && found.period !== "不明" &&
        found.boats.every(function(row){return ["ai_top3","top3","first","second","third"].filter(function(key){return Number.isFinite(row[key]);}).length >= 3;}) &&
        new Set(found.boats.map(function(row){return row.boat;})).size === 6;
      const currentMetricsSignature = completeMetrics ? JSON.stringify(found) : "";
      const metricsForPayload = completeMetrics && currentMetricsSignature !== lastMetricsSignature ? found : undefined;
      const signature = JSON.stringify({events,metrics:metricsForPayload || null});
      if (!events.length && !metricsForPayload) {
        badge.textContent = "KRESTIVA AI：連対率 "+lastMetricsCount+"/6艇（"+found.period+"）";
        return;
      }
      if (signature === lastSignature) {
        badge.textContent = "KRESTIVA AI：送信済み・BOATERSの最新データ確認中";
        return;
      }
      busy = true;
      badge.textContent = "KRESTIVA AI：最新データを送信中…";
      const payload = {date,venue,race_no:raceNo,events,source_url:location.href};
      if (metricsForPayload) payload.metrics = metricsForPayload;
      fetch(API,{method:"POST",mode:"cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify(payload)})
        .then(async response => { let data={}; try { data=await response.json(); } catch(e) {} if(!response.ok) throw new Error("HTTP "+response.status+(data.detail?"："+data.detail:"")); return data; })
        .then(data => {
          if (!data.accepted) throw new Error("サーバーがデータを受理しませんでした");
          lastSignature = signature;
          if (metricsForPayload) lastMetricsSignature = currentMetricsSignature;
          badge.textContent = "✓ KRESTIVA AI："+(data.persisted?"DB保存済み":"サーバー受信済み・保存確認中")+"／AI展開 "+(events.length?"保存 "+events.length+"項目":"未取得")+"／連対率 "+(data.metrics_saved?"6/6艇・"+found.period+" DB保存済み":"未保存 "+lastMetricsCount+"/6艇・期間 "+found.period);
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
      var restoredFromHistory = false;
      function checkDeadlineAndReload() {
        if (restoredFromHistory || reloadStarted) return;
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
        // Safariの戻る操作やページ復帰時にサイト全体を再読み込みしない。締切後オッズは手動更新で確認する。
        reloadBadge.textContent = 'BOATERS：締切後の取得時刻です。自動再読み込みは停止中（ページ表示を維持）';
      }
      reloadBadge.textContent = 'BOATERS：締切 ' + String(hh).padStart(2,'0') + ':' + String(mm).padStart(2,'0') + (captureStage === 'first' ? ' の約1分後に速報取得します。' : ' の約5分後に最終取得します。');
      // 戻る操作などで締切後にページが開かれた場合、期限切れタイマーによる即時reloadを防ぐ。
      if (Date.now() >= reloadAt) {
        reloadBadge.textContent = hasClosingLabel ? 'BOATERS：締切時オッズ表示を確認しました。' : 'BOATERS：締切後にページを開いたため、自動再読み込みは行いません。';
        return;
      }
      var delay = Math.max(0, reloadAt - Date.now());
      window.setTimeout(checkDeadlineAndReload, delay);
      // iOS Safari may throttle timers in a background tab; check again when it becomes active.
      document.addEventListener('visibilitychange', function() {
        if (!document.hidden) checkDeadlineAndReload();
      });
      window.addEventListener('pageshow', function(event) {
        // Safariの戻る／進むでBFCacheから復元されたページでは自動reloadしない。
        if (event && event.persisted) {
          restoredFromHistory = true;
          reloadBadge.textContent = 'BOATERS：Safariの履歴から復元。自動再読み込みを停止しました。';
          return;
        }
        checkDeadlineAndReload();
      });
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
        if(signature===oddsLastSignature && Date.now()-Date.parse(oddsLastCapturedAt||"")<60000){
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

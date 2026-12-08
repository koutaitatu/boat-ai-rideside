(function(){
  try {
    if (!/odds3t/.test(location.pathname)) {
      alert("BOAT RACE公式の3連単オッズ画面を開いてから実行してください。");
      return;
    }
    if (window.__boatAiOddsTimer) {
      clearInterval(window.__boatAiOddsTimer);
      window.__boatAiOddsTimer=null;
      alert("BOAT AI公式オッズの自動送信を停止しました。");
      return;
    }
    var params=new URLSearchParams(location.search);
    var date=params.get("hd"), venue=params.get("jcd"), raceNo=params.get("rno");
    if(!/^\\d{8}$/.test(date||"")||!/^\d{1,2}$/.test(venue||"")||!/^\d{1,2}$/.test(raceNo||"")){
      alert("公式オッズ画面のURLから日付・競艇場・レース番号を読み取れませんでした。");return;
    }
    var order=["1-2-3","2-1-3","3-1-2","4-1-2","5-1-2","6-1-2","1-2-4","2-1-4","3-1-4","4-1-3","5-1-3","6-1-3","1-2-5","2-1-5","3-1-5","4-1-5","5-1-4","6-1-4","1-2-6","2-1-6","3-1-6","4-1-6","5-1-6","6-1-5","1-3-2","2-3-1","3-2-1","4-2-1","5-2-1","6-2-1","1-3-4","2-3-4","3-2-4","4-2-3","5-2-3","6-2-3","1-3-5","2-3-5","3-2-5","4-2-5","5-2-4","6-2-4","1-3-6","2-3-6","3-2-6","4-2-6","5-2-6","6-2-5","1-4-2","2-4-1","3-4-1","4-3-1","5-3-1","6-3-1","1-4-3","2-4-3","3-4-2","4-3-2","5-3-2","6-3-2","1-4-5","2-4-5","3-4-5","4-3-5","5-3-4","6-3-4","1-4-6","2-4-6","3-4-6","4-3-6","5-3-6","6-3-5","1-5-2","2-5-1","3-5-1","4-5-1","5-4-1","6-4-1","1-5-3","2-5-3","3-5-2","4-5-2","5-4-2","6-4-2","1-5-4","2-5-4","3-5-4","4-5-3","5-4-3","6-4-3","1-5-6","2-5-6","3-5-6","4-5-6","5-4-6","6-4-5","1-6-2","2-6-1","3-6-1","4-6-1","5-6-1","6-5-1","1-6-3","2-6-3","3-6-2","4-6-2","5-6-2","6-5-2","1-6-4","2-6-4","3-6-4","4-6-3","5-6-3","6-5-3","1-6-5","2-6-5","3-6-5","4-6-5","5-6-4","6-5-4"];
    function getOdds(doc){
      function isOddsCell(el){var t=(el.textContent||"").replace(/,/g,"").trim();if(!/^\\d+(?:\\.\\d+)?$/.test(t))return false;var n=Number(t);return Number.isFinite(n)&&n>=1&&!(Number.isInteger(n)&&n<=6);}
      var cells=Array.prototype.slice.call(doc.querySelectorAll("td.oddsPoint"));
      if(cells.length!==120){
        var tables=Array.prototype.slice.call(doc.querySelectorAll("table"));
        var found=tables.map(function(tb){return Array.prototype.slice.call(tb.querySelectorAll("td")).filter(isOddsCell)}).filter(function(list){return list.length===120;});
        if(found.length===1)cells=found[0];
        else {var all=Array.prototype.slice.call(doc.querySelectorAll("td")).filter(isOddsCell);if(all.length===120)cells=all;}
      }
      if(cells.length!==120) throw new Error("オッズ表120点を特定できません（"+cells.length+"件）");
      var odds={};
      for(var i=0;i<120;i++){
        var raw=(cells[i].textContent||"").replace(/,/g,"").trim();
        if(/^\\d+(?:\\.\\d+)?$/.test(raw)&&Number(raw)>=1) odds[order[i]]=Number(raw);
      }
      if(!Object.keys(odds).length) throw new Error("数値オッズがありません");
      return odds;
    }
    var badge=document.createElement("div");
    badge.id="boatAiOddsAutoBadge";
    badge.style.cssText="position:fixed;z-index:2147483647;top:8px;left:8px;right:8px;padding:10px 12px;border-radius:10px;background:#064e3b;color:white;font:14px -apple-system,sans-serif;box-shadow:0 2px 10px #0005";
    badge.textContent="BOAT AI：公式オッズ自動送信を準備中…";
    (document.body||document.documentElement).appendChild(badge);
    function sendOdds(odds,label){
      var count=Object.keys(odds).length;
      var payload={date:date,venue:Number(venue),race_no:Number(raceNo),odds:odds};
      return fetch("https://boat-ai-rideside.onrender.com/api/odds/safari-import",{
        method:"POST",mode:"no-cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify(payload)
      }).then(function(){
        badge.textContent="BOAT AI：公式オッズ "+count+"/120点を送信。"+label+" 次回更新は約60秒後（このページを開いたままにしてください）";
      });
    }
    function sendCurrent(){
      try{return sendOdds(getOdds(document),"現在のページ");}
      catch(e){badge.textContent="BOAT AI：更新失敗 "+e.message;return Promise.resolve(false);}
    }
    function refreshOfficial(){
      var freshUrl=new URL(location.href);
      freshUrl.searchParams.set("_boat_ai_refresh",String(Date.now()));
      return fetch(freshUrl.href,{cache:"no-store",credentials:"same-origin"})
        .then(function(response){if(!response.ok)throw new Error("公式ページ取得 HTTP "+response.status);return response.text();})
        .then(function(html){
          var parsed=new DOMParser().parseFromString(html,"text/html");
          var odds=getOdds(parsed);
          return sendOdds(odds,"公式ページを再取得済み");
        })
        .catch(function(e){badge.textContent="BOAT AI：自動更新失敗 "+e.message+"。ページを再読み込みして取込を再実行してください。";});
    }
    sendCurrent().then(function(){
      window.__boatAiOddsTimer=setInterval(refreshOfficial,60000);
      alert("公式オッズ120点の送信を開始しました。以後約60秒ごとに公式ページを再取得して送信します。Safariでこのページを開いたままにしてください。もう一度お気に入りを実行すると停止します。");
    });
  } catch(e){ alert("取り込みエラー: "+e.message); }
})();
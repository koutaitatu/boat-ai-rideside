(function(){
  try {
    if (!/odds3t/.test(location.pathname)) {
      alert("BOAT RACE公式の3連単オッズ画面を開いてから実行してください。");
      return;
    }
    var params=new URLSearchParams(location.search);
    var date=params.get("hd"), venue=params.get("jcd"), raceNo=params.get("rno");
    if(!/^\d{8}$/.test(date||"")||!/^\d{1,2}$/.test(venue||"")||!/^\d{1,2}$/.test(raceNo||"")){
      alert("公式オッズ画面のURLから日付・競艇場・レース番号を読み取れませんでした。");return;
    }
    function isOddsCell(el){var t=(el.textContent||"").replace(/,/g,"").trim();if(!/^\\d+(?:\\.\\d+)?$/.test(t))return false;var n=Number(t);return Number.isFinite(n)&&n>=1&&!(Number.isInteger(n)&&n<=6);}
    var cells=Array.prototype.slice.call(document.querySelectorAll("td.oddsPoint"));
    if(cells.length!==120){
      var tables=Array.prototype.slice.call(document.querySelectorAll("table"));
      var found=tables.map(function(tb){return Array.prototype.slice.call(tb.querySelectorAll("td")).filter(isOddsCell)}).filter(function(list){return list.length===120;});
      if(found.length===1)cells=found[0];
      else {var all=Array.prototype.slice.call(document.querySelectorAll("td")).filter(isOddsCell);if(all.length===120)cells=all;}
    }
    if(cells.length!==120){
      alert("公式オッズ表から120件を特定できませんでした（候補 "+cells.length+" 件）。ページを少し下まで読み込んでから再実行してください。");return;
    }
    var order=["1-2-3","2-1-3","3-1-2","4-1-2","5-1-2","6-1-2","1-2-4","2-1-4","3-1-4","4-1-3","5-1-3","6-1-3","1-2-5","2-1-5","3-1-5","4-1-5","5-1-4","6-1-4","1-2-6","2-1-6","3-1-6","4-1-6","5-1-6","6-1-5","1-3-2","2-3-1","3-2-1","4-2-1","5-2-1","6-2-1","1-3-4","2-3-4","3-2-4","4-2-3","5-2-3","6-2-3","1-3-5","2-3-5","3-2-5","4-2-5","5-2-4","6-2-4","1-3-6","2-3-6","3-2-6","4-2-6","5-2-6","6-2-5","1-4-2","2-4-1","3-4-1","4-3-1","5-3-1","6-3-1","1-4-3","2-4-3","3-4-2","4-3-2","5-3-2","6-3-2","1-4-5","2-4-5","3-4-5","4-3-5","5-3-4","6-3-4","1-4-6","2-4-6","3-4-6","4-3-6","5-3-6","6-3-5","1-5-2","2-5-1","3-5-1","4-5-1","5-4-1","6-4-1","1-5-3","2-5-3","3-5-2","4-5-2","5-4-2","6-4-2","1-5-4","2-5-4","3-5-4","4-5-3","5-4-3","6-4-3","1-5-6","2-5-6","3-5-6","4-5-6","5-4-6","6-4-5","1-6-2","2-6-1","3-6-1","4-6-1","5-6-1","6-5-1","1-6-3","2-6-3","3-6-2","4-6-2","5-6-2","6-5-2","1-6-4","2-6-4","3-6-4","4-6-3","5-6-3","6-5-3","1-6-5","2-6-5","3-6-5","4-6-5","5-6-4","6-5-4"];
    var odds={};
    for(var i=0;i<120;i++){
      var raw=(cells[i].textContent||"").replace(/,/g,"").trim();
      if(/^\d+(?:\.\d+)?$/.test(raw) && Number(raw)>=1) odds[order[i]]=Number(raw);
    }
    var count=Object.keys(odds).length;
    if(!count){alert("数値オッズが見つかりませんでした。発売前・締切後の可能性があります。");return;}
    var payload={date:date,venue:Number(venue),race_no:Number(raceNo),odds:odds};
    fetch("https://boat-ai-rideside.onrender.com/api/odds/safari-import",{
      method:"POST",mode:"no-cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify(payload)
    }).then(function(){
      alert(count+"件をBOAT AIへ送信しました。BOAT AIに戻り「今すぐ自動取得・更新」を押してください。");
    }).catch(function(){
      var lines=Object.keys(odds).map(function(ticket){return ticket+"="+odds[ticket]});
      window.prompt("サーバー連携に失敗しました。この内容をコピーしてBOAT AIへ貼り付けてください。",lines.join("\n"));
    });
  } catch(e){ alert("取り込みエラー: "+e.message); }
})();

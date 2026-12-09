(function(){
  try {
    var path=location.pathname;
    var isBoaters=/^\/race\/[^/]+\/\d{4}-\d{2}-\d{2}\/\d{1,2}R\/odds\/?$/.test(path);
    var isOfficial=/odds3t/.test(path);
    if(!isBoaters&&!isOfficial){alert("BOATERSの3連単オッズ画面、またはBOAT RACE公式3連単オッズ画面を開いて実行してください。");return;}
    if(window.__boatAiOddsTimer){clearInterval(window.__boatAiOddsTimer);window.__boatAiOddsTimer=null;alert("BOAT AIオッズ自動送信を停止しました。");return;}
    var venueMap={"1":"kiryu","2":"toda","3":"edogawa","4":"heiwajima","5":"tamagawa","6":"hamanako","7":"gamagori","8":"tokoname","9":"tsu","10":"mikuni","11":"biwako","12":"suminoe","13":"amagasaki","14":"naruto","15":"marugame","16":"kojima","17":"miyajima","18":"tokuyama","19":"shimonoseki","20":"wakamatsu","21":"ashiya","22":"fukuoka","23":"karatsu","24":"omura"};
    var date,venue,raceNo,source;
    if(isBoaters){
      var match=path.match(/^\/race\/([^/]+)\/(\d{4}-\d{2}-\d{2})\/(\d{1,2})R\/odds\/?$/);
      if(!match){alert("BOATERSのURLから日付・場・レースを読み取れません。");return;}
      var slug=match[1], reverse=Object.keys(venueMap).find(function(k){return venueMap[k]===slug;});
      if(!reverse){alert("対応する競艇場を特定できません: "+slug);return;}
      date=match[2].replace(/-/g,"");venue=Number(reverse);raceNo=Number(match[3]);source="BOATERS Safari連携";
      if(new URLSearchParams(location.search).get("odds-content")!=="3rentan"){
        alert("BOATERSのオッズ画面で「3連単」を選択してから実行してください。");return;
      }
    }else{
      var p=new URLSearchParams(location.search);date=p.get("hd");venue=Number(p.get("jcd"));raceNo=Number(p.get("rno"));source="BOAT RACE公式画面（Safari連携）";
      if(!/^\d{8}$/.test(date||"")||!venue||!raceNo){alert("公式画面のURLから日付・競艇場・レース番号を読み取れません。");return;}
    }
    var order=[];
    for(var first=1;first<=6;first++)for(var second=1;second<=6;second++)if(second!==first)
      for(var third=1;third<=6;third++)if(third!==first&&third!==second)order.push(first+"-"+second+"-"+third);
    function numericCells(row){
      return Array.prototype.slice.call(row.querySelectorAll("td,th")).map(function(cell){
        var raw=(cell.textContent||"").replace(/,/g,"").replace(/倍/g,"").trim();
        return {cell:cell,value:/^\d+(?:\.\d+)?$/.test(raw)?Number(raw):null};
      }).filter(function(x){return x.value!==null;});
    }
    function extract(doc){
      var odds={};
      var direct=Array.prototype.slice.call(doc.querySelectorAll("td.oddsPoint,[class*='odds-point'],[data-odds]"));
      var directValues=direct.map(function(el){var v=Number((el.textContent||el.getAttribute("data-odds")||"").replace(/,/g,"").replace(/倍/g,"").trim());return v;}).filter(function(v){return Number.isFinite(v)&&v>=1;});
      if(directValues.length===120){
        order.forEach(function(ticket,i){odds[ticket]=directValues[i];});return odds;
      }
      var rows=Array.prototype.slice.call(doc.querySelectorAll("table tr"));
      var parsed=[];
      rows.forEach(function(row){
        var cells=numericCells(row), text=row.textContent||"";
        if(cells.length>=11 && /合成|2連単/.test(text)) cells=cells.slice(0,cells.length-2);
        if(cells.length!==9)return;
        var vals=cells.map(function(x){return x.value;});
        if(!Number.isInteger(vals[0])||vals[0]<1||vals[0]>6)return;
        var rowOdds=[];
        for(var n=2;n<=8;n+=2){
          if(!Number.isInteger(vals[n-1])||vals[n-1]<1||vals[n-1]>6||vals[n]<1)return;
          rowOdds.push(vals[n]);
        }
        parsed.push(rowOdds);
      });
      if(parsed.length===30){
        var idx=0;
        for(var first=1;first<=6;first++)for(var second=1;second<=6;second++)if(second!==first){
          parsed[idx++].forEach(function(odd,j){
            var thirdLanes=[1,2,3,4,5,6].filter(function(x){return x!==first&&x!==second;});
            odds[first+"-"+second+"-"+thirdLanes[j]]=odd;
          });
        }
        return odds;
      }
      var tables=Array.prototype.slice.call(doc.querySelectorAll("table"));
      var exact=tables.map(function(table){
        return Array.prototype.slice.call(table.querySelectorAll("td")).map(function(cell){
          var raw=(cell.textContent||"").replace(/,/g,"").replace(/倍/g,"").trim();
          return /^\d+(?:\.\d+)?$/.test(raw)?Number(raw):null;
        }).filter(function(v){return v!==null&&v>=1&&!(Number.isInteger(v)&&v<=6);});
      }).filter(function(values){return values.length===120;});
      if(exact.length===1){order.forEach(function(ticket,i){odds[ticket]=exact[0][i];});return odds;}
      // BOATERS may split the 120 combinations across multiple table elements.
      // Aggregate table odds in DOM order when the combined visible table values total exactly 120.
      var combined=[];
      tables.forEach(function(table){
        var values=Array.prototype.slice.call(table.querySelectorAll("td")).map(function(cell){
          var raw=(cell.textContent||"").replace(/,/g,"").replace(/倍/g,"").trim();
          return /^\d+(?:\.\d+)?$/.test(raw)?Number(raw):null;
        }).filter(function(v){return v!==null&&v>=1&&!(Number.isInteger(v)&&v<=6);});
        combined=combined.concat(values);
      });
      if(combined.length===120){
        order.forEach(function(ticket,i){odds[ticket]=combined[i];});
        return odds;
      }
      var allRows=doc.querySelectorAll("tr").length;
      var allCells=doc.querySelectorAll("td,th").length;
      var leafNumbers=Array.prototype.slice.call(doc.querySelectorAll("body *")).filter(function(el){
        if(el.children.length)return false;
        var t=(el.textContent||"").trim().replace(/,/g,"").replace(/倍/g,"");
        return /^\d+(?:\.\d+)?$/.test(t);
      });
      function classLabel(el){
        var cls=typeof el.className==="string"?el.className:(el.getAttribute("class")||"");
        return el.tagName.toLowerCase()+(cls?"."+cls.trim().replace(/\s+/g,"."):"");
      }
      var samples=leafNumbers.slice(0,36).map(function(el){
        var chain=[],node=el;
        for(var depth=0;node&&depth<4;depth++,node=node.parentElement)chain.push(classLabel(node));
        return chain.join(" > ")+":"+((el.textContent||"").trim());
      }).join("\\n");
      var parentCounts={};
      leafNumbers.forEach(function(el){
        var p=el.parentElement, key=p?classLabel(p):"no-parent";
        parentCounts[key]=(parentCounts[key]||0)+1;
      });
      var parentSummary=Object.keys(parentCounts).sort(function(a,b){return parentCounts[b]-parentCounts[a];}).slice(0,24).map(function(k){return k+" x"+parentCounts[k];}).join("\\n");
      var report="BOATERS DOM診断 v14\\nURL="+location.href+"\\ntable="+tables.length+" tr="+allRows+" td/th="+allCells+" 数字要素="+leafNumbers.length+"\\n【数字要素の親クラス集計】\\n"+parentSummary+"\\n【先頭36個の数字と親階層】\\n"+samples;
      var panel=document.createElement("textarea");panel.value=report;panel.setAttribute("readonly","readonly");
      panel.style.cssText="position:fixed;z-index:2147483647;inset:8px;width:calc(100% - 32px);height:70vh;background:#111;color:#fff;border:2px solid #fbbf24;border-radius:12px;padding:12px;font:12px monospace;white-space:pre;overflow:auto";
      (document.body||document.documentElement).appendChild(panel);panel.focus();panel.select();
      throw new Error("3連単表を特定できません。v15のDOM診断欄を表示しました。内容をスクリーンショットで送ってください。");
    }
    var badge=document.createElement("div");badge.id="boatAiOddsAutoBadge";
    badge.style.cssText="position:fixed;z-index:2147483647;top:8px;left:8px;right:8px;padding:10px 12px;border-radius:10px;background:#064e3b;color:white;font:14px -apple-system,sans-serif;box-shadow:0 2px 10px #0005";
    badge.textContent="KRESTIVA AI：BOATERSオッズを解析中…";(document.body||document.documentElement).appendChild(badge);
    function send(odds,label){
      var count=Object.keys(odds).length;
      var payload={date:date,venue:venue,race_no:raceNo,odds:odds,source:source};
      return fetch("https://boat-ai-rideside.onrender.com/api/odds/safari-import",{
        method:"POST",mode:"no-cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify(payload)
      }).then(function(){badge.textContent="KRESTIVA AI："+source+" "+count+"/120点の送信要求を送出しました。サーバー受理はKRESTIVA AI側で確認してください。"+label;});
    }
    function sendCurrent(){
      try{var odds=extract(document);if(Object.keys(odds).length!==120)throw new Error("取得点数が120点ではありません");return send(odds,"現在のページ");}
      catch(e){badge.textContent="KRESTIVA AI：取得失敗 "+e.message;return Promise.reject(e);}
    }
    function refresh(){
      var u=new URL(location.href);u.searchParams.set("_krestiva_refresh",String(Date.now()));
      fetch(u.href,{cache:"no-store",credentials:"same-origin"}).then(function(r){if(!r.ok)throw new Error("ページ取得 HTTP "+r.status);return r.text();})
        .then(function(html){var doc=new DOMParser().parseFromString(html,"text/html");return send(extract(doc),"ページ再取得済み");})
        .catch(function(e){badge.textContent="KRESTIVA AI：自動更新失敗 "+e.message;});
    }
    sendCurrent().then(function(){window.__boatAiOddsTimer=setInterval(refresh,60000);alert(source+"の120点について送信要求を出しました。サーバー受理の確認はKRESTIVA AIに戻って取得元・更新時刻を確認してください。約60秒ごとに更新要求を出します。Safariでこのページを開いたままにしてください。再度お気に入りを実行すると停止します。");}).catch(function(e){badge.textContent="KRESTIVA AI：送信開始できません "+e.message;alert("オッズ取込失敗："+e.message);});
  }catch(e){alert("オッズ取込エラー："+e.message);}
})();
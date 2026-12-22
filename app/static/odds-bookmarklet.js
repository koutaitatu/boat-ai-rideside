(function(){
  try {
    var BOOKMARKLET_VERSION="v64";
    var path=location.pathname;
    var heartbeatSentAt={};
    function sendKrestivaHeartbeat(date,venue,raceNo,sourceType){
      var key=sourceType+":"+date+":"+venue+":"+raceNo,now=Date.now();
      if(heartbeatSentAt[key]&&now-heartbeatSentAt[key]<20000)return;
      heartbeatSentAt[key]=now;
      fetch("https://krestiva-ai-staging.onrender.com/api/safari/connection-heartbeat",{
        method:"POST",mode:"cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},
        body:JSON.stringify({date:date,venue:venue,race_no:raceNo,source_type:sourceType})
      }).catch(function(){});
    }
    var resultMatch=path.match(/^\/race\/([^/]+)\/(\d{4})-(\d{2})-(\d{2})\/(\d{1,2})R\/race-result\/?$/);
    if(resultMatch){
      var resultVenueMap={"kiryu":1,"toda":2,"edogawa":3,"heiwajima":4,"tamagawa":5,"hamanako":6,"gamagori":7,"tokoname":8,"tsu":9,"mikuni":10,"biwako":11,"suminoe":12,"amagasaki":13,"naruto":14,"marugame":15,"kojima":16,"miyajima":17,"tokuyama":18,"shimonoseki":19,"wakamatsu":20,"ashiya":21,"fukuoka":22,"karatsu":23,"omura":24};
      var resultVenue=resultVenueMap[resultMatch[1]];
      if(!resultVenue){alert("BOATERSの結果画面から競艇場を特定できません。");return;}
      var resultDate=resultMatch[2]+resultMatch[3]+resultMatch[4],resultRace=Number(resultMatch[5]),resultRow=null;
      var resultCandidates=Array.prototype.slice.call(document.querySelectorAll("tr,[role='row'],li,section,article,div")).map(function(el){
        var txt=(el.innerText||el.textContent||"").replace(/\s+/g," ").trim();
        return {el:el,text:txt};
      }).filter(function(x){return x.text.length>0&&x.text.length<260&&/3\s*連\s*単/.test(x.text)&&/[0-9][0-9,]*\s*円/.test(x.text);})
      .sort(function(a,b){return a.text.length-b.text.length;});
      for(var ri=0;ri<resultCandidates.length;ri++){
        var candidate=resultCandidates[ri],text=candidate.text;
        var labelAt=text.search(/3\s*連\s*単/);
        var afterLabel=text.slice(labelAt).replace(/^3\s*連\s*単/," ").trim();
        var yenMatch=afterLabel.match(/([0-9][0-9,]*)\s*円/);
        if(!yenMatch)continue;
        var comboMatch=afterLabel.match(/(?<![0-9])([1-6])\s*[-－ー―−＝=]\s*([1-6])\s*[-－ー―−＝=]\s*([1-6])(?![0-9])/);
        var combo=null;
        if(comboMatch)combo=comboMatch[1]+"-"+comboMatch[2]+"-"+comboMatch[3];
        if(!combo){
          // BOATERS result table renders the three boat numbers as separate
          // colored badges, so their text can be "1 4 5" without hyphens.
          var beforePayout=afterLabel.slice(0,yenMatch.index);
          var boatTokens=beforePayout.match(/(?:^|\s)([1-6])(?=\s|$)/g)||[];
          var boats=boatTokens.map(function(token){return token.trim();});
          if(boats.length>=3)combo=boats.slice(-3).join("-");
        }
        if(!combo)continue;
        var afterPayout=afterLabel.slice(yenMatch.index+yenMatch[0].length);
        var rankMatch=afterPayout.match(/(?:^|\s)(\d{1,3})(?=\s|$)/);
        var popularity=rankMatch?Number(rankMatch[1]):null;
        if(!popularity){
          var rowCells=Array.prototype.slice.call(candidate.el.querySelectorAll("td,th,[role='cell'],[role='gridcell']"));
          for(var ci=rowCells.length-1;ci>=0;ci--){
            var cellText=(rowCells[ci].innerText||rowCells[ci].textContent||"").trim();
            if(/^\d{1,3}$/.test(cellText)){var cellRank=Number(cellText);if(cellRank>=1&&cellRank<=120){popularity=cellRank;break;}}
          }
        }
        if(popularity!==null&&(!Number.isInteger(popularity)||popularity<1||popularity>120))popularity=null;
        resultRow={combination:combo,payout:Number(yenMatch[1].replace(/,/g,"")),popularity:popularity};
        break;
      }
      if(!resultRow){alert("BOATERSの3連単払戻行を読み取れませんでした。ページを一番上から再読み込みして、払戻金一覧が表示された状態でもう一度実行してください。");return;}
      if(!resultRow.popularity){alert("3連単の払戻金は読み取れましたが、人気順位のセルを特定できませんでした。");return;}
      fetch("https://krestiva-ai-staging.onrender.com/api/result/safari-import",{
        method:"POST",mode:"cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},
        body:JSON.stringify({date:resultDate,venue:resultVenue,race_no:resultRace,combination:resultRow.combination,payout:resultRow.payout,popularity:resultRow.popularity,source_url:location.href})
      }).then(async function(response){var body={};try{body=await response.json();}catch(e){}if(!response.ok)throw new Error("サーバーHTTP "+response.status+(body.detail?"："+body.detail:""));return body;})
      .then(function(data){if(!data.accepted)throw new Error("サーバーが結果を受理しませんでした");alert("KRESTIVA AIに結果を保存しました！\n"+resultRow.combination+" ／ "+resultRow.payout.toLocaleString("ja-JP")+"円 ／ "+resultRow.popularity+"番人気\nAIサイトに戻って「人気順位を取得」を押してください。");})
      .catch(function(error){alert("結果の送信に失敗しました："+error.message);});
      return;
    }
    var aiDataMatch=path.match(/^\/race\/([^/]+)\/(\d{4})-(\d{2})-(\d{2})\/(\d{1,2})R(?:\/data)?\/?$/);
    var aiExpansionVisible=/AI展開予想/.test((document.body&&document.body.innerText)||"");
    if(aiDataMatch&&(/\/data\/?$/.test(path)||aiExpansionVisible)){
      var aiVenueMap={"kiryu":1,"toda":2,"edogawa":3,"heiwajima":4,"tamagawa":5,"hamanako":6,"gamagori":7,"tokoname":8,"tsu":9,"mikuni":10,"biwako":11,"suminoe":12,"amagasaki":13,"naruto":14,"marugame":15,"kojima":16,"miyajima":17,"tokuyama":18,"shimonoseki":19,"wakamatsu":20,"ashiya":21,"fukuoka":22,"karatsu":23,"omura":24};
      var aiVenue=aiVenueMap[aiDataMatch[1]];
      if(!aiVenue){alert("BOATERSのAI展開画面から競艇場を特定できません。");return;}
      var aiDate=aiDataMatch[2]+aiDataMatch[3]+aiDataMatch[4],aiRace=Number(aiDataMatch[5]);
      if(window.__boatAiEscapeTimer){clearInterval(window.__boatAiEscapeTimer);window.__boatAiEscapeTimer=null;if(window.__boatAiEscapeBadge)window.__boatAiEscapeBadge.remove();alert("BOATERS AI自動送信を停止しました。");return;}
      var badge=document.createElement("div");badge.id="boatAiEscapeAutoBadge";badge.style.cssText="position:fixed;z-index:2147483647;top:12px;left:10px;right:10px;padding:12px 14px;border-radius:12px;background:#123b66;color:white;font:600 13px -apple-system,sans-serif;box-shadow:0 3px 14px #0005";
      (document.body||document.documentElement).appendChild(badge);window.__boatAiEscapeBadge=badge;
      var lastSignature="",busy=false;
      function readBoatersMetrics(){
        var output=[],period="不明";
        var periodButtons=Array.prototype.slice.call(document.querySelectorAll("button,[role='tab']"));
        var activePeriod=periodButtons.find(function(el){
          return el.getAttribute("aria-pressed")==="true"||
            el.getAttribute("aria-selected")==="true"||
            /(^|\s)(active|selected)(\s|$)/i.test(String(el.className||""));
        });
        if(activePeriod)period=(activePeriod.innerText||activePeriod.textContent||"").trim().replace(/\s+/g," ").slice(0,30);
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
        // BOATERSの「AI3連対率・枠別勝率」は通常のHTML tableとして表示される。
        // まずtableの直下セルを使って列見出しと6艇の値を対応付ける。
        // ネストしたセルを重複カウントしないため、:scope > th/td を優先する。
        function directCells(row){
          var direct=Array.prototype.slice.call(row.children||[]).filter(function(el){
            return /^(TH|TD)$/.test(el.tagName||"");
          });
          return direct.length?direct:Array.prototype.slice.call(row.querySelectorAll("th,td"));
        }
        function readPercent(cell){
          var raw=norm(cell&&((cell.innerText||cell.textContent)||"")).replace(/,/g,"");
          var match=raw.match(/(\\d+(?:\\.\\d+)?)\\s*%?/);
          if(!match)return null;
          var value=Number(match[1]);
          return Number.isFinite(value)&&value>=0&&value<=100?value:null;
        }
        Array.prototype.slice.call(document.querySelectorAll("table")).forEach(function(table){
          var rows=Array.prototype.slice.call(table.querySelectorAll("tr"));
          var header=-1,columns={};
          rows.forEach(function(row,index){
            var cells=directCells(row),found={};
            cells.forEach(function(cell,col){
              var key=metricKey(cell.innerText||cell.textContent||"");
              if(key)found[key]=col;
            });
            if(Object.keys(found).length>=2){header=index;columns=found;}
          });
          if(header<0)return;
          rows.slice(header+1).forEach(function(row){
            var cells=directCells(row);if(cells.length<3)return;
            var boat=null;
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
            if(Object.keys(item).length>1)output.push(item);
          });
        });
        // tableで値を取れなかった場合はdiv/grid/ARIA形式を調べる。
        var rowSelector="tr,[role='row'],[class*='row'],[class*='Row'],[class*='grid-row'],[class*='GridRow']";
        var cellSelector="th,td,[role='columnheader'],[role='cell'],[role='gridcell'],[class*='cell'],[class*='Cell']";
        var rowNodes=Array.prototype.slice.call(document.querySelectorAll(rowSelector));
        var seenRows=new Set();
        rowNodes=rowNodes.filter(function(row){
          if(seenRows.has(row))return false;seenRows.add(row);
          return row.querySelectorAll(cellSelector).length>=2;
        });
        // ヘッダー行の列位置を見つけ、同じ行構造の艇データを読む。
        var headerIndex=-1,keys={};
        rowNodes.forEach(function(row,index){
          var cells=Array.prototype.slice.call(row.querySelectorAll(cellSelector));
          var found={};
          cells.forEach(function(cell,col){var key=metricKey(cell.textContent||cell.innerText||"");if(key)found[key]=col;});
          if(Object.keys(found).length>=1){headerIndex=index;keys=found;}
        });
        if(headerIndex>=0){
          rowNodes.slice(headerIndex+1).forEach(function(row){
            var cells=Array.prototype.slice.call(row.querySelectorAll(cellSelector));
            if(cells.length<2)return;
            var boatMatch=null;
            for(var bi=0;bi<Math.min(4,cells.length);bi++){
              boatMatch=norm(cells[bi].innerText||cells[bi].textContent||"").match(/^([1-6])(?:号艇)?$/);
              if(boatMatch)break;
            }
            if(!boatMatch)return;
            var item={boat:Number(boatMatch[1])};
            Object.keys(keys).forEach(function(key){
              var cell=cells[keys[key]];if(!cell)return;
              var raw=norm(cell.textContent||cell.innerText||"").replace(/,/g,"");
              var match=raw.match(/(\d+(?:\.\d+)?)%?/);
              if(match){var value=Number(match[1]);if(Number.isFinite(value)&&value>=0&&value<=100)item[key]=value;}
            });
            if(Object.keys(item).length>1)output.push(item);
          });
        }
        // 行要素が使われていない画面向けの予備処理。
        // 各艇の表示ブロック内にあるパーセント値を列順で対応付ける。
        if(!output.length){
          var all=Array.prototype.slice.call(document.querySelectorAll("div,li,section,article"));
          var candidates=all.filter(function(el){
            var text=norm(el.innerText||el.textContent||"");
            return /^([1-6])(?:号艇)?/.test(text)&&/%/.test(text)&&text.length<1200&&el.children.length>=2;
          }).sort(function(a,b){return (a.innerText||"").length-(b.innerText||"").length;});
          var byBoat={};
          candidates.forEach(function(el){
            var text=String(el.innerText||el.textContent||"");
            var head=norm(text).match(/^([1-6])(?:号艇)?/);if(!head)return;
            var vals=(text.match(/\d+(?:\.\d+)?\s*%/g)||[]).map(function(v){return Number(v.replace(/[^0-9.]/g,""));}).filter(function(v){return Number.isFinite(v)&&v>=0&&v<=100;});
            if(vals.length<2)return;
            var item={boat:Number(head[1])};
            // BOATERSの表列順：AI3連対率、3連対率、1着率、2着率、3着率
            ["ai_top3","top3","first","second","third"].forEach(function(key,index){if(vals[index]!==undefined)item[key]=vals[index];});
            if(!byBoat[item.boat]||Object.keys(item).length>Object.keys(byBoat[item.boat]).length)byBoat[item.boat]=item;
          });
          output=Object.keys(byBoat).map(function(k){return byBoat[k];});
        }
        var byBoat={};
        output.forEach(function(item){
          if(!byBoat[item.boat])byBoat[item.boat]=item;
          else Object.keys(item).forEach(function(key){if(key!=="boat")byBoat[item.boat][key]=item[key];});
        });
        var boats=[1,2,3,4,5,6].filter(function(boat){return !!byBoat[boat];}).map(function(boat){return byBoat[boat];});
        var fieldCounts={ai_top3:0,top3:0,first:0,second:0,third:0};
        boats.forEach(function(item){Object.keys(fieldCounts).forEach(function(key){if(item[key]!==undefined)fieldCounts[key]++;});});
        return {period:period,boats:boats,field_counts:fieldCounts};
      }
      function readAndSend(){
        if(busy)return;
        sendKrestivaHeartbeat(aiDate,aiVenue,aiRace,"ai");
        var aiText=(document.body.innerText||"").replace(/\s+/g," ");
        var aiPattern=/([1-6])\s*が\s*[「『]([^」』]+)[」』]\s*の確率\s*今レース\s*(\d+(?:\.\d+)?)\s*%\s*場平均\s*(\d+(?:\.\d+)?)\s*%/g;
        var aiEvents=[],aiMatch;
        while((aiMatch=aiPattern.exec(aiText))!==null)aiEvents.push({boat:Number(aiMatch[1]),method:aiMatch[2].trim(),probability:Number(aiMatch[3]),venue_average:Number(aiMatch[4])});
        // 展開確率が画面から読めない場合でも、連対率テーブルだけ取得できたら保存する。
        var metrics=readBoatersMetrics();
        if(!aiEvents.length&&!(metrics.boats||[]).length){badge.textContent="BOATERS AI待機中：展開予想・連対率データを確認中（30秒ごと）";return;}
        var signature=JSON.stringify({events:aiEvents,metrics:metrics});if(signature===lastSignature){badge.textContent="BOATERS AI送信済み："+aiEvents.length+"項目・連対率 "+(metrics.boats||[]).length+"/6艇";return;}
        busy=true;badge.textContent="BOATERS AI取得・KRESTIVA AIへ送信中…";
        fetch("https://krestiva-ai-staging.onrender.com/api/boaters-ai/safari-import",{method:"POST",mode:"cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify({date:aiDate,venue:aiVenue,race_no:aiRace,events:aiEvents,metrics:metrics,source_url:location.href})})
          .then(async function(response){var body={};try{body=await response.json();}catch(e){}if(!response.ok)throw new Error("サーバーHTTP "+response.status+(body.detail?"："+body.detail:""));return body;})
          .then(function(data){if(!data.accepted)throw new Error("サーバーがAIデータを受理しませんでした");lastSignature=signature;var fc=metrics.field_counts||{};badge.textContent="✓ KRESTIVA AIへ"+(data.persisted?"DB保存済み":"受信済み（DB保存未確認）")+"："+aiEvents.length+"項目・連対率 "+(metrics.boats||[]).length+"/6艇（AI3連対 "+(fc.ai_top3||0)+"・2連対 "+(fc.top2||0)+"・3連対 "+(fc.top3||0)+"・1着 "+(fc.first||0)+"・2着 "+(fc.second||0)+"・3着 "+(fc.third||0)+"）";if(window.__boatAiEscapeTimer){clearInterval(window.__boatAiEscapeTimer);window.__boatAiEscapeTimer=null;}var returnTab=window.__krestivaAutoTab;if(returnTab&&!returnTab.closed){var target="https://krestiva-ai-staging.onrender.com/?tab=ai&date="+encodeURIComponent(aiDataMatch[2]+"-"+aiDataMatch[3]+"-"+aiDataMatch[4])+"&venue="+aiVenue+"&race="+aiRace;try{returnTab.location.replace(target);returnTab.focus();}catch(navError){badge.textContent+=" ／ KRESTIVA AIタブを開けませんでした";}}})
          .catch(function(error){badge.textContent="送信エラー："+error.message+"。30秒後に再試行します。";})
          .finally(function(){busy=false;});
      }
      readAndSend();window.__boatAiEscapeTimer=setInterval(readAndSend,30000);
      badge.textContent="BOATERS AIデータを確認中。取得・送信が完了するとKRESTIVA AIを自動で開きます。";
      return;
    }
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
    var krestivaUrl="https://krestiva-ai-staging.onrender.com/?tab=ai&date="+encodeURIComponent(date.slice(0,4)+"-"+date.slice(4,6)+"-"+date.slice(6,8))+"&venue="+encodeURIComponent(venue)+"&race="+encodeURIComponent(raceNo);
    // Keep the user on the current BOATERS tab; no blank tab is opened.
    var order=[];
    for(var first=1;first<=6;first++)for(var second=1;second<=6;second++)if(second!==first)
      for(var third=1;third<=6;third++)if(third!==first&&third!==second)order.push(first+"-"+second+"-"+third);
    function numericCells(row){
      return Array.prototype.slice.call(row.querySelectorAll("td,th")).map(function(cell){
        var raw=(cell.textContent||"").replace(/,/g,"").replace(/倍/g,"").trim();
        return {cell:cell,value:/^\d+(?:\.\d+)?$/.test(raw)?Number(raw):null};
      }).filter(function(x){return x.value!==null;});
    }
    function extract(doc,quiet){
      var odds={},chakraCellFailure=null;
      var boatersCells=Array.prototype.slice.call(doc.querySelectorAll("div.chakra-stack"));
      if(boatersCells.length===120){
        var missing=[],cellFailure=null;
        boatersCells.forEach(function(cell,i){
          var raw=(cell.textContent||cell.innerText||"").replace(/,/g,"").replace(/倍/g,"").trim();
          if(/欠場/.test(raw)){
            var scratchLabel=raw.match(/^\s*([1-6])\s*(?:\n\s*)+欠場\s*$/);
            if(!scratchLabel){cellFailure="組合せ"+order[i]+"の欠場表示形式を確認できません: "+raw.replace(/\s+/g," ");return;}
            var labelledBoat=Number(scratchLabel[1]);
            if(order[i].split("-").indexOf(String(labelledBoat))<0){cellFailure="組合せ"+order[i]+"と欠場艇表示"+labelledBoat+"が一致しません";return;}
            missing.push(order[i]);return;
          }
          // A Chakra cell may contain a lane label plus its odds, e.g. "4\\n2662.0".
          // Use the final numeric token as the odds instead of rejecting the whole cell.
          var numericTokens=raw.match(/\d+(?:\.\d+)?/g)||[];
          if(!numericTokens.length){cellFailure="組合せ"+order[i]+"のオッズ数値がありません / DOM表示="+raw.replace(/\s+/g," ").slice(0,120);return;}
          var value=Number(numericTokens[numericTokens.length-1]);
          if(!Number.isFinite(value)||value<1){cellFailure="組合せ"+order[i]+"のオッズ不正 / DOM表示="+raw.replace(/\s+/g," ").slice(0,120);return;}
          odds[order[i]]=value;
        });
        if(!cellFailure){
          if(missing.length===120){
            cellFailure="120セルすべてが欠場表示で数値オッズが0点です。欠場艇を特定できないため送信を停止しました。";
          }else{
            var scratched=[1,2,3,4,5,6].filter(function(boat){return order.every(function(ticket,i){return ticket.split("-").indexOf(String(boat))<0||missing.indexOf(ticket)>=0;});});
            var expectedMissing=order.filter(function(ticket){return ticket.split("-").some(function(lane){return scratched.indexOf(Number(lane))>=0;});});
            var activeBoats=[1,2,3,4,5,6].filter(function(boat){return scratched.indexOf(boat)<0;});
            if(activeBoats.length<3)cellFailure="欠場判定後の出走艇が3艇未満です。表示構造を再確認してください";
            else if(expectedMissing.length!==missing.length||expectedMissing.some(function(ticket){return missing.indexOf(ticket)<0;}))cellFailure="欠場表示と120通りの組合せが一致しません";
            else{Object.defineProperty(odds,"__scratched_boats",{value:scratched,enumerable:false});return odds;}
          }
        }
        // A positional Chakra cell can be blank while the same odds are still
        // present in the accessible table/leaf DOM. Do not fail early: let the
        // independently validated 120-value and 30-row parsers below try.
        // Every fallback still requires a complete, exact count before sending.
        if(cellFailure) chakraCellFailure = cellFailure;
      }
      var direct=Array.prototype.slice.call(doc.querySelectorAll("td.oddsPoint,[class*='odds-point'],[data-odds]"));
      var directValues=direct.map(function(el){var v=Number((el.textContent||el.getAttribute("data-odds")||"").replace(/,/g,"").replace(/倍/g,"").trim());return v;}).filter(function(v){return Number.isFinite(v)&&v>=1;});
      if(directValues.length===120){
        order.forEach(function(ticket,i){odds[ticket]=directValues[i];});return odds;
      }
      // BOATERS renders the 120 trifecta odds as numeric buttons, not table cells.
      // The verified DOM order is first boat -> second boat -> remaining third boats.
      var buttonValues=Array.prototype.slice.call(doc.querySelectorAll("button")).map(function(el){
        var raw=(el.textContent||el.getAttribute("data-odds")||"").replace(/,/g,"").replace(/倍/g,"").trim();
        return /^\d+(?:\.\d+)?$/.test(raw)?Number(raw):null;
      }).filter(function(v){return v!==null&&Number.isFinite(v)&&v>=1;});
      if(buttonValues.length===120){
        order.forEach(function(ticket,i){odds[ticket]=buttonValues[i];});
        if(Object.keys(odds).length===120)return odds;
      }
      // Some BOATERS layouts render one odds value in each Chakra stack, with
      // one value not represented by a button. Use the 120 numeric leaf nodes.
      var leafValues=Array.prototype.slice.call(doc.querySelectorAll("body *")).filter(function(el){
        if(el.children.length)return false;
        var raw=(el.textContent||"").replace(/,/g,"").replace(/倍/g,"").trim();
        return /^\d+(?:\.\d+)?$/.test(raw)&&Number(raw)>=1;
      }).map(function(el){return Number((el.textContent||"").replace(/,/g,"").replace(/倍/g,"").trim());});
      if(leafValues.length===120){
        order.forEach(function(ticket,i){odds[ticket]=leafValues[i];});
        if(Object.keys(odds).length===120)return odds;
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
      function numberText(el){
        return (el.textContent||el.getAttribute("data-odds")||"").replace(/,/g,"").replace(/倍/g,"").trim();
      }
      var numericButtons=Array.prototype.slice.call(doc.querySelectorAll("button")).map(function(el){
        return {el:el,value:numberText(el)};
      }).filter(function(x){return /^\d+(?:\.\d+)?$/.test(x.value)&&Number(x.value)>=1;});
      var parentCounts={};
      leafNumbers.forEach(function(el){
        var p=el.parentElement,key=p?classLabel(p):"no-parent";
        parentCounts[key]=(parentCounts[key]||0)+1;
      });
      var parentSummary=Object.keys(parentCounts).sort(function(a,b){return parentCounts[b]-parentCounts[a];}).slice(0,12).map(function(k){return k+" x"+parentCounts[k];}).join("\n");
      var groups={},groupOrder=[];
      numericButtons.forEach(function(x){
        var p=x.el.parentElement,key=p?classLabel(p):"no-parent";
        if(!groups[key]){groups[key]=0;groupOrder.push(key);}
        groups[key]++;
      });
      var buttonGroups=groupOrder.map(function(k){return k+" x"+groups[k];}).join("\n");
      var sequence=[];
      numericButtons.forEach(function(x,i){sequence.push((i+1)+":"+x.value);});
      var sequenceLines=[];
      for(var si=0;si<sequence.length;si+=12)sequenceLines.push(sequence.slice(si,si+12).join("  "));
      var ancestry=numericButtons.slice(0,12).map(function(x,i){
        var chain=[],node=x.el;
        for(var depth=0;node&&depth<5;depth++,node=node.parentElement)chain.push(classLabel(node));
        return (i+1)+":"+x.value+" | "+chain.join(" > ");
      }).join("\n");
      if(quiet)throw new Error("再取得ページから完全な120点を抽出できません（BOATERSの画面構成または読み込みを確認してください）"+(chakraCellFailure?"。"+chakraCellFailure:""));
      var stackSample=boatersCells.slice(0,24).map(function(el,i){return (i+1)+":"+((el.innerText||el.textContent||"").replace(/\s+/g," ").trim().slice(0,60));}).join("\n");
      var report="BOATERS DOM診断 "+BOOKMARKLET_VERSION+"\nURL="+location.href+"\ntable="+tables.length+" tr="+allRows+" td/th="+allCells+" 数字要素="+leafNumbers.length+"\n数字button="+numericButtons.length+"\n【120セル先頭24件】\n"+stackSample+"\n【数字要素の親】\n"+parentSummary+"\n【数字buttonの親別件数】\n"+buttonGroups+"\n【数字buttonの順番】\n"+sequenceLines.join("\n")+"\n【先頭12個の親階層】\n"+ancestry;
      var panel=document.createElement("textarea");panel.value=report;panel.setAttribute("readonly","readonly");
      panel.style.cssText="position:fixed;z-index:2147483647;inset:8px;width:calc(100% - 32px);height:70vh;background:#111;color:#fff;border:2px solid #fbbf24;border-radius:12px;padding:12px;font:12px monospace;white-space:pre;overflow:auto";
      // Always show diagnostics on the live BOATERS tab, even when parsing a detached freshDoc.
      (window.document.body||window.document.documentElement).appendChild(panel);panel.focus();panel.scrollTop=0;panel.setSelectionRange(0,0);
      throw new Error("BOATERSの表示構造を診断しました。画面上のDOM診断件数を確認してください。");
    }
    var badge=document.createElement("div");badge.id="boatAiOddsAutoBadge";
    badge.style.cssText="position:fixed;z-index:2147483647;top:8px;left:8px;right:8px;padding:10px 12px;border-radius:10px;background:#064e3b;color:white;font:14px -apple-system,sans-serif;box-shadow:0 2px 10px #0005";
    badge.textContent="KRESTIVA AI：BOATERSオッズを解析中…";(document.body||document.documentElement).appendChild(badge);
    var appLink=document.createElement("button");
    appLink.type="button";
    appLink.textContent="最新120点を取得・KRESTIVA AIへ保存";
    var latestOddsPrepared=false;
    function markLatestOddsPrepared(){
      latestOddsPrepared=true;
      appLink.textContent="✓ 保存完了｜KRESTIVA AIのAI予想を開く";
      appLink.style.background="#16a34a";
      appLink.style.color="#ffffff";
      appLink.disabled=false;
      badge.textContent="KRESTIVA AI：最新120/120点をDB保存確認済み。下のボタンで同じレースのAI予想を開けます（BOATERS画面はこのまま残ります）。";
      // 手動再取得で成功した場合も、成功後は自動更新監視へ移行する。
      var closingNow=/締切時オッズ/.test((document.body&&document.body.textContent)||"");
      if(closingNow)stopClosingAutoPoll();
      else if(!window.__boatAiOddsTimer)window.__boatAiOddsTimer=setInterval(function(){
        if(!document.hidden&&!pollBusy)pollFreshPage();
      },30000);
    }
    appLink.addEventListener("click",function(){
      if(latestOddsPrepared){window.open(krestivaUrl,"_blank","noopener");return;}
      if(pollBusy){
        badge.textContent="KRESTIVA AI：最新オッズを取得中です。完了までお待ちください。";
        return;
      }
      appLink.textContent="最新120点を取得・保存中…";
      appLink.disabled=true;
      pollFreshPage(function(){markLatestOddsPrepared();},function(error){
        appLink.textContent="最新120点を再取得・保存";
        appLink.disabled=false;
        alert("最新120点を保存できませんでした："+(error&&error.message?error.message:"取得失敗")+"。BOATERS画面を確認してください。");
      });
    });
    appLink.style.cssText="position:fixed;z-index:2147483647;top:62px;left:8px;right:8px;display:block;padding:13px 14px;border:0;border-radius:10px;background:#fbbf24;color:#111827;text-align:center;font:600 15px -apple-system,sans-serif;box-shadow:0 2px 10px #0005";
    (document.body||document.documentElement).appendChild(appLink);
    function readOddsUpdateTime(pageDoc){
      var docs=[pageDoc,document].filter(function(doc,index,list){return doc&&list.indexOf(doc)===index;});
      var patterns=[
        /オッズ\s*更新\s*時刻\s*[：:]?\s*(\d{1,2})\s*[:：]\s*(\d{2})/,
        /更新\s*時刻\s*[：:]\s*(\d{1,2})\s*[:：]\s*(\d{2})/
      ];
      for(var di=0;di<docs.length;di++){
        var doc=docs[di];
        var text=((doc.body&&(doc.body.innerText||doc.body.textContent))||"").replace(/[\u00a0\u3000]/g," ");
        for(var pi=0;pi<patterns.length;pi++){
          var match=text.match(patterns[pi]);
          if(match){
            var hh=Number(match[1]),mm=Number(match[2]);
            if(hh>=0&&hh<=23&&mm>=0&&mm<=59)return {hour:hh,minute:mm,label:String(hh).padStart(2,"0")+":"+String(mm).padStart(2,"0")};
          }
        }
      }
      return null;
    }
    function getOddsUpdateLabel(pageDoc){
      var stamp=readOddsUpdateTime(pageDoc);
      return stamp?"BOATERS更新 "+stamp.label:"BOATERS更新時刻不明";
    }
    function verifyServerPersistence(maxAttempts){
      var attempt=0;
      function check(){
        attempt++;
        var url="https://krestiva-ai-staging.onrender.com/api/odds/safari-persistence-status/"+venue+"/"+raceNo+"?race_date="+encodeURIComponent(date);
        return fetch(url,{method:"GET",mode:"cors",cache:"no-store"})
          .then(function(response){if(!response.ok)throw new Error("保存確認HTTP "+response.status);return response.json();})
          .then(function(status){
            if(status&&status.snapshot_saved===true&&Number(status.odds_count||0)>=1)return status;
            if(attempt>=maxAttempts)throw new Error("サーバーDBへの保存完了を確認できません（"+(status&&status.status||"状態不明")+"）");
            return new Promise(function(resolve){setTimeout(resolve,1200);}).then(check);
          });
      }
      return check();
    }
    function send(odds,label,pageDoc){
      var count=Object.keys(odds).length;
      var capturedAt=new Date().toISOString();
      var sourceDoc=pageDoc||document;
      var pageText=(sourceDoc.body&&sourceDoc.body.textContent)||"";
      var captureStage="";
      try{captureStage=sessionStorage.getItem("krestiva-boaters-capture-stage:"+location.pathname)||"";}catch(e){}
      var isClosing=captureStage==="final"?true:(captureStage==="first"?false:/締切時オッズ/.test(pageText));
      var timeStamp=readOddsUpdateTime(sourceDoc);
      var oddsUpdatedAt=null;
      if(timeStamp){
        oddsUpdatedAt=date.slice(0,4)+"-"+date.slice(4,6)+"-"+date.slice(6,8)+"T"+String(timeStamp.hour).padStart(2,"0")+":"+String(timeStamp.minute).padStart(2,"0")+":00+09:00";
      }
      var oddsPhase=isClosing?"closing":"live";
      var scratchedBoats=odds.__scratched_boats||[];
      var payload={date:date,venue:venue,race_no:raceNo,odds:odds,scratched_boats:scratchedBoats,source:source,captured_at:capturedAt,odds_updated_at:oddsUpdatedAt,odds_phase:oddsPhase};
      return fetch("https://krestiva-ai-staging.onrender.com/api/odds/safari-import",{
        method:"POST",mode:"cors",headers:{"Content-Type":"text/plain;charset=UTF-8"},body:JSON.stringify(payload)
      }).then(function(response){
        if(!response.ok)throw new Error("サーバーHTTP "+response.status);
        return response.json();
      }).then(function(result){
        if(!result.accepted)throw new Error("サーバーが受理しませんでした");
        if(result.snapshot_persisted!==true&&result.persistence!=="saved_before_response"&&result.persistence_queued!==true)throw new Error("サーバー受付後のDB保存完了を確認できません。");
        badge.textContent="KRESTIVA AI："+count+"/120点・サーバーDB保存確認中…";
        return verifyServerPersistence(10).then(function(status){
          var todayTokyo=new Intl.DateTimeFormat("en-CA",{timeZone:"Asia/Tokyo",year:"numeric",month:"2-digit",day:"2-digit"}).format(new Date()).replace(/-/g,"");
          var historical=String(payload.date)!==todayTokyo;
          var watch=result.server_watch_registered?"サーバー監視登録済み":(historical?"過去データ・自動監視対象外":"サーバー監視登録待ち");
          badge.textContent="KRESTIVA AI："+count+"/120点・DB保存確認済み・"+getOddsUpdateLabel(sourceDoc)+"・"+watch;
          return status;
        });
      });
    }
    var lastSentSignature="";
    var lastSentPhase="";
    var pollBusy=false;
    function stopClosingAutoPoll(){
      if(window.__boatAiOddsTimer){
        clearInterval(window.__boatAiOddsTimer);
        window.__boatAiOddsTimer=null;
      }
    }
    function signature(odds){
      return order.map(function(ticket){return ticket+"="+odds[ticket];}).join("|");
    }
    function sigValue(ticket,signatureText){
      var prefix=ticket+"=";
      var start=signatureText.indexOf(prefix);
      if(start<0)return "";
      var end=signatureText.indexOf("|",start);
      return signatureText.slice(start+prefix.length,end<0?undefined:end);
    }
    function sendCurrent(doc){
      try{
        var odds=extract(doc||document);
        if(!Object.keys(odds).length)throw new Error("数値オッズがありません");
        var sig=signature(odds);
        var pageText=((doc||document).body&&(doc||document).body.textContent)||"";
        var phase=/締切時オッズ/.test(pageText)?"closing":"live";
        if(sig===lastSentSignature&&phase===lastSentPhase){
          badge.textContent="KRESTIVA AI：オッズ・締切区分ともに変化なし。重複保存を停止中・"+getOddsUpdateLabel(doc||document);
          return Promise.resolve(false);
        }
        return send(odds,"BOATERS Safariリアルタイム連携",doc||document).then(function(){
          lastSentSignature=sig;
          lastSentPhase=phase;
          badge.textContent="KRESTIVA AI："+Object.keys(odds).length+"/120点送信済み・"+getOddsUpdateLabel(doc||document)+"・送信 "+new Date().toLocaleTimeString();
        });
      }catch(e){
        badge.textContent="KRESTIVA AI：取得失敗 "+e.message;
        return Promise.reject(e);
      }
    }
    function pollFreshPage(onSuccess,onFailure){
      if(pollBusy){if(onFailure)onFailure(new Error("最新オッズ取得処理が実行中です"));return;}
      sendKrestivaHeartbeat(date,venue,raceNo,"odds");
      pollBusy=true;
      badge.textContent="KRESTIVA AI：表示中のBOATERS画面から最新120点を確認中…";
      var started=Date.now(),checkTimer=null,finished=false,lastStableSignature="",stableCount=0;
      function finish(message,isError,error){
        if(finished)return;
        finished=true;
        if(checkTimer)clearInterval(checkTimer);
        pollBusy=false;
        if(message)badge.textContent=message;
        if(isError){if(onFailure)onFailure(error||new Error(message||"最新オッズ取得に失敗しました"));}
        else {markLatestOddsPrepared();if(onSuccess)onSuccess(true);}
      }
      function checkCurrentPage(){
        if(finished)return;
        try{
          var odds=extract(document,true);
          if(!Object.keys(odds).length){
            if(Date.now()-started>10000)finish("KRESTIVA AI：表示中の画面から有効オッズを確認できません。オッズ表を表示してください。",true,new Error("表示中の画面で有効オッズを確認できませんでした"));
            return;
          }
          var sig=signature(odds);
          if(sig===lastStableSignature)stableCount++;else{lastStableSignature=sig;stableCount=1;}
          if(stableCount<2)return;
          if(checkTimer)clearInterval(checkTimer);
          var pageText=(document.body&&document.body.textContent)||"";
          var phase=/締切時オッズ/.test(pageText)?"closing":"live";
          var oddsChanged=sig!==lastSentSignature;
          var phaseChanged=phase!==lastSentPhase;
          var changed=oddsChanged||phaseChanged;
          var changedCount=lastSentSignature?order.filter(function(ticket){return sigValue(ticket,sig)!==sigValue(ticket,lastSentSignature);}).length:0;
          if(!changed){
            // A local signature is not proof that the server has the snapshot.
            // Re-send a complete 120-point set and wait for server persistence
            // before showing a success state.
            badge.textContent="KRESTIVA AI：表示内容に変化なし。サーバー保存状態を再確認中…";
            send(odds,"BOATERS Safari再確認",document).then(function(){
              if(phase==="closing")stopClosingAutoPoll();
              finish(phase==="closing"
                ?"KRESTIVA AI：締切時オッズ120/120点を再確認・保存しました。"
                :"KRESTIVA AI：120/120点をサーバー再確認・保存しました（変動なし）・"+getOddsUpdateLabel(document),false);
            }).catch(function(e){finish("KRESTIVA AI：120点は確認できましたが、サーバー保存を確認できません："+e.message,true,e);});
            return;
          }
          badge.textContent="KRESTIVA AI："+(phaseChanged&&!oddsChanged?"締切区分の変更を含む最新120点を保存中…":"表示中の最新120点を保存中…");
          send(odds,"BOATERS Safari表示画面",document).then(function(){
            lastSentSignature=sig;
            lastSentPhase=phase;
            if(phase==="closing")stopClosingAutoPoll();
            finish(phase==="closing"
              ?"KRESTIVA AI：締切時オッズ120/120点を保存済み。自動取得を停止しました。"
              :"KRESTIVA AI：最新120/120点保存済み・変更"+changedCount+"点・"+getOddsUpdateLabel(document),false);
          }).catch(function(e){finish("KRESTIVA AI：最新オッズ送信失敗 "+e.message,true,e);});
        }catch(e){
          var elapsed=Math.floor((Date.now()-started)/1000);
          var numericButtons=Array.prototype.filter.call(document.querySelectorAll("button"),function(x){
            return /^\d+(?:\.\d+)?$/.test((x.textContent||"").replace(/,/g,"").replace(/倍/g,"").trim());
          }).length;
          var numericLeaves=Array.prototype.filter.call(document.querySelectorAll("body *"),function(x){
            if(x.children.length)return false;
            var t=(x.textContent||"").replace(/,/g,"").replace(/倍/g,"").trim();
            return /^\d+(?:\.\d+)?$/.test(t)&&Number(t)>=1;
          }).length;
          var detail="DOM診断 Chakra="+document.querySelectorAll("div.chakra-stack.css-130bjmo").length+
            " / 数字button="+numericButtons+" / 数字leaf="+numericLeaves+
            " / table="+document.querySelectorAll("table").length+" / td="+document.querySelectorAll("td").length;
          var reason=String(e&&e.message||e).slice(0,85);
          badge.textContent="KRESTIVA AI：120点解析失敗（"+elapsed+"秒）／"+reason+"／"+detail;
          if(Date.now()-started>8000)finish("KRESTIVA AI：オッズ表を解析できません："+reason+"／"+detail,true,new Error(reason+"／"+detail));
        }
      }
      checkCurrentPage();
      if(!finished)checkTimer=setInterval(checkCurrentPage,180);
      setTimeout(function(){
        if(!finished)finish("KRESTIVA AI：10秒以内に最新120点を確認できません。オッズ表を表示してください。",true,new Error("最新120点を確認できませんでした"));
      },10000);
    }

        // Keep retrying the first automatic capture while BOATERS finishes rendering.
    badge.textContent="KRESTIVA AI：3連単120点の表示を確認中…確認でき次第、自動保存します。";
    appLink.textContent="120点を自動確認・保存中…";
    appLink.disabled=true;
    var initialAutoRetryStarted=Date.now();
    var initialAutoRetryTimer=null;
    function startInitialAutoPoll(){
      if(latestOddsPrepared||pollBusy)return;
      pollFreshPage(function(){
        var closingNow=/締切時オッズ/.test((document.body&&document.body.textContent)||"");
        if(closingNow)stopClosingAutoPoll();
        else if(!window.__boatAiOddsTimer)window.__boatAiOddsTimer=setInterval(function(){pollFreshPage();},30000);
        badge.textContent=closingNow
          ?"KRESTIVA AI：締切時オッズ120/120点を自動保存しました。自動取得を停止しました。"
          :"KRESTIVA AI：最新120/120点を自動保存しました。Safariの戻るボタンでオッズ画面へ戻ってください。";
      },function(error){
        var reason=String(error&&error.message||"取得失敗").slice(0,220);
        if(Date.now()-initialAutoRetryStarted<300000){
          badge.textContent="KRESTIVA AI：120点を取得できません。原因："+reason+"／自動再確認中";
          appLink.textContent="取得診断を確認・再試行中…";
          appLink.disabled=true;
          if(initialAutoRetryTimer)clearTimeout(initialAutoRetryTimer);
          initialAutoRetryTimer=setTimeout(function(){initialAutoRetryTimer=null;startInitialAutoPoll();},5000);
          return;
        }
        appLink.textContent="最新120点を再取得・保存";
        appLink.disabled=false;
        badge.textContent="KRESTIVA AI：5分間の自動取得で120点を確認できませんでした。オッズ表が表示されたら再取得ボタンを利用できます。";
      });
    }
    // iOS Safariでバックグラウンド中にタイマーが抑制された場合、復帰時に即再確認する。
    function resumeInitialAutoPoll(){
      if(document.hidden||latestOddsPrepared||pollBusy)return;
      if(initialAutoRetryTimer){clearTimeout(initialAutoRetryTimer);initialAutoRetryTimer=null;}
      startInitialAutoPoll();
    }
    document.addEventListener("visibilitychange",resumeInitialAutoPoll);
    window.addEventListener("pageshow",resumeInitialAutoPoll);
    startInitialAutoPoll();
  }catch(e){alert("オッズ取込エラー："+e.message);}
})();
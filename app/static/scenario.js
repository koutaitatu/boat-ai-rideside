(()=>{
const $=id=>document.getElementById(id);
const esc=v=>String(v??"—").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const pct=v=>{const n=Number(v);return Number.isFinite(n)?n.toFixed(1)+"%":"—"};
const laneColors=["#eef2f7","#222222","#c83d38","#2867bd","#f4df45","#399b82"];
let requestNo=0;
let latestScenarioBoats=[];
async function fetchJson(url,ms){
 const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),ms);
 try{const r=await fetch(url,{cache:"no-store",signal:controller.signal});const d=await r.json();if(!r.ok)throw new Error(d.detail||"HTTP "+r.status);return d}
 finally{clearTimeout(timer)}
}
function renderBoats(boats,preview={},rates={}){
 latestScenarioBoats=Array.isArray(boats)?boats:[];
 $("scenarioBoats").innerHTML=boats.length?boats.map(b=>{
  const n=Number(b.boat),p=preview[String(n)]||preview[n]||{},st=rates[String(n)]||rates[n]||{};
  const course=b.course_number??p.course_number,ex=b.exhibition_time??p.exhibition_time,start=b.start_timing??p.start_timing;
  return '<article class="scenario-boat"><span class="scenario-lane lane-number-'+n+'" style="background:'+laneColors[n-1]+';color:'+(n===1||n===5?'#172033':'#fff')+'!important'+'">'+n+'</span><div class="scenario-boat-main"><strong>'+esc(b.racer||"選手名未取得")+'</strong><small>進入 '+esc(course==null?"未取得":course+"コース")+'｜展示 '+esc(ex==null?"未取得":Number(ex).toFixed(2))+'｜ST '+esc(start==null?"未取得":Number(start).toFixed(2))+'</small><small>全国2連対率 '+esc(st.national_top2_rate==null?"未取得":pct(st.national_top2_rate))+'</small></div></article>';
 }).join(""):'<div class="scenario-empty">出走表データがまだありません。</div>';
 const sorted=boats.map(b=>({boat:Number(b.boat),course:Number(b.course_number??preview[String(b.boat)]?.course_number??b.boat),st:Number(b.start_timing??preview[String(b.boat)]?.start_timing),time:Number(b.exhibition_time??preview[String(b.boat)]?.exhibition_time)}));
 const parts=[];
 if(sorted.length)parts.push("進入順："+sorted.slice().sort((a,b)=>a.course-b.course).map(x=>x.boat+"号艇").join(" → "));
 const times=sorted.filter(x=>Number.isFinite(x.time)&&x.time>0).sort((a,b)=>a.time-b.time);
 if(times.length)parts.push("展示最速："+times[0].boat+"号艇（"+times[0].time.toFixed(2)+"）");
 const sts=sorted.filter(x=>Number.isFinite(x.st)&&x.st>=0).sort((a,b)=>a.st-b.st);
 if(sts.length)parts.push("ST最速："+sts[0].boat+"号艇（"+sts[0].st.toFixed(2)+"）");
 $("scenarioSummary").textContent=parts.length?parts.join("。")+"。":"展示・ST・進入データが未取得です。";
}
function renderAi(ai,error){
 const events=Array.isArray(ai?.events)?ai.events:[];
 const metrics=ai?.metrics||{};
 $("scenarioEvents").innerHTML=events.length?events.map(x=>{
  const label=(x.boat==null?"":Number(x.boat)+"号艇 ")+(x.method||"決まり手");
  return '<div class="scenario-event"><strong>'+esc(label)+'</strong><div><b>'+esc(x.probability==null?"—":pct(x.probability))+'</b>'+(x.venue_average==null?"":'<small>場平均 '+esc(pct(x.venue_average))+'</small>')+'</div></div>';
 }).join(""):'<div class="scenario-empty">'+esc(error||"BOATERS AI展開データはまだ受信していません。")+'</div>';
 if(Array.isArray(metrics.boats)&&metrics.boats.length){
  $("scenarioEvents").insertAdjacentHTML("beforeend",'<h4 class="scenario-metrics-title">BOATERS AI連対率・着順率（'+esc(metrics.period||"集計期間不明")+'）</h4><div class="scenario-metrics-grid">'+metrics.boats.map(x=>'<article class="scenario-metrics-boat"><strong><span class="scenario-metrics-lane lane-number-'+Number(x.boat)+'">'+esc(Number(x.boat))+'号艇</span></strong><span>'+[['ai_top3','AI3連対率'],['top3','3連対率'],['first','1着率'],['second','2着率'],['third','3着率']].filter(([k])=>x[k]!=null).map(([k,l])=>'<span class="scenario-metric-value"><small>'+esc(l)+'</small><b>'+esc(pct(x[k]))+'</b></span>').join("")+'</span></article>').join("")+'</div>');
 }
 if(ai?.result_comparison){const c=ai.result_comparison;const t=c.available?('確定結果との照合：'+(c.winner_match?'一致':'不一致')+'｜予測 '+c.predicted_boat+'号艇 '+(c.predicted_method||'')+' '+pct(c.predicted_probability)+'／実際 '+c.actual_winner+'号艇｜着順 '+(c.actual_order||[]).join('-')):(c.note||'結果取得後に照合します。');$("scenarioEvents").insertAdjacentHTML("beforeend",'<div class="scenario-comparison">'+esc(t)+'</div>')}
}
window.loadScenarioPrediction=async function(force=false){
 const id=++requestNo,venue=$("venue")?.value||"14",race=$("race")?.value||"1";
 const raw=typeof selectedRaceDate==="function"?selectedRaceDate():"",date=String(raw).replace(/-/g,"");
 const venueLabel=(typeof venueNames!=="undefined"&&venueNames[venue])||("場コード"+venue);
 const refreshButton=$("scenarioRefreshButton"),statusNode=$("scenarioStatus"),boatsNode=$("scenarioBoats");
 $("scenarioRaceTitle").textContent=venueLabel+"｜"+race+"R";
 $("scenarioRaceDate").textContent=date?date.slice(0,4)+"年"+Number(date.slice(4,6))+"月"+Number(date.slice(6,8))+"日":"開催日未設定";
 if(refreshButton)refreshButton.disabled=true;
 let cached=[];
 try{if(typeof raceData==="function")cached=raceData()?.boats||[]}catch(_){}
 const hasCached=Array.isArray(cached)&&cached.length>0;
 const cachedUsable=hasCached&&cached.some(b=>b.racer||b.exhibition_time!=null||b.start_timing!=null);
 if(cachedUsable){
  renderBoats(cached,{},typeof boatersEntryRates!=="undefined"?boatersEntryRates:{});
  statusNode.textContent="保存済み出走表を先に表示しました。最新情報を確認中…";
 }else{
  boatsNode.innerHTML='<div class="scenario-empty">出走表を確認しています…</div>';
  statusNode.textContent="最新の出走表を確認中…（最大15秒）";
 }
 $("scenarioEvents").innerHTML='<div class="scenario-empty">BOATERS展開データを確認しています…</div>';
 const liveUrl="/api/live/"+encodeURIComponent(venue)+"/"+encodeURIComponent(race)+"?date="+encodeURIComponent(date)+"&refresh="+(force?"true":"false");
 const aiUrl="/api/boaters-ai/"+encodeURIComponent(venue)+"/"+encodeURIComponent(race)+"?race_date="+encodeURIComponent(date);
 try{
  const [liveResult,aiResult]=await Promise.allSettled([fetchJson(liveUrl,15000),fetchJson(aiUrl,8000)]);
  if(id!==requestNo)return;
  let liveOk=false,displayedCount=0;
  if(liveResult.status==="fulfilled"){
   const live=liveResult.value,boats=live?.race?.boats||[];
   if(boats.length){renderBoats(boats,live.preview?.racers||{},live.boaters_entry_stats?.data||{});liveOk=true;displayedCount=boats.length;}
   else if(cachedUsable){renderBoats(cached,{},typeof boatersEntryRates!=="undefined"?boatersEntryRates:{});displayedCount=cached.length;}
   else{boatsNode.innerHTML='<div class="scenario-empty">出走表データが見つかりません。対象レース・日付を確認して再取得してください。</div>';}
  }else if(cachedUsable){
   renderBoats(cached,{},typeof boatersEntryRates!=="undefined"?boatersEntryRates:{});displayedCount=cached.length;
  }else{
   const detail=String(liveResult.reason?.message||"取得元に接続できませんでした。");
   boatsNode.innerHTML='<div class="scenario-empty">出走表を取得できませんでした。'+esc(detail)+'<br>取得元の復旧後、更新ボタンで再試行してください。</div>';
  }
  let ai=null;
  if(aiResult.status==="fulfilled"&&aiResult.value?.available)ai=aiResult.value;
  renderAi(ai,aiResult.status==="rejected"?"BOATERS AIデータを取得できませんでした。時間をおいて再試行してください。":"BOATERS AI展開データは未受信です。");
  const same=venue===$("venue")?.value&&race===$("race")?.value&&date===String(typeof selectedRaceDate==="function"?selectedRaceDate():"").replace(/-/g,"");
  if(!same)return;
  const liveError=liveResult.status==="rejected"?String(liveResult.reason?.message||"取得エラー"):"";
  const count=liveOk?displayedCount:(cachedUsable?displayedCount:0);
  statusNode.textContent="確認終了｜出走表 "+count+"/6艇｜"+(liveOk?"最新情報":"保存済みデータ／取得元エラー")+"｜BOATERS展開データ "+(ai?"受信済み":"未受信")+(liveError?"｜理由："+liveError:"");
 }catch(error){
  if(id!==requestNo)return;
  boatsNode.innerHTML='<div class="scenario-empty">取得処理を終了しました。'+esc(error?.message||String(error))+'<br>更新ボタンから再試行できます。</div>';
  statusNode.textContent="取得エラー｜処理を終了しました。画面が取得中のまま残らないようにしました。";
 }finally{
  if(id===requestNo&&refreshButton)refreshButton.disabled=false;
 }
};
window.runScenarioSimulator=async function(){
 const boats=latestScenarioBoats;
 const status=$("scenarioWhatIfStatus"),results=$("scenarioWhatIfResults"),button=$("scenarioWhatIfRun");
 if(!Array.isArray(boats)||boats.length!==6){
  status.textContent="6艇分の出走データが揃っていません。先に「展開データを更新」してください。";
  return;
 }
 const target=Number($("scenarioWhatIfBoat")?.value||1);
 const exhibitionDelta=Number($("scenarioWhatIfEx")?.value||0);
 const startTimingDelta=Number($("scenarioWhatIfSt")?.value||0);
 if(!boats.some(b=>Number(b.boat)===target)){
  status.textContent="対象艇のデータが見つかりません。";
  return;
 }
 button.disabled=true;status.textContent="新AI v2で仮定条件を計算しています…";results.innerHTML="";
 try{
  const response=await fetch("/api/scenario-simulator",{method:"POST",headers:{"Content-Type":"application/json"},cache:"no-store",body:JSON.stringify({boats,target_boat:target,exhibition_delta:exhibitionDelta,start_timing_delta:startTimingDelta})});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||"HTTP "+response.status);
  const base=new Map((data.baseline||[]).map((x,i)=>[Number(x.boat),i+1]));
  const simulated=new Map((data.simulated||[]).map((x,i)=>[Number(x.boat),i+1]));
  const rows=(data.rank_changes||[]).map(x=>{
   const delta=Number(x.rank_change),label=delta>0?"↑ "+delta+"位上昇":delta<0?"↓ "+Math.abs(delta)+"位下降":"変化なし";
   const color=delta>0?"#087443":delta<0?"#b42318":"#52647a";
   return '<div style="display:grid;grid-template-columns:42px 1fr auto;gap:8px;align-items:center;padding:9px;border-bottom:1px solid #d8e2ee;background:#fff;color:#172b46"><strong>'+Number(x.boat)+'号艇</strong><span>順位 '+base.get(Number(x.boat))+'位 → <b>'+simulated.get(Number(x.boat))+'位</b></span><b style="color:'+color+'">'+label+'</b></div>';
  }).join("");
  const applied=(data.applied_fields||[]).join("・")||"なし";
  const skipped=(data.skipped_fields||[]).map(esc).join("<br>");
  results.innerHTML='<div style="border:1px solid #b8cbe0;border-radius:11px;overflow:hidden"><div style="padding:10px;background:#eaf2fb;color:#173b64;font-weight:850">08-03-5｜新AI v2 順位変化｜対象 '+target+'号艇</div>'+rows+'</div><p style="font-size:12px;line-height:1.65;color:#42566e;margin:8px 0">適用項目：'+esc(applied)+(skipped?'<br>未適用：'+skipped:"")+'</p><p style="font-size:12px;line-height:1.65;color:#42566e;margin:6px 0">'+esc(data.note)+'</p>';
  status.textContent="シミュレーション完了。仮定値のみで計算し、保存済み予想は変更していません。";
 }catch(error){
  status.textContent="シミュレーションに失敗しました："+(error?.message||String(error));
 }finally{button.disabled=false;}
};
const style=document.createElement("style");
style.textContent='.scenario-race-banner{display:flex;flex-direction:column;gap:5px;padding:15px;border-radius:14px;background:linear-gradient(135deg,#173b83,#2d5bd1);color:#fff;margin:12px 0}.scenario-race-banner strong{font-size:21px}.scenario-section{margin:18px 0;padding:15px;border:1px solid #d7e0ec;border-radius:15px;background:#fff;color:#172033}.scenario-section h3{margin:0 0 10px;color:#172033}.scenario-events{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}.scenario-event{display:flex;justify-content:space-between;gap:8px;align-items:center;padding:13px;border-radius:11px;background:#edf3fa;color:#172033}.scenario-event b{font-size:18px;color:#173b83}.scenario-event small{display:block;font-size:11px;color:#475569;text-align:right}.scenario-metrics-title{grid-column:1/-1;margin:14px 0 2px;color:#172033}.scenario-comparison{grid-column:1/-1;padding:12px;border-radius:10px;background:#eaf2ff;color:#173b83;font-weight:750;line-height:1.7}.scenario-boats{display:grid;grid-template-columns:1fr;gap:8px}.scenario-boat{display:flex;gap:12px;align-items:center;padding:11px;border:1px solid #dce4ee;border-radius:12px;background:#f8fafc;color:#172033}.scenario-lane{display:flex;flex:0 0 42px;width:42px;height:42px;align-items:center;justify-content:center;border-radius:9px;font-weight:900;font-size:20px}.scenario-boat-main{display:flex;flex-direction:column;gap:4px;min-width:0}.scenario-boat-main strong{font-size:16px}.scenario-boat-main small{font-size:13px;color:#334155;line-height:1.5}.scenario-summary{padding:13px;border-radius:11px;background:#edf3fa;color:#172033;line-height:1.8;font-weight:650}.scenario-empty{grid-column:1/-1;padding:14px;border-radius:11px;background:#f1f5f9;color:#475569;line-height:1.7}.scenario-footnote{font-size:12px;line-height:1.7}';
style.textContent += ".scenario-boat{background:#f8fafc!important;color:#172033!important}.scenario-boat-main,.scenario-boat-main strong,.scenario-boat-main small{color:#172033!important;opacity:1!important;text-shadow:none!important}.scenario-boat-main strong{font-size:17px!important;font-weight:850!important}.scenario-boat-main small{font-size:14px!important;font-weight:650!important;line-height:1.65!important}.scenario-lane{font-weight:950!important;font-size:21px!important;opacity:1!important;text-shadow:none!important;border:1px solid #cbd5e1!important}.scenario-section h3,.scenario-section p,.scenario-summary{color:#172033!important;opacity:1!important}.scenario-empty{color:#334155!important;background:#eef2f7!important;font-weight:650!important}";
style.textContent += ".lane-number-1,.lane-number-5{color:#172033!important}.scenario-lane:not(.lane-number-1):not(.lane-number-5){color:#fff!important}.scenario-lane{font-weight:950!important;text-shadow:none!important;opacity:1!important}";

/* krestiva-scenario-contrast-v2: high-contrast, mobile-readable 展開予想 */
style.textContent += `
.scenario-panel{color:#edf5ff!important}
.scenario-panel .dashboard-hero h2,
.scenario-panel .dashboard-hero p,
.scenario-panel .scenario-race-banner,
.scenario-panel #scenarioStatus{color:#f4f8ff!important;opacity:1!important}
.scenario-panel #scenarioStatus{font-size:15px!important;line-height:1.75!important;font-weight:650!important}
.scenario-panel .scenario-section{background:#f8fbff!important;color:#172b46!important;border:1px solid #b9cbe0!important;box-shadow:0 3px 12px rgba(0,0,0,.16)!important}
.scenario-panel .scenario-section h3,
.scenario-panel .scenario-section h4,
.scenario-panel .scenario-section p,
.scenario-panel .scenario-section .muted{color:#172b46!important;-webkit-text-fill-color:#172b46!important;opacity:1!important;text-shadow:none!important}
.scenario-panel .scenario-section p{font-size:15px!important;line-height:1.75!important}
.scenario-panel .scenario-events{grid-template-columns:minmax(0,1fr)!important;gap:9px!important}
.scenario-panel .scenario-event{background:#e8f0fa!important;color:#172b46!important;border:1px solid #c4d3e4!important;min-width:0!important;align-items:flex-start!important;flex-wrap:wrap!important}
.scenario-panel .scenario-event strong,
.scenario-panel .scenario-event span{color:#172b46!important;-webkit-text-fill-color:#172b46!important;font-size:15px!important;font-weight:800!important;line-height:1.6!important;opacity:1!important}
.scenario-panel .scenario-event b{color:#123f7a!important;-webkit-text-fill-color:#123f7a!important;font-size:21px!important;font-weight:900!important}
.scenario-panel .scenario-event small{color:#405570!important;-webkit-text-fill-color:#405570!important;font-size:13px!important;font-weight:700!important;opacity:1!important}
.scenario-panel .scenario-metrics-title{color:#123f7a!important;-webkit-text-fill-color:#123f7a!important;font-size:16px!important;line-height:1.5!important}
.scenario-panel .scenario-comparison{background:#e1efff!important;color:#12345b!important;border:1px solid #a9c8ec!important;font-size:14px!important;line-height:1.8!important}
.scenario-panel .scenario-empty{background:#eaf0f7!important;color:#334b67!important;-webkit-text-fill-color:#334b67!important;border:1px dashed #aabbd0!important;font-size:14px!important;line-height:1.8!important;font-weight:700!important}
.scenario-panel .scenario-boat{background:#f8fbff!important;color:#172b46!important;border:1px solid #c4d3e4!important;min-width:0!important}
.scenario-panel .scenario-boat-main strong{color:#172b46!important;-webkit-text-fill-color:#172b46!important;font-size:17px!important;font-weight:900!important}
.scenario-panel .scenario-boat-main small{color:#344b66!important;-webkit-text-fill-color:#344b66!important;font-size:14px!important;font-weight:700!important;line-height:1.7!important;opacity:1!important}
.scenario-panel .scenario-summary{background:#e8f0fa!important;color:#172b46!important;border:1px solid #c4d3e4!important;font-size:15px!important;line-height:1.8!important}
.scenario-panel .scenario-refresh-button,
.scenario-panel button{min-height:46px!important;font-size:15px!important;font-weight:800!important}
.scenario-panel button:disabled{opacity:1!important;color:#405570!important;-webkit-text-fill-color:#405570!important;background:#e1e9f2!important}
@media(max-width:600px){
 .scenario-panel .scenario-section{padding:13px!important;margin:13px 0!important}
 .scenario-panel .scenario-events{grid-template-columns:minmax(0,1fr)!important}
 .scenario-panel .scenario-event{padding:12px!important}
 .scenario-panel .scenario-event b{font-size:22px!important}
 .scenario-panel .scenario-boat{padding:12px!important}
 .scenario-panel .scenario-race-banner strong{font-size:19px!important}
 .scenario-panel .scenario-section p{font-size:14px!important}
}
`;


window.toggleScenarioSimulatorView=function(){
 const panel=$("scenarioWhatIfPanel"),button=$("scenarioWhatIfViewToggle");
 if(!panel||!button)return;
 const compact=panel.classList.toggle("whatif-results-only");
 button.textContent=compact?"全項目を表示":"スクショ用表示";
 button.setAttribute("aria-pressed",compact?"true":"false");
};
style.textContent += ".scenario-whatif{scroll-margin-top:14px;overflow:hidden;min-width:0}.scenario-whatif-heading{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}.scenario-whatif-heading h3{margin:0;min-width:0}.scenario-whatif-view-toggle{min-height:36px!important;padding:7px 11px!important;border:1px solid #8ca9ca!important;border-radius:9px!important;background:#eaf2fb!important;color:#173b64!important;font-size:12px!important;font-weight:850!important;white-space:nowrap}.scenario-whatif .grid{display:grid!important;grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:9px!important}.scenario-whatif label{display:block;min-width:0;color:#172b46!important;font-size:13px!important;font-weight:800!important;line-height:1.45}.scenario-whatif select{display:block;width:100%;min-width:0;min-height:44px;margin-top:5px;padding:9px 28px 9px 10px;border:1px solid #aebfd2;border-radius:9px;background:#fff;color:#172b46;font-size:15px;font-weight:750}.scenario-whatif #scenarioWhatIfRun{min-height:48px!important;border-radius:11px!important;background:#17477d!important;color:#fff!important;box-shadow:0 2px 5px rgba(14,45,82,.15)}.scenario-whatif #scenarioWhatIfStatus{padding:9px 11px!important;font-size:13px!important;line-height:1.55!important}.scenario-whatif #scenarioWhatIfResults{min-width:0;overflow-wrap:anywhere}.scenario-whatif #scenarioWhatIfResults>div{max-width:100%;overflow:hidden}.scenario-whatif #scenarioWhatIfResults>div>div:first-child{font-size:14px;line-height:1.45}.scenario-whatif #scenarioWhatIfResults>div>div:not(:first-child){grid-template-columns:36px minmax(0,1fr)!important;gap:4px 8px!important;font-size:13px;line-height:1.45}.scenario-whatif #scenarioWhatIfResults>div>div:not(:first-child)>b{grid-column:2;text-align:left;font-size:12px}.scenario-whatif.whatif-results-only>p.muted,.scenario-whatif.whatif-results-only>.grid,.scenario-whatif.whatif-results-only>#scenarioWhatIfRun,.scenario-whatif.whatif-results-only>#scenarioWhatIfStatus{display:none!important}.scenario-whatif.whatif-results-only{padding:12px!important}@media(max-width:600px){.scenario-whatif{padding:12px!important;margin:12px 0!important}.scenario-whatif-heading{align-items:flex-start}.scenario-whatif-heading h3{font-size:16px!important;line-height:1.4}.scenario-whatif .grid{grid-template-columns:repeat(2,minmax(0,1fr))!important}.scenario-whatif label{font-size:12px!important}.scenario-whatif select{font-size:14px;min-height:43px}.scenario-whatif #scenarioWhatIfResults>div>div:not(:first-child){padding:8px!important}}";

/* 08 展開予想：案内番号とラベルのコントラスト */
style.textContent += ".scenario-panel .scenario-guide-number{display:inline-flex;align-items:center;justify-content:center;min-width:54px;margin-right:8px;padding:4px 7px;border:1px solid #9ab6d4;border-radius:7px;background:#e5effb;color:#123d6b!important;-webkit-text-fill-color:#123d6b!important;font-size:12px;font-weight:900;line-height:1.2;vertical-align:middle;white-space:nowrap}.scenario-panel .scenario-field-number{display:block;margin:0 0 5px;color:#174b7c!important;-webkit-text-fill-color:#174b7c!important;font-size:11px;font-weight:900;letter-spacing:.03em}.scenario-panel .scenario-whatif label,.scenario-panel .scenario-whatif label *{color:#172b46!important;-webkit-text-fill-color:#172b46!important;opacity:1!important;text-shadow:none!important}.scenario-panel .scenario-whatif label{font-size:14px!important;font-weight:850!important;line-height:1.5!important}.scenario-panel .scenario-whatif select{background:#fff!important;color:#102b46!important;-webkit-text-fill-color:#102b46!important;border:1.5px solid #7898bb!important;font-weight:800!important}.scenario-panel .scenario-whatif select option{background:#fff!important;color:#102b46!important}.scenario-panel .scenario-whatif-view-toggle{color:#173b64!important;-webkit-text-fill-color:#173b64!important}.scenario-panel .scenario-whatif #scenarioWhatIfRun{color:#fff!important;-webkit-text-fill-color:#fff!important}@media(max-width:600px){.scenario-panel .scenario-guide-number{min-width:49px;padding:4px 6px;font-size:11px}.scenario-panel .scenario-whatif label{font-size:13px!important}.scenario-panel .scenario-field-number{font-size:10px}}";

/* iPhone Safari: selected simulator values must remain readable over dark theme */
style.textContent += "#scenarioWhatIfPanel select,#scenarioWhatIfPanel select:focus,#scenarioWhatIfPanel select:active{background-color:#ffffff!important;background-image:none!important;color:#102b46!important;-webkit-text-fill-color:#102b46!important;border:2px solid #7898bb!important;opacity:1!important;text-shadow:none!important;box-shadow:inset 0 0 0 1px rgba(16,43,70,.04)!important}#scenarioWhatIfPanel select option{background-color:#ffffff!important;color:#102b46!important;-webkit-text-fill-color:#102b46!important}#scenarioWhatIfPanel label{color:#172b46!important;-webkit-text-fill-color:#172b46!important;opacity:1!important}";

/* KRESTIVA 08 layout refresh v1: compact iPhone-first cards; preserve data/render logic */
style.textContent += `
.scenario-panel{padding:12px!important;display:flex!important;flex-direction:column!important;gap:0!important}
.scenario-panel>.dashboard-hero{margin:0 0 9px!important;padding:12px 13px!important;border-radius:13px!important}
.scenario-panel>.dashboard-hero h2{font-size:19px!important;line-height:1.3!important;margin:0 0 4px!important}
.scenario-panel>.dashboard-hero p{font-size:12px!important;line-height:1.5!important;margin:0!important}
.scenario-panel .scenario-race-banner{margin:0 0 8px!important;padding:10px 12px!important;gap:2px!important}
.scenario-panel .scenario-race-banner strong{font-size:18px!important;line-height:1.3!important}
.scenario-panel .scenario-race-banner span{font-size:11px!important;line-height:1.4!important}
.scenario-panel>.dashboard-actions{display:grid!important;grid-template-columns:1fr 1fr!important;gap:7px!important;margin:0 0 5px!important}
.scenario-panel>.dashboard-actions button{min-height:40px!important;padding:8px 6px!important;font-size:12px!important;line-height:1.3!important}
.scenario-panel #scenarioStatus{margin:4px 1px 8px!important;padding:7px 9px!important;border-radius:8px!important;background:#0b2942!important;font-size:11px!important;line-height:1.5!important}
.scenario-panel .scenario-section{margin:7px 0!important;padding:11px!important;border-radius:12px!important}
.scenario-panel .scenario-section h3{font-size:15px!important;line-height:1.35!important;margin:0 0 7px!important}
.scenario-panel .scenario-section>p{font-size:11px!important;line-height:1.5!important;margin:0 0 7px!important}
.scenario-panel .scenario-events{grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:6px!important}
.scenario-panel .scenario-event{min-width:0!important;padding:8px!important;gap:5px!important;border-radius:9px!important;flex-wrap:wrap!important}
.scenario-panel .scenario-event strong,.scenario-panel .scenario-event span{font-size:12px!important;line-height:1.4!important;overflow-wrap:anywhere!important}
.scenario-panel .scenario-event b{font-size:16px!important}
.scenario-panel .scenario-event small{font-size:10px!important}
.scenario-panel .scenario-boats{grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:6px!important}
.scenario-panel .scenario-boat{min-width:0!important;padding:8px!important;gap:7px!important;border-radius:9px!important;align-items:flex-start!important}
.scenario-panel .scenario-lane{flex:0 0 30px!important;width:30px!important;height:30px!important;font-size:16px!important;border-radius:7px!important}
.scenario-panel .scenario-boat-main{gap:3px!important}
.scenario-panel .scenario-boat-main strong{font-size:12px!important;line-height:1.35!important;overflow-wrap:anywhere!important}
.scenario-panel .scenario-boat-main small{font-size:10px!important;line-height:1.45!important;overflow-wrap:anywhere!important}
.scenario-panel .scenario-summary{padding:10px!important;font-size:12px!important;line-height:1.65!important}
.scenario-panel .scenario-whatif{margin:7px 0!important;padding:11px!important}
.scenario-panel .scenario-whatif-heading{gap:6px!important}
.scenario-panel .scenario-whatif-heading h3{font-size:14px!important}
.scenario-panel .scenario-whatif-view-toggle{min-height:32px!important;padding:5px 8px!important;font-size:11px!important}
.scenario-panel .scenario-whatif .grid{gap:7px!important}
.scenario-panel .scenario-whatif select{min-height:39px!important;padding:8px!important;font-size:13px!important}
.scenario-panel .scenario-whatif #scenarioWhatIfRun{min-height:42px!important;margin-top:8px!important;font-size:13px!important}
.scenario-panel #scenarioWhatIfStatus{padding:9px!important;font-size:11px!important}
.scenario-panel .scenario-footnote{margin:5px 2px 0!important;font-size:10px!important;line-height:1.5!important}
@media(max-width:360px){
 .scenario-panel{padding:9px!important}
 .scenario-panel .scenario-boats{grid-template-columns:1fr!important}
 .scenario-panel .scenario-boat-main strong{font-size:13px!important}
 .scenario-panel .scenario-boat-main small{font-size:11px!important}
 .scenario-panel .scenario-event{padding:7px!important}
}
`;



/* 08-01 BOATERS metrics heading: target actual rendered node, prevent dark-on-dark bar */
style.textContent += `
.scenario-panel .scenario-metrics-title{
 display:block!important;
 grid-column:1/-1!important;
 width:100%!important;
 box-sizing:border-box!important;
 margin:8px 0 2px!important;
 padding:9px 11px!important;
 border:1px solid #b8cce4!important;
 border-radius:9px!important;
 background:#e8f2ff!important;
 color:#173b63!important;
 -webkit-text-fill-color:#173b63!important;
 font-size:13px!important;
 font-weight:850!important;
 line-height:1.5!important;
 opacity:1!important;
 text-shadow:none!important;
}
.scenario-panel .scenario-metrics-grid{
 display:grid!important;
 width:100%!important;
 grid-template-columns:repeat(2,minmax(0,1fr))!important;
 gap:6px!important;
 box-sizing:border-box!important;
}
`;

style.textContent += `
/* 08-01 clarity: separate probabilities from six-boat BOATERS metrics */
.scenario-panel #scenarioSection0801 .scenario-events{grid-template-columns:repeat(2,minmax(0,1fr))!important;align-items:stretch!important;gap:7px!important}
.scenario-panel #scenarioSection0801 .scenario-event{display:flex!important;flex-direction:column!important;align-items:flex-start!important;justify-content:center!important;min-height:66px!important;padding:9px 10px!important;gap:4px!important;background:#edf4fc!important;border:1px solid #c9d9ea!important}
.scenario-panel #scenarioSection0801 .scenario-event strong{font-size:13px!important;font-weight:850!important;line-height:1.35!important;color:#173653!important}
.scenario-panel #scenarioSection0801 .scenario-event b{font-size:20px!important;line-height:1.1!important;color:#1457a5!important}
.scenario-panel #scenarioSection0801 .scenario-event small{font-size:10px!important;text-align:left!important;color:#52677f!important}
.scenario-panel #scenarioSection0801 .scenario-metrics-title{grid-column:1/-1!important;margin:7px 0 0!important;padding:8px 9px!important;border-radius:8px!important;background:#102f4b!important;color:#fff!important;font-size:12px!important;line-height:1.4!important}
.scenario-panel #scenarioSection0801 .scenario-metrics-grid{grid-column:1/-1!important;display:grid!important;grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:6px!important;min-width:0!important}
.scenario-panel #scenarioSection0801 .scenario-metrics-boat{display:flex!important;flex-direction:column!important;gap:6px!important;min-width:0!important;padding:8px!important;border:1px solid #c8d7e8!important;border-radius:9px!important;background:#f7faff!important;color:#172b46!important}
.scenario-panel #scenarioSection0801 .scenario-metrics-lane{display:inline-flex!important;align-items:center!important;justify-content:center!important;min-width:42px!important;padding:3px 7px!important;border-radius:6px!important;background:#e6edf5!important;color:#17324f!important;font-size:11px!important;font-weight:900!important}
.scenario-panel #scenarioSection0801 .scenario-metrics-boat>span:last-child{display:grid!important;grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:5px!important}
.scenario-panel #scenarioSection0801 .scenario-metric-value{display:flex!important;flex-direction:column!important;gap:2px!important;min-width:0!important;padding:5px!important;border-radius:6px!important;background:#eaf1fa!important}
.scenario-panel #scenarioSection0801 .scenario-metric-value small{font-size:9px!important;line-height:1.2!important;color:#536982!important;overflow-wrap:anywhere!important}
.scenario-panel #scenarioSection0801 .scenario-metric-value b{font-size:13px!important;line-height:1.2!important;color:#123f78!important}
@media(max-width:360px){
 .scenario-panel #scenarioSection0801 .scenario-metrics-grid{grid-template-columns:1fr!important}
 .scenario-panel #scenarioSection0801 .scenario-event{min-height:58px!important}
}
`;

document.head.append(style);
})();
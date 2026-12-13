(()=>{ 
const $=id=>document.getElementById(id);
const esc=value=>String(value??"—").replace(/[&<>"']/g,ch=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
const pct=value=>{const n=Number(value);return Number.isFinite(n)?n.toFixed(1)+"%":"—"};
let busy=false,lastKey="";
window.loadScenarioPrediction=async function(force=false){
 if(busy)return;
 const venue=$("venue")?.value||"14",race=$("race")?.value||"1";
 const rawDate=typeof selectedRaceDate==="function"?selectedRaceDate():"";
 const date=String(rawDate).replace(/-/g,"");
 const key=[venue,race,date].join(":");
 $("scenarioRaceTitle").textContent=(window.venueNames?.[venue]||("場コード"+venue))+"｜"+race+"R";
 $("scenarioRaceDate").textContent=date?date.slice(0,4)+"年"+Number(date.slice(4,6))+"月"+Number(date.slice(6,8))+"日":"開催日未設定";
 $("scenarioStatus").textContent="0%｜出走表・展示・ST・BOATERS展開データを確認しています…";
 $("scenarioRefreshButton").disabled=true;busy=true;
 try{
  const liveUrl="/api/live/"+encodeURIComponent(venue)+"/"+encodeURIComponent(race)+"?date="+encodeURIComponent(date)+"&refresh="+(force?"true":"false");
  const liveResponse=await fetch(liveUrl,{cache:"no-store"});
  const live=await liveResponse.json();
  if(!liveResponse.ok)throw new Error(live.detail||"出走表を取得できませんでした");
  if(key!==[ $("venue")?.value||"14",$("race")?.value||"1",String(typeof selectedRaceDate==="function"?selectedRaceDate():"").replace(/-/g,"")].join(":"))return;
  const boats=live.race?.boats||[];
  const preview=live.preview?.racers||{};
  const rates=live.boaters_entry_stats?.data||{};
  let ai=null,aiError="";
  try{
   const response=await fetch("/api/boaters-ai/"+encodeURIComponent(venue)+"/"+encodeURIComponent(race)+"?race_date="+encodeURIComponent(date),{cache:"no-store"});
   if(response.ok){const data=await response.json();if(data.available)ai=data;}
   else aiError="BOATERS AIデータはまだ保存されていません。";
  }catch(e){aiError="BOATERS AIデータを確認できませんでした。";}
  const events=Array.isArray(ai?.events)?ai.events:[];
  $("scenarioEvents").innerHTML=events.length?events.map(item=>{
   const label=item.label||item.name||item.event||item.type||"決まり手";
   const value=item.probability??item.rate??item.percent??item.value;
   return '<div class="scenario-event"><strong>'+esc(label)+'</strong><b>'+esc(value==null?"—":pct(value))+'</b></div>';
  }).join(""):'<div class="scenario-empty">'+esc(aiError||"このレースのBOATERS展開確率は未受信です。BOATERS連携でデータを受信するとここに表示します。")+'</div>';
  const colors=["#eef2f7","#222","#c83d38","#2867bd","#f4df45","#399b82"];
  $("scenarioBoats").innerHTML=boats.length?boats.map(b=>{
   const n=Number(b.boat),p=preview[String(n)]||preview[n]||{},st=rates[String(n)]||rates[n]||{};
   const course=b.course_number??p.course_number??"未取得";
   const ex=b.exhibition_time??p.exhibition_time, start=b.start_timing??p.start_timing;
   const top2=st.national_top2_rate;
   return '<article class="scenario-boat"><span class="scenario-lane" style="background:'+colors[n-1]+';color:'+(n===1||n===5?'#172033':'#fff')+'">'+n+'</span><div class="scenario-boat-main"><strong>'+esc(b.racer||"選手名未取得")+'</strong><small>進入 '+esc(course)+(String(course).includes("コース")?"":"コース")+'｜展示 '+esc(ex==null?"未取得":Number(ex).toFixed(2))+'｜ST '+esc(start==null?"未取得":Number(start).toFixed(2))+'</small><small>全国2連対率 '+esc(top2==null?"未取得":pct(top2))+'</small></div></article>';
  }).join(""):'<div class="scenario-empty">出走表データが6艇分そろっていません。</div>';
  const courseOrder=boats.map(b=>({boat:Number(b.boat),course:Number(b.course_number??preview[String(b.boat)]?.course_number??b.boat),st:Number(b.start_timing??preview[String(b.boat)]?.start_timing)})).filter(x=>Number.isFinite(x.course));
  const sorted=courseOrder.slice().sort((a,b)=>a.course-b.course);
  const fastest=boats.map(b=>({boat:Number(b.boat),time:Number(b.exhibition_time??preview[String(b.boat)]?.exhibition_time)})).filter(x=>Number.isFinite(x.time)).sort((a,b)=>a.time-b.time);
  const parts=[];
  if(sorted.length)parts.push("進入順："+sorted.map(x=>x.boat+"号艇").join(" → "));
  if(fastest.length)parts.push("展示最速："+fastest[0].boat+"号艇（"+fastest[0].time.toFixed(2)+"）");
  const quick=boats.map(b=>({boat:Number(b.boat),st:Number(b.start_timing??preview[String(b.boat)]?.start_timing)})).filter(x=>Number.isFinite(x.st)&&x.st>=0).sort((a,b)=>a.st-b.st);
  if(quick.length)parts.push("ST最速："+quick[0].boat+"号艇（"+quick[0].st.toFixed(2)+"）");
  if(events.length)parts.push("BOATERS決まり手確率："+events.map(x=>(x.label||x.name||x.event||x.type||"展開")+" "+pct(x.probability??x.rate??x.percent??x.value)).join("／"));
  $("scenarioSummary").textContent=parts.length?parts.join("。")+"。":"進入・展示・ST・決まり手データが不足しています。公開後に再取得してください。";
  $("scenarioStatus").textContent="取得完了｜出走表 "+boats.length+"/6艇｜BOATERS展開データ "+(ai?"受信済み":"未受信")+"｜"+new Date().toLocaleTimeString("ja-JP",{hour:"2-digit",minute:"2-digit"});
  lastKey=key;
 }catch(error){
  $("scenarioStatus").textContent="取得できませんでした："+(error?.message||String(error))+"。再取得を試してください。";
 }finally{busy=false;$("scenarioRefreshButton").disabled=false;}
};
const style=document.createElement("style");
style.textContent='.scenario-race-banner{display:flex;flex-direction:column;gap:5px;padding:15px;border-radius:14px;background:linear-gradient(135deg,#173b83,#2d5bd1);color:#fff;margin:12px 0}.scenario-race-banner strong{font-size:21px}.scenario-section{margin:18px 0;padding:15px;border:1px solid #d7e0ec;border-radius:15px;background:#fff;color:#172033}.scenario-section h3{margin:0 0 10px;color:#172033}.scenario-events{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}.scenario-event{display:flex;justify-content:space-between;gap:8px;align-items:center;padding:13px;border-radius:11px;background:#edf3fa;color:#172033}.scenario-event b{font-size:18px;color:#173b83}.scenario-boats{display:grid;grid-template-columns:1fr;gap:8px}.scenario-boat{display:flex;gap:12px;align-items:center;padding:11px;border:1px solid #dce4ee;border-radius:12px;background:#f8fafc;color:#172033}.scenario-lane{display:flex;flex:0 0 42px;width:42px;height:42px;align-items:center;justify-content:center;border-radius:9px;font-weight:900;font-size:20px}.scenario-boat-main{display:flex;flex-direction:column;gap:4px;min-width:0}.scenario-boat-main strong{font-size:16px}.scenario-boat-main small{font-size:13px;color:#334155;line-height:1.5}.scenario-summary{padding:13px;border-radius:11px;background:#edf3fa;color:#172033;line-height:1.8;font-weight:650}.scenario-empty{grid-column:1/-1;padding:14px;border-radius:11px;background:#f1f5f9;color:#475569;line-height:1.7}.scenario-footnote{font-size:12px;line-height:1.7}';
document.head.append(style);
})();
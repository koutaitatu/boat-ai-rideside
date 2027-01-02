const LOCAL_BET_KEY='boatAiLocalBetLedgerV1';
// 03-08: expose failure analysis action before any optional startup code can throw.
window.__krestivaShowFailureAnalysis = async function(){
 const button=document.getElementById('showFailureAnalysisButton');
 const status=document.getElementById('failureAnalysisLauncherStatus');
 if(button){button.disabled=true;button.textContent='03-08 分析データを読み込み中…';}
 if(status)status.textContent='保存済みの検証データを取得しています…';
 try{
  await _loadPredictionAuditSnapshot();
  const card=document.getElementById('auditFailureAnalysis');
  if(card){
   card.scrollIntoView({behavior:'smooth',block:'start'});
   if(status)status.textContent='分析を表示しました。下へスクロールして8項目を確認できます。';
  }else if(status){
   status.textContent='検証データは取得しましたが、敗因分析パネルがありません。03-02の照合結果を確認してください。';
  }
 }catch(error){
  if(status)status.textContent='敗因分析エラー：'+(error?.message||String(error));
  throw error;
 }finally{
  if(button){button.disabled=false;button.textContent='03-08 敗因分析を表示する ↓';}
 }
};

// Initialize audit cache before any startup callback can access it.
var _analysisCache = window._krestivaAnalysisCache || (window._krestivaAnalysisCache = Object.create(null));
// Expose audit handlers immediately; declarations are hoisted in this classic script.
window.loadAllTimePredictionPerformance = loadAllTimePredictionPerformance;
window.rebuildHistoricalBacktest = rebuildHistoricalBacktest;
window.loadCourseShadowComparison = loadCourseShadowComparison;

// Memo sort state must exist before startup code can call renderOddsMemo().
let oddsMemoSort='ticket';
// Funding auto-allocation flags must be initialized before startup memo imports.
var fundAutoTorigamiPending=false;
var fundAutoTorigamiEnabled=false;
var fundAutoTorigamiRaceKey=null;
// Must be initialized before any startup or memo-import callback can create funding rows.
let fundSortSequence=0;
// Declare AI/race state before any startup handlers can reference it.
let boatersEntryRates={};
let aiPreviewLastSignature='';
let aiPreviewRefreshTimer=null;
let aiPreviewRefreshBusy=false;
let aiPreviewRefreshAbortController=null;
let aiPreviewDeadlineMs=null;
const LAST_RIDE_SIDE_FUND_KEY='krestivaLastRideSidePredictionV1';
let lastRideSideFundData=null;
try{
  const saved=JSON.parse(localStorage.getItem(LAST_RIDE_SIDE_FUND_KEY)||'null');
  if(saved&&Array.isArray(saved.rideside_candidates)&&saved.venue!=null&&saved.race_no!=null){
    lastRideSideFundData=saved;
  }
}catch(_restorePredictionError){}

(function(){
  const showBootMessage=(message,isError=false)=>{
    const el=document.getElementById('bootDiagnostic');
    if(el){
      el.hidden=false;el.removeAttribute('aria-hidden');
      el.textContent=message;
      el.style.cssText='position:fixed!important;left:8px!important;right:8px!important;top:8px!important;z-index:2147483646!important;display:block!important;padding:10px 12px!important;border:2px solid '+(isError?'#b91c1c':'#16805d')+'!important;border-radius:10px!important;background:'+(isError?'#fee2e2':'#dcfce7')+'!important;color:'+(isError?'#991b1b':'#166534')+'!important;font:12px/1.45 -apple-system,BlinkMacSystemFont,sans-serif!important;white-space:normal!important;overflow-wrap:anywhere!important;pointer-events:none!important;box-shadow:0 3px 14px #0005!important';
    }
  };
  // Keep only actionable runtime errors; do not show startup or tap-detection banners.
  window.addEventListener('error',event=>showBootMessage('JavaScriptエラー：'+(event.message||'JavaScript error')+' ／ '+(event.filename||'')+':'+(event.lineno||''),true));
  window.addEventListener('unhandledrejection',event=>showBootMessage('非同期処理エラー：'+String(event.reason?.message||event.reason||'unknown'),true));
  window.__krestivaFinishBoot=(message)=>{
    const overlay=document.getElementById('appBootOverlay');
    const label=document.getElementById('appBootMessage');
    if(message&&label)label.textContent=message;
    if(overlay&&!overlay.dataset.finished){
      overlay.dataset.finished='1';
      overlay.classList.add('done');
      setTimeout(()=>overlay.remove(),320);
    }
  };
  window.addEventListener('load',()=>{
    const label=document.getElementById('appBootMessage');
    if(label)label.textContent='画面を表示しました。レース情報を確認しています…';
  },{once:true});
  window.__boatAiBootMessage=showBootMessage;
})();

const boats=document.getElementById('boats'), heads=document.getElementById('heads');
const racerNumbers={};
let oddsRefreshTimer=null;
let raceDeadlineFinalCaptureKey='';
let currentOfficialProgress=null;
let oddsFetchInProgress=false;
let officialOddsAbortController=null;
let officialOddsRequestKey='';
let selectedOfficialOddsTimer=null;
let currentOddsFresh=false;
let fundVerificationMode=false;
let currentOddsCapturedAt=null;
// Must be initialized before startup calls such as changeOddsMode()/loadOdds().
let aiAnalysisPhase='待機';
// Initialize selection state before any AI result renderer can run.
let selectedRideSideTickets=new Set();
function formatOddsTimestamp(value){
 const date=value?new Date(value):null;
 if(!date||!Number.isFinite(date.getTime()))return '確認できません';
 return date.toLocaleString('ja-JP',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
}
function setOddsCapturedAt(value,label='取得確認時刻'){
 const node=document.getElementById('oddsCapturedAt');
 if(node){
  node.textContent=label+'：'+(value?formatOddsTimestamp(value):'未取得');
  node.style.setProperty('background','#102c45','important');
  node.style.setProperty('color','#e7f4ff','important');
  node.style.setProperty('-webkit-text-fill-color','#e7f4ff','important');
  node.style.setProperty('border','1px solid #315d7b','important');
  node.style.setProperty('opacity','1','important');
 }
}
function isCurrentOddsFresh(){const t=currentOddsCapturedAt?Date.parse(currentOddsCapturedAt):NaN;return currentOddsFresh&&Number.isFinite(t)&&(Date.now()-t)>=-30000&&(Date.now()-t)<=180000;}
for(let i=1;i<=6;i++){
  heads.insertAdjacentHTML('beforeend',`<label class="boat kr-head-choice boat-${i}"><input type="checkbox" value="${i}"><span class="kr-head-number">${i}号艇</span><span class="kr-head-caption">頭候補</span></label>`);
  boats.insertAdjacentHTML('beforeend',`<div class="boat compact-boat"><b class="compact-boat-title">${i}号艇</b><div class="compact-boat-fields"><div class="compact-field full"><label>選手名</label><input id="name${i}" value=""></div><div class="compact-field"><label>展示進入コース</label><input id="p${i}" type="number" min="1" max="6" step="1" placeholder="未取得"></div><div class="compact-field"><label>全国勝率</label><input id="r${i}" type="number" step=".01" value="0"></div><div class="compact-field"><label>当地勝率</label><input id="l${i}" type="number" step=".01" value="0"></div><div class="compact-field"><label>モーター2連率</label><input id="m${i}" type="number" step=".01" value="0"></div><div class="compact-field"><label>ボート2連率</label><input id="b${i}" type="number" step=".01" value="0"></div><div class="compact-field"><label>選手コース勝率</label><input id="c${i}" type="number" step=".01" value="0"></div><div class="compact-field"><label>展示タイム</label><input id="e${i}" type="number" step=".001" placeholder="未取得"></div><div class="compact-field"><label>展示ST</label><input id="s${i}" type="number" step=".01" placeholder="未取得"></div></div></div>`);
}
const venueNames={1:'桐生',2:'戸田',3:'江戸川',4:'平和島',5:'多摩川',6:'浜名湖',7:'蒲郡',8:'常滑',9:'津',10:'三国',11:'びわこ',12:'住之江',13:'尼崎',14:'鳴門',15:'丸亀',16:'児島',17:'宮島',18:'徳山',19:'下関',20:'若松',21:'芦屋',22:'福岡',23:'唐津',24:'大村'};
const VENUE_STATUS_CACHE_KEY='boatAiVenueStatuses:v2';
let venueStatusData={};
let venueStatusSavedDate='';
let venueStatusCacheSavedAt=0;
try{
  const saved=JSON.parse(localStorage.getItem(VENUE_STATUS_CACHE_KEY)||'null');
  if(saved&&saved.venues&&typeof saved.venues==='object'){
    venueStatusData=saved.venues;
    venueStatusSavedDate=String(saved.date||'');
    venueStatusCacheSavedAt=Number(saved.savedAt)||0;
  }
}catch(_){}
if(venueStatusSavedDate&&venueStatusSavedDate!==selectedRaceDate()){
  venueStatusData={};
  venueStatusSavedDate='';
  venueStatusCacheSavedAt=0;
}
let venueFilter='active';
function venueInfo(code){return venueStatusData[String(code)]||null}
function venueIsActive(info){return !!info && String(info.status||'').trim()==='開催中'}
function setVenueFilter(filter){
  venueFilter=filter;
  document.querySelectorAll('[data-venue-filter]').forEach(button=>button.classList.toggle('active',button.dataset.venueFilter===filter));
  renderVenueTiles();
}
/* Delegated tap handling is more reliable than inline handlers in iOS Safari. */
(function bindVenuePickerTaps(){
 const modal=document.getElementById('venueModal');
 if(!modal||modal.dataset.tapBound==='1')return;
 modal.dataset.tapBound='1';
 modal.addEventListener('click',event=>{
   const filterButton=event.target.closest('[data-venue-filter]');
   if(filterButton){event.preventDefault();event.stopPropagation();setVenueFilter(filterButton.dataset.venueFilter);return}
   const closeButton=event.target.closest('.modal-close');
   if(closeButton){event.preventDefault();event.stopPropagation();closeVenuePicker();return}
 },true);
 modal.addEventListener('touchend',event=>{
   const filterButton=event.target.closest('[data-venue-filter]');
   if(filterButton){event.preventDefault();setVenueFilter(filterButton.dataset.venueFilter)}
 },{capture:true,passive:false});
})();
function updateVenueLabel(){
  const code=Number(document.getElementById('venue').value);
  persistSelectedRaceState();
  const label=String(code).padStart(2,'0')+'｜'+(venueNames[code]||'');
  document.getElementById('venueLabel').textContent='選択中：'+label;
  document.getElementById('venueDisplay').textContent=label;
  updateCurrentRaceBanner();
renderOddsMemo();
  loadVenueRaces();
  document.querySelectorAll('.venue-tile').forEach(btn=>btn.classList.toggle('selected',Number(btn.dataset.venue)===code));
  renderVenueTiles();
  scheduleSelectedOfficialOddsFetch('開催場変更');
  window.dispatchEvent(new CustomEvent('krestiva:selected-race-change',{detail:{reason:'venue',venue:code,race:Number(document.getElementById('race')?.value||1),date:selectedRaceDate()}}));
}
function renderVenueTiles(){
  const grid=document.getElementById('venueGrid');
  if(!grid)return;
  const selected=Number(document.getElementById('venue').value);
  const entries=Object.entries(venueNames).sort(([codeA],[codeB])=>{
    const a=venueInfo(codeA),b=venueInfo(codeB);
    const aActive=venueIsActive(a),bActive=venueIsActive(b);
    if(aActive!==bActive)return aActive?-1:1;
    const aTime=a?.current_deadline||'99:99',bTime=b?.current_deadline||'99:99';
    return aTime.localeCompare(bTime);
  });
  const activeCount=entries.filter(([code])=>venueIsActive(venueInfo(code))).length;
  const todayCount=entries.filter(([code])=>!!venueInfo(code)).length;
  const activeCountNode=document.getElementById('venueActiveCount');
  const todayCountNode=document.getElementById('venueTodayCount');
  if(activeCountNode)activeCountNode.textContent='('+activeCount+')';
  if(todayCountNode)todayCountNode.textContent='('+todayCount+')';
  grid.innerHTML='';
  entries.forEach(([code,name])=>{
    const info=venueInfo(code);
    const hasStatusFeed=Object.keys(venueStatusData).length>0;
    if(venueFilter==='active'&&hasStatusFeed&&!venueIsActive(info))return;
    if(venueFilter==='today'&&hasStatusFeed&&!info)return;
    const button=document.createElement('button');
    button.type='button';button.className='venue-tile';
    button.dataset.venue=code;
    if(Number(code)===selected)button.classList.add('selected');
    const day=info?.day?(String(info.day).includes('日')?String(info.day):String(info.day)+'日目'):'';
    const rawStatus=info?String(info.status||'開催あり'):(Object.keys(venueStatusData).length?'開催なし':'確認中…');
    const deadlineParts=String(info?.current_deadline||'').split(':').map(Number);
    const todayKey=selectedRaceDate();
    const nowJst=new Date(new Date().toLocaleString('en-US',{timeZone:'Asia/Tokyo'}));
    const deadlinePassed=deadlineParts.length===2&&deadlineParts.every(Number.isFinite)&&todayKey===localDateString().replaceAll('-','')&&
      deadlineParts[0]*60+deadlineParts[1]<=nowJst.getHours()*60+nowJst.getMinutes();
    const status=deadlinePassed&&rawStatus!=='終了'?'締切経過':rawStatus;
    if(info)button.classList.add('active-day');
    if(rawStatus==='終了')button.classList.add('finished');
    else if(deadlinePassed)button.classList.add('deadline-passed');
    else if(info)button.classList.add('racing');
    const grade=String(info?.grade||'').toUpperCase();
    const gradeHtml=grade?'<span class="venue-grade '+(grade==='G1'?'g1':'')+'">'+escHtml(grade)+'</span>':'';
    button.innerHTML=gradeHtml+'<span class="venue-name"></span><span class="venue-day"></span><span class="venue-status"></span><span class="venue-deadline"></span>';
    button.querySelector('.venue-name').textContent=name;
    button.querySelector('.venue-day').textContent=day;
    const statusNode=button.querySelector('.venue-status');
    statusNode.textContent=status;
    const deadlineNode=button.querySelector('.venue-deadline');
    if(info?.current_deadline){
      deadlineNode.textContent=(info.current_race?info.current_race+'R ':'')+'締切 '+info.current_deadline;
    }else{
      deadlineNode.textContent='';
    }
    if(info?.title)button.title=String(info.title);
    grid.appendChild(button);
  });
  if(!grid.children.length){
    const empty=document.createElement('p');empty.className='muted';
    empty.textContent=venueFilter==='active'&&Object.keys(venueStatusData).length>0
      ?'現在、開催中の競艇場はありません。終了・未開催の場はこの一覧に表示しません。'
      :'該当する開催場はありません。';
    grid.appendChild(empty);
  }
}

let krestivaRaceFilter='active';
let krestivaRaceSort='deadline';
let krestivaVenueDetailCache={};
let krestivaVenueFavorites=new Set();
try{krestivaVenueFavorites=new Set(JSON.parse(localStorage.getItem('krestivaVenueFavoritesV1')||'[]').map(String))}catch(_){}
function syncKrestivaRaceDate(value){
 const input=document.getElementById('raceDate');
 if(input&&/^\d{4}-\d{2}-\d{2}$/.test(String(value||''))){input.value=value;onRaceDateChange();}
}
function sortKrestivaRaceVenues(mode){
 krestivaRaceSort=mode==='venue'?'venue':mode==='active'?'active':'deadline';
 renderKrestivaRaceHub();
}
function toggleKrestivaVenueGrid(){
 const button=document.getElementById('krRaceShowAllButton');
 if(!button)return;
 // The default is active venues only. Expand to all 24 on demand,
 // then let the user return to the active-only view with the same control.
 setKrestivaRaceFilter(krestivaRaceFilter==='active'?'all':'active');
 button.blur();
}
function setKrestivaRaceFilter(filter){
 if(!['all','active','finished','favorites'].includes(filter))return;
 krestivaRaceFilter=filter;
 document.querySelectorAll('[data-kr-race-filter]').forEach(button=>button.classList.toggle('active',button.dataset.krRaceFilter===filter));
 const only=document.getElementById('krRaceOnlyActive');if(only)only.checked=filter==='active';
 renderKrestivaRaceHub();
}
function selectKrestivaHubVenue(code){
 const number=Number(code);if(!venueNames[number])return;
 const info=venueInfo(number),venue=document.getElementById('venue'),race=document.getElementById('race');
 if(!venue||!race)return;
 venue.value=String(number);
 // Keep both selectors aligned at the instant a venue card is tapped.
 const integratedVenue=document.getElementById('krxVenueSelect');
 if(integratedVenue)integratedVenue.value=String(number);
 const targetRace=Math.min(12,Math.max(1,Number(info?.current_race)||Number(race.value)||1));
 race.value=String(targetRace);updateVenueLabel();persistSelectedRaceState();
 renderKrestivaRaceHub();
 // Only a venue positively confirmed as active may navigate to odds.
 // Finished, not scheduled, and unavailable status feeds stay on the race page.
 const status=String(info?.status||'').trim();
 if(!info||status!=='開催中'){
  selectRaceAndLoad(targetRace,'race');
  const unavailable=!info||!status;
  const message=unavailable
    ?(venueNames[number]||'選択した競艇場')+'を選択しました。開催情報未取得のため、オッズ画面へは移動しません。'
    :(venueNames[number]||'選択した競艇場')+'を選択しました。本日の開催は終了・未開催のため、オッズ画面へは移動しません。';
  const note=document.getElementById('krRaceSelectedStatus');
  if(note)note.textContent=message;
  const hubStatus=document.getElementById('krRaceHubStatus');
  if(hubStatus)hubStatus.textContent=message+' 開催情報を確認後に更新します。';
  const card=document.getElementById('krRaceVenueGrid')?.querySelector('[data-venue-code="'+String(number)+'"]');
  if(card){
   card.classList.add('selected');
   card.setAttribute('aria-pressed','true');
   const state=card.querySelector('.kr-v-status');
   if(state&&unavailable)state.textContent='選択中・情報待ち';
  }
  document.getElementById('krRaceSelectedVenue')?.scrollIntoView({behavior:'smooth',block:'start'});
  return;
 }
 selectRaceAndLoad(targetRace,'odds');
}
function toggleKrestivaVenueFavorite(){
 const code=String(document.getElementById('venue')?.value||'');
 if(!code)return;
 if(krestivaVenueFavorites.has(code))krestivaVenueFavorites.delete(code);else krestivaVenueFavorites.add(code);
 try{localStorage.setItem('krestivaVenueFavoritesV1',JSON.stringify([...krestivaVenueFavorites]))}catch(_){}
 renderKrestivaRaceHub();updateKrestivaFavoriteButton();
}
function updateKrestivaFavoriteButton(){
 const button=document.getElementById('krFavoriteVenueButton');if(!button)return;
 const code=String(document.getElementById('venue')?.value||'');
 const saved=krestivaVenueFavorites.has(code);button.textContent=saved?'★ お気に入り登録済み':'☆ お気に入り';
}
function hasVenueStatusForSelectedDate(){return venueStatusSavedDate===selectedRaceDate()&&Object.keys(venueStatusData||{}).length>0;}
function renderKrestivaRaceHub(){
 const grid=document.getElementById('krRaceVenueGrid');if(!grid)return;
 // Use native button clicks as the single venue-selection path.


 const selected=Number(document.getElementById('venue')?.value||0);
 // Keep all 24 venues selectable, including venues whose program has ended.
 // The active/finished/favorites filters are applied below, not at the source list.
 const entries=Object.entries(venueNames).sort((a,b)=>{
  const ia=venueInfo(a[0]),ib=venueInfo(b[0]);
  if(krestivaRaceSort==='deadline'){
   const ta=String(ia?.current_deadline||'').match(/(\d{1,2}):(\d{2})/);
   const tb=String(ib?.current_deadline||'').match(/(\d{1,2}):(\d{2})/);
   const ma=ta?Number(ta[1])*60+Number(ta[2]):Infinity;
   const mb=tb?Number(tb[1])*60+Number(tb[2]):Infinity;
   if(ma!==mb)return ma-mb;
   const aa=venueIsActive(ia)?0:1,bb=venueIsActive(ib)?0:1;
   if(aa!==bb)return aa-bb;
  }else if(krestivaRaceSort==='active'){
   const aa=venueIsActive(ia)?0:1,bb=venueIsActive(ib)?0:1;
   if(aa!==bb)return aa-bb;
  }
  return Number(a[0])-Number(b[0]);
 });
 const active=entries.filter(([code])=>venueIsActive(venueInfo(code))).length;
 const scheduledEntries=entries.filter(([code])=>{
  const info=venueInfo(code),state=String(info?.status||'').trim();
  return !!info&&state!==''&&state!=='未開催'&&state!=='情報待ち';
 });
 const finishedToday=scheduledEntries.filter(([code])=>String(venueInfo(code)?.status||'').trim()==='終了').length;
 const allScheduledEnded=hasVenueStatusForSelectedDate()&&scheduledEntries.length>0&&finishedToday===scheduledEntries.length&&active===0;
 const hasFeed=Object.keys(venueStatusData||{}).length>0;
 const activeLabel=document.getElementById('krIphoneActiveFilter');if(activeLabel)activeLabel.textContent=hasFeed?'開催中（'+active+'）':'開催中（確認中）';
 const allLabel=document.getElementById('krIphoneAllFilter');if(allLabel)allLabel.classList.toggle('active',krestivaRaceFilter==='all');
 if(activeLabel)activeLabel.classList.toggle('active',krestivaRaceFilter==='active');
 const countLabel=document.getElementById('krIphoneVenueCount');if(countLabel)countLabel.textContent=allScheduledEnded?'本日の開催終了（'+finishedToday+'場）':hasFeed?'開催中：'+active+'場':'開催状況を確認中';
 const todayLabel=document.getElementById('krIphoneTodayLabel');if(todayLabel){const d=selectedRaceDate();todayLabel.textContent=d&&d.length===8?d.slice(4,6)+'月'+d.slice(6,8)+'日 本日の開催':'本日の開催';}
 const visualSort=document.getElementById('krIphoneSort');if(visualSort)visualSort.value=krestivaRaceSort;
 const activeNode=document.getElementById('krRaceActiveCount');if(activeNode)activeNode.textContent=hasFeed?active+'場':'—';
 const statusNode=document.getElementById('krRaceStatusLabel');if(statusNode)statusNode.textContent=allScheduledEnded?'本日終了':hasFeed?'取得済み':'未取得';
 const message=document.getElementById('krRaceHubStatus');
 if(message)message.textContent=allScheduledEnded?'本日の開催は終了しました。開催結果の確認や過去レースの検証ができます。':hasFeed?(active===0?'開催情報を取得しました。現在、開催中の競艇場はありません。全国24場を表示して確認できます。':'開催情報を取得しました。開催中 '+active+'場／全24場。競艇場を選ぶと開催情報とレース一覧が切り替わります。'):'開催状況を取得しています。取得でき次第、開催中の競艇場を表示します。';
 const dateMirror=document.getElementById('krRaceDateMirror'),dateInput=document.getElementById('raceDate');
 if(dateMirror&&dateInput&&dateMirror.value!==dateInput.value)dateMirror.value=dateInput.value||localDateString();
 const chosen=document.getElementById('krRaceSelectedVenue');
 if(chosen)chosen.textContent=venueNames[selected]?venueNames[selected]+'の開催情報':'競艇場を選択してください';
 grid.innerHTML='';
 grid.classList.remove('is-expanded');
 const showAllButton=document.getElementById('krRaceShowAllButton');if(showAllButton){
  const showingAll=krestivaRaceFilter==='all';
  showAllButton.textContent=showingAll?'開催中だけ表示　⌃':'全国24場をすべて表示　⌄';
  showAllButton.setAttribute('aria-expanded',showingAll?'true':'false');
 }
 entries.forEach(([code,name])=>{
  const info=venueInfo(code),ended=!!info&&String(info.status||'').trim()==='終了',isActive=venueIsActive(info);
  const nightValue=info?.is_night??info?.night??info?.night_race;
  const isMidnight=String(code)==='24'&&String(selectedRaceDate()||'').replaceAll('-','')===String(localDateString()||'').replaceAll('-','');
  const nightFlag=isMidnight||nightValue===true||nightValue===1||['true','1','night','ナイター'].includes(String(nightValue||'').toLowerCase());
  const nightOnly=!!document.getElementById('krRaceNightOnly')?.checked,dayOnly=!!document.getElementById('krRaceDayOnly')?.checked;
  if(nightOnly&&!nightFlag)return;
  if(dayOnly&&nightFlag)return;
  if(krestivaRaceFilter==='active'&&(!hasFeed||!isActive))return;
  if(krestivaRaceFilter==='finished'&&(!info||!ended))return;
  if(krestivaRaceFilter==='favorites'&&!krestivaVenueFavorites.has(String(code)))return;
  const button=document.createElement('button');button.type='button';button.className='kr-race-venue is-compact is-two-col kr-venue-grid-item';button.dataset.venueCode=String(code);button.setAttribute('aria-label',name+'の開催状況');
  if(Number(code)===selected)button.classList.add('selected');if(info&&!ended)button.classList.add('is-open');
  const rawStatus=String(info?.status||'').trim();
  const status=!info?'開催情報未取得':ended?'本日終了':rawStatus==='未開催'?'本日未開催':rawStatus==='開催中'?'開催中':rawStatus||'開催情報未取得';
  const detail=ended?'本日のレース終了':info?[info.current_race?String(info.current_race)+'R':'',info.current_deadline?'締切 '+String(info.current_deadline):''].filter(Boolean).join('・'):'開催データ未取得';
  const title=document.createElement('span');title.className='kr-v-name';
  title.textContent=name+(krestivaVenueFavorites.has(String(code))?' ★':'');
  const nightKnown=nightValue===true||nightValue===false||nightValue===1||nightValue===0||['true','false','1','0','night','day','ナイター','デイ'].includes(String(nightValue??'').toLowerCase());
  const mode=document.createElement('span');mode.className='kr-v-mode';
  const isNight=isMidnight||nightValue===true||nightValue===1||['true','1','night','ナイター'].includes(String(nightValue??'').toLowerCase());
  mode.textContent=isMidnight?'🌌 ミッドナイト':nightKnown?(isNight?'🌙 ナイター':'☀️ デイ'):'時間帯未確認';
  mode.classList.toggle('is-mode-midnight',isMidnight);
  // Keep the two-column grid slot stable, but don't show irrelevant time-band data after the venue ends.
  mode.style.visibility=(ended||rawStatus==='未開催')?'hidden':'visible';
  mode.classList.toggle('is-mode-unavailable',!nightKnown&&!isMidnight&&!ended&&rawStatus!=='未開催');
  button.classList.toggle('nighttime',isNight);
  button.classList.toggle('midnight-mode',isMidnight);
  button.classList.toggle('daytime',nightKnown&&!isNight);
  const raceMeta=document.createElement('span');raceMeta.className='kr-iphone-race-meta';
  raceMeta.innerHTML=ended?'本日の開催終了':rawStatus==='未開催'?'本日未開催':!info?'開催情報未取得':'次のレース <b>'+(info.current_race?String(info.current_race)+'R':'未確認')+'</b>';
  const state=document.createElement('span');state.className='kr-v-status';state.textContent=status;
  const meta=document.createElement('span');meta.className='kr-v-detail';
  meta.textContent=info?.current_deadline?String(info.current_deadline):'未取得';
  // Ended / not-scheduled venues have no upcoming deadline; retain the grid slot without a misleading dash.
  meta.style.visibility=(ended||rawStatus==='未開催')?'hidden':'visible';
  const countdown=document.createElement('span');countdown.className='kr-iphone-countdown';
  if(ended||rawStatus==='未開催'||!info||!info.current_deadline){countdown.hidden=true;}
  else{countdown.dataset.deadline=String(info.current_deadline);countdown.dataset.racedate=selectedRaceDate();countdown.textContent='残り時間を確認中';}
  button.classList.toggle('is-finished',ended);
  button.classList.toggle('is-not-scheduled',rawStatus==='未開催');
  button.classList.toggle('is-unavailable',!info);
  state.classList.toggle('is-finished',ended);state.classList.toggle('is-not-scheduled',rawStatus==='未開催');state.classList.toggle('is-unavailable',!info);button.append(title,mode,state,meta,raceMeta,countdown);
  const ariaParts=[name,status];
  if(!ended&&rawStatus!=='未開催')ariaParts.push(mode.textContent,'締切 '+meta.textContent);
  button.setAttribute('aria-label',ariaParts.filter(Boolean).join('・'));button.addEventListener('click',event=>{event.preventDefault();selectKrestivaHubVenue(event.currentTarget.dataset.venueCode);});grid.appendChild(button);
 });
 // When the active-only view is showing today's races, keep the detail panel aligned
 // with a currently active venue instead of leaving a stale previously selected venue.
 if(krestivaRaceFilter==='active'&&hasFeed&&active>0&&selectedRaceDate()===localDateString().replaceAll('-','')){
  const selectedInfo=venueInfo(selected);
  if(!venueIsActive(selectedInfo)){
   const firstActive=entries.find(([code])=>venueIsActive(venueInfo(code)));
   const targetCode=firstActive?String(firstActive[0]):'';
   const targetInfo=targetCode?venueInfo(targetCode):null;
   const alignKey=selectedRaceDate()+':'+targetCode;
   if(targetCode&&targetInfo&&window.__krActiveVenueAutoAlignKey!==alignKey){
    window.__krActiveVenueAutoAlignKey=alignKey;
    const venueInput=document.getElementById('venue');
    const raceInput=document.getElementById('race');
    const integratedVenue=document.getElementById('krxVenueSelect');
    const targetRace=Math.min(12,Math.max(1,Number(targetInfo.current_race)||1));
    if(venueInput)venueInput.value=targetCode;
    if(integratedVenue)integratedVenue.value=targetCode;
    if(raceInput)raceInput.value=String(targetRace);
    updateVenueLabel();
    setTimeout(()=>{selectRaceAndLoad(targetRace,'race').catch(error=>console.warn('Active venue detail sync failed',error));},0);
   }
  }
 }
 if(!grid.children.length){
  const empty=document.createElement('div');empty.className='kr-race-empty';
  if(krestivaRaceFilter==='favorites'){
   empty.textContent='お気に入りの競艇場はまだありません。場を選んで☆お気に入りに登録できます。';
  }else if(krestivaRaceFilter==='active'&&!hasFeed){
   empty.textContent='開催情報を確認中です。取得でき次第、開催中の競艇場を表示します。';
   empty.classList.add('is-loading');
  }else if(krestivaRaceFilter==='active'&&active===0){
   empty.classList.add('is-empty-active');
   if(allScheduledEnded)empty.classList.add('is-day-finished');
   const title=document.createElement('strong');title.textContent=allScheduledEnded?'本日の開催は終了しました。':'現在、開催中の競艇場はありません。';
   const detail=document.createElement('span');detail.textContent=allScheduledEnded?'本日の開催場 '+finishedToday+'場はすべて終了しています。全国24場の確認や終了レースの結果照合ができます。':'未開催・終了の場は一覧から隠しています。全国24場を確認する場合は下のボタンを押してください。';
   const show=document.createElement('button');show.type='button';show.className='kr-empty-showall';show.textContent='全国24場を表示';
   show.addEventListener('click',()=>setKrestivaRaceFilter('all'));
   empty.append(title,detail,show);
  }else{
   empty.textContent='該当する競艇場はありません。絞り込み条件を確認してください。';
  }
  grid.appendChild(empty);
 }
 grid.classList.toggle('has-single-venue',grid.querySelectorAll('.kr-race-venue').length===1);
 updateKrestivaFavoriteButton();
 updateKrestivaCountdowns();
}
let krestivaCountdownTimer=null;
function updateKrestivaCountdowns(){
 // iPhone Safari: skip per-second DOM work while the app is backgrounded.
 if(document.visibilityState==='hidden')return;
 const now=Date.now();
 document.querySelectorAll('#krRaceVenueGrid .kr-iphone-countdown').forEach(node=>{
  const match=String(node.dataset.deadline||'').match(/^(\d{1,2}):(\d{2})$/);
  const date=String(node.dataset.racedate||'');
  if(node.hidden)return;
  if(!match||!/^\d{8}$/.test(date)){node.textContent='締切未取得';node.classList.remove('is-warning','is-urgent','is-critical','is-expired');return;}
  const target=new Date(Number(date.slice(0,4)),Number(date.slice(4,6))-1,Number(date.slice(6,8)),Number(match[1]),Number(match[2]),0,0).getTime();
  const diff=target-now;
  if(diff<=0){node.textContent='締切時刻';node.classList.add('is-expired');node.classList.remove('is-warning','is-urgent');return;}
  node.classList.remove('is-expired');
  const totalSeconds=Math.floor(diff/1000),hours=Math.floor(totalSeconds/3600),minutes=Math.floor((totalSeconds%3600)/60),seconds=totalSeconds%60;
  node.classList.toggle('is-critical',diff<=60*1000);
  node.classList.toggle('is-urgent',diff>60*1000&&diff<=5*60*1000);
  node.classList.toggle('is-warning',diff>5*60*1000&&diff<=10*60*1000);
  node.textContent=hours>0?'あと'+hours+'時間'+String(minutes).padStart(2,'0')+'分':minutes>0?'あと'+minutes+'分'+String(seconds).padStart(2,'0')+'秒':'あと'+seconds+'秒';
 });
}
if(!krestivaCountdownTimer)krestivaCountdownTimer=setInterval(updateKrestivaCountdowns,1000);
function dailyVenueFetchClock(){
  const parts=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Tokyo',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).formatToParts(new Date());
  const values={};for(const part of parts)if(part.type!=='literal')values[part.type]=Number(part.value);
  return values;
}
function isDailyVenueFetchPaused(dateValue=selectedRaceDate()){
  // The server-side schedule scanner already fetches the official daily feed
  // before 07:00 JST. Do not hide that available data behind a client-side gate.
  return false;
}
function msUntilDailyVenueFetchStart(){
  const now=dailyVenueFetchClock();
  return Math.max(1000,(7-now.hour)*3600000-now.minute*60000-now.second*1000);
}
function showDailyVenueFetchWait(){
  const message='当日開催情報は7:00から自動取得します。';
  const updated=document.getElementById('krIphoneUpdatedAt');if(updated)updated.textContent=message;
  const hub=document.getElementById('krRaceHubStatus');if(hub)hub.textContent=message+' それまでは公式サイトへの自動アクセスを停止しています。';
  const modalStatus=document.getElementById('venueRefreshStatus');if(modalStatus)modalStatus.textContent=message;
  const detailStatus=document.getElementById('krRaceSelectedStatus');if(detailStatus)detailStatus.textContent=message;
  const dailyStatus=document.getElementById('dailyRaceStatus');if(dailyStatus)dailyStatus.textContent=message;
}
async function loadKrestivaVenueDetail(){
 const venue=String(document.getElementById('venue')?.value||'14');
 const date=selectedRaceDate(),name=venueNames[Number(venue)]||'競艇場';
 const status=document.getElementById('krRaceSelectedStatus'),rows=document.getElementById('krRaceDetailRows');
 const dateNode=document.getElementById('krRaceInfoDate'),gradeNode=document.getElementById('krRaceInfoGrade');
 const waterNode=document.getElementById('krRaceInfoWater'),windNode=document.getElementById('krRaceInfoWind');
 const title=document.getElementById('krRaceListTitle');
 const dateText=date.length===8?date.slice(0,4)+'年'+Number(date.slice(4,6))+'月'+Number(date.slice(6,8))+'日':date;
 if(status)status.textContent='レース情報を取得中…';
 if(title)title.textContent='レース一覧（'+name+'）';
 if(dateNode)dateNode.textContent=dateText;
 const info=venueInfo(venue);
 if(gradeNode)gradeNode.textContent=info?.grade||'公式情報待ち';
 if(waterNode)waterNode.textContent=info?.status||'公式情報待ち';
 if(windNode)windNode.textContent=info?.current_deadline?'次の締切 '+info.current_deadline:'締切時刻未取得';
 if(rows)rows.innerHTML='<tr><td colspan="6">レース一覧を読み込んでいます…</td></tr>';
 if(isDailyVenueFetchPaused(date)){showDailyVenueFetchWait();if(rows)rows.innerHTML='<tr><td colspan="6">当日分のレース情報は7:00から自動取得します。</td></tr>';return;}
 const cacheKey=venue+':'+date;
 try{
  let data=krestivaVenueDetailCache[cacheKey];
  if(data&&!isVenueRacePayloadForSelection(data,venue,date)){delete krestivaVenueDetailCache[cacheKey];data=null;}
  if(!data||Date.now()-data.savedAt>180000){
   const response=await fetch('/api/venue/'+encodeURIComponent(venue)+'/races/today?date='+date,{cache:'no-store'});
   if(!response.ok)throw new Error('HTTP '+response.status);
   data=await response.json();
   if(!isVenueRacePayloadForSelection(data,venue,date))throw new Error('開催場・開催日・大会名が選択内容と一致しません。誤表示防止のため表示を停止しました。');
   data.savedAt=Date.now();krestivaVenueDetailCache[cacheKey]=data;
  }
  if(!isVenueRacePayloadForSelection(data,venue,date))throw new Error('保存済みレース情報の開催場・開催日・大会名が一致しません。');
  if(venue!==String(document.getElementById('venue')?.value||'')||date!==selectedRaceDate())return;
  const races=Array.isArray(data.races)?data.races:[];
  const liveCount=document.getElementById('krRaceLiveCount');
  if(liveCount)liveCount.textContent=races.length+'R';
  const aiCount=document.getElementById('krRaceAiCount');
  if(aiCount)aiCount.textContent='取得中…';
  if(!races.length){
   if(rows)rows.innerHTML='<tr><td colspan="6">この日付の出走表はまだ公開されていません。</td></tr>';
   if(status)status.textContent=data.warning||'この競艇場の出走表は公開待ちです。';
   if(aiCount)aiCount.textContent='0R';
   return;
  }
  if(rows)rows.innerHTML='';
  const nowMs=Date.now(),todayKey=localDateString().replaceAll('-','');
  const selectedRaceNo=Number(document.getElementById('race')?.value||1);
  const visibleRaces=races.filter(r=>{
   // Always retain the user's selected race in the detail list, even after
   // its deadline or result confirmation. Other completed races stay hidden.
   if(Number(r.race_no)===selectedRaceNo)return true;
   if(r.has_result||String(r.status||'').trim()==='結果確定')return false;
   const close=Date.parse(String(r.closed_at||''));
   if(date<=todayKey&&Number.isFinite(close)&&close<nowMs)return false;
   return true;
  });
  const sorted=visibleRaces.slice().sort((x,y)=>Number(x.race_no)-Number(y.race_no));
  const rowByRace=new Map();
  if(!sorted.length){
   if(rows)rows.innerHTML='<tr><td colspan="6">本日の未開催・締切前レースはありません。</td></tr>';
   if(status)status.textContent='この日の開催は終了しました。';
   if(liveCount)liveCount.textContent='0R';
   if(aiCount)aiCount.textContent='0R';
   return;
  }
  if(liveCount)liveCount.textContent=sorted.length+'R';
  sorted.forEach(r=>{
   const tr=document.createElement('tr'),raceNo=Number(r.race_no)||1;
   if(Number(document.getElementById('race')?.value||1)===raceNo)tr.classList.add('selected');
   const rawClose=String(r.closed_at||'');
   const timeMatch=rawClose.match(/(?:T|^|\s)(\d{1,2}:\d{2})/);
   const deadline=timeMatch?timeMatch[1].padStart(5,'0'):'—';
   const rawStatus=String(r.status||'').trim();
   const statusLabel=r.has_result?'結果確定':(/開催時刻確認中|開催状況確認中|状況確認中|時刻未取得/.test(rawStatus)?'進行情報未取得':(rawStatus||'進行情報未取得'));
   const cells=[raceNo+'R',deadline,'—','—',statusLabel,'未検証'];
   cells.forEach((value,index)=>{
    const td=document.createElement('td');
    if(index===2){const badge=document.createElement('span');badge.className='ai-grade ai-pending';badge.textContent='未';td.append(badge)}
    else if(index===3){const span=document.createElement('span');span.className='interest';span.textContent='—';td.append(span)}
    else if(index===5){const badge=document.createElement('span');badge.className='kr-odds-verdict kr-odds-unchecked';badge.textContent='未検証';td.append(badge)}
    else td.textContent=String(value);
    tr.append(td);
   });
   tr.addEventListener('click',()=>{
    selectRace(raceNo);persistSelectedRaceState();
    document.querySelectorAll('#krRaceDetailRows tr').forEach(x=>x.classList.remove('selected'));
    tr.classList.add('selected');
   });
   rows?.append(tr);rowByRace.set(raceNo,tr);
  });
  if(status)status.textContent=name+'の出走表 '+sorted.length+'レースを取得しました。AI予想データを照合しています。';
  // Read the saved BOATERS AI snapshot for each race. Missing snapshots stay "未".
  let received=0;
   const statusResponse=await fetch('/api/predictions/venue-status/'+date+'/'+encodeURIComponent(venue),{cache:'no-store'});
   if(!statusResponse.ok)throw new Error('AI予想保存状況 HTTP '+statusResponse.status);
   const savedStatus=await statusResponse.json();
   const savedByRace=new Map((Array.isArray(savedStatus.saved_races)?savedStatus.saved_races:[]).map(item=>[Number(item.race_no),item]));
   const evaluatedRaces=new Set(Array.isArray(savedStatus.evaluated_races)?savedStatus.evaluated_races.map(Number):[]);
   const savedRaceNos=new Set(savedByRace.keys());
   const evaluatedSavedRaces=new Set([...evaluatedRaces].filter(raceNo=>savedRaceNos.has(raceNo)));
   // Read isolated Apify audit verdicts; this endpoint never changes live odds or bankroll data.
   const apifyAuditResponse=await fetch('/api/odds/apify-audit/daily?date='+encodeURIComponent(date),{cache:'no-store'});
   const apifyAuditData=apifyAuditResponse.ok?await apifyAuditResponse.json():{items:[]};
   const apifyAuditByRace=new Map((Array.isArray(apifyAuditData.items)?apifyAuditData.items:[])
    .filter(item=>Number(item.venue)===Number(venue))
    .map(item=>[Number(item.race_no),item]));
   sorted.forEach(race=>{
    const raceNo=Number(race.race_no)||1;
    const saved=savedByRace.get(raceNo);
    const row=rowByRace.get(raceNo);
    const apifyAudit=apifyAuditByRace.get(raceNo);
    if(row&&apifyAudit){
     const verdictCell=row.children[5],verdict=verdictCell?.querySelector('.kr-odds-verdict');
     const combined=Number(apifyAudit.combined_odds);
     const verdictStatus=apifyAudit.combined_odds_status|| (Number.isFinite(combined)&&combined>0?(combined<1?'below_1_no_bet':'review_required'):'not_calculated');
     if(verdict){
      if(verdictStatus==='below_1_no_bet'){verdict.textContent='見送り '+combined.toFixed(2);verdict.className='kr-odds-verdict kr-odds-no-bet';}
      else if(verdictStatus==='review_required'){verdict.textContent='要確認 '+(Number.isFinite(combined)?combined.toFixed(2):'');verdict.className='kr-odds-verdict kr-odds-review';}
      else if(verdictStatus==='not_calculated'){verdict.textContent='未計算';verdict.className='kr-odds-verdict kr-odds-review';}
      else {verdict.textContent='未検証';}
     }
    }
    if(saved){
     received++;
     if(row){
      const badge=row.children[2]?.querySelector('.ai-grade');
      if(badge){badge.textContent='予想済';badge.classList.remove('ai-pending');badge.classList.add('ai-received');}
      const interest=row.children[3]?.querySelector('.interest');
      if(interest){
       const heads=Array.isArray(saved.heads)?saved.heads:[];
       const top=saved.boat_ranking?.[0]?.boat;
       interest.textContent=heads.length?'頭 '+heads.join('・'):(top?'1位 '+top+'号艇':'予想あり');
      }
     }
    }
    if(row&&evaluatedRaces.has(raceNo)){
     const statusCell=row.children[4];
     if(statusCell)statusCell.textContent='結果照合済み';
    }
   });
   if(aiCount)aiCount.textContent=received+'R';
   const resultCount=document.getElementById('krRaceEvaluatedCount');if(resultCount)resultCount.textContent=evaluatedSavedRaces.size+'R';
   const progress=document.getElementById('krRaceProgress');if(progress)progress.textContent=savedRaceNos.size?Math.round(evaluatedSavedRaces.size/savedRaceNos.size*100)+'%':'—';
   if(status)status.textContent=name+'：選択中 '+selectedRaceNo+'R／表示中の出走表 '+sorted.length+'R／保存済みAI予想 '+received+'R／保存済み予想の結果照合 '+evaluatedSavedRaces.size+'R。';
  }catch(error){
  if(venue!==String(document.getElementById('venue')?.value||''))return;
  if(rows)rows.innerHTML='<tr><td colspan="6">レース一覧を取得できません：'+String(error.message||error)+'</td></tr>';
  if(status)status.textContent='最新情報の取得に失敗しました。更新ボタンで再試行できます。';
 }
}

if(!document.getElementById('krOddsVerdictStyles')){
 const style=document.createElement('style');style.id='krOddsVerdictStyles';
 style.textContent='.kr-odds-verdict{display:inline-block;padding:5px 7px;border-radius:8px;font-size:10px;font-weight:800;white-space:nowrap}.kr-odds-unchecked{background:#26384b;color:#c6d5e4}.kr-odds-no-bet{background:#54272b;color:#ffc3c7}.kr-odds-review{background:#51421f;color:#ffe0a3}';
 document.head.appendChild(style);
}
function bindVenuePickerInteractions(){
 const modal=document.getElementById('venueModal');
 if(!modal||modal.dataset.interactionsBound==='1')return;
 modal.dataset.interactionsBound='1';
 modal.addEventListener('click',event=>{
  const filter=event.target.closest('[data-venue-filter]');
  if(filter){event.preventDefault();event.stopPropagation();setVenueFilter(filter.dataset.venueFilter);return;}
  const close=event.target.closest('.modal-close');
  if(close){event.preventDefault();event.stopPropagation();closeVenuePicker();return;}
  const tile=event.target.closest('button.venue-tile');
  if(tile){
   event.preventDefault();event.stopPropagation();
   const code=String(tile.dataset.venue||'');
   if(!venueNames[Number(code)])return;
   const info=venueInfo(code);
   const venue=document.getElementById('venue'),race=document.getElementById('race');
   venue.value=code;
   const targetRace=Number(info?.current_race)||Number(race.value)||1;
   race.value=String(targetRace);
   closeVenuePicker();
   updateVenueLabel();
   selectRace(targetRace);
   switchMainTab('odds');
   const oddsPanel=document.querySelector('[data-panel="odds"]');
   if(oddsPanel)oddsPanel.scrollIntoView({behavior:'smooth',block:'start'});
   scheduleSelectedOfficialOddsFetch('開催場選択');
  }
 },false);
 modal.addEventListener('click',event=>{if(event.target===modal)closeVenuePicker()});
}
function openVenuePicker(){
  bindVenuePickerInteractions();
  document.body.classList.add('venue-picker-open');
  document.getElementById('venueModal').classList.add('show');
  // Render the already loaded date-matched cache before starting network refresh.
  if(venueStatusSavedDate===selectedRaceDate()&&Object.keys(venueStatusData).length){
    document.getElementById('venueModalTitle').textContent='競艇場を選択（保存済み開催情報）';
  }
  setVenueFilter('active');
  startVenueAutoRefresh();
}
const SELECTED_RACE_STATE_KEY='krestivaSelectedRaceStateV1';
function persistSelectedRaceState(){try{localStorage.setItem(SELECTED_RACE_STATE_KEY,JSON.stringify({date:document.getElementById('raceDate')?.value||localDateString(),venue:String(document.getElementById('venue')?.value||'14'),race:Number(document.getElementById('race')?.value||1),savedAt:Date.now()}))}catch(_){}}
function restoreSelectedRaceState(){try{const state=JSON.parse(localStorage.getItem(SELECTED_RACE_STATE_KEY)||'null')||{};const params=new URLSearchParams(window.location.search);const queryDate=params.get('date'),queryVenue=params.get('venue'),queryRace=params.get('race');const date=/^\d{4}-\d{2}-\d{2}$/.test(String(queryDate||''))?queryDate:localDateString();const venue=Number(queryVenue||state.venue||14),race=Number(queryRace||state.race||1);if(venue>=1&&venue<=24&&race>=1&&race<=12){document.getElementById('raceDate').value=date;document.getElementById('venue').value=String(venue);document.getElementById('race').value=String(race);updateVenueLabel();selectRace(race);persistSelectedRaceState();document.getElementById('dailyRaceTitle').textContent=date===localDateString()?'本日のレース一覧':date===localDateString(-1)?'前日のレース一覧':date+'のレース一覧'}}catch(_){}}
function localDateString(offsetDays=0){const d=new Date();d.setDate(d.getDate()+offsetDays);return [d.getFullYear(),String(d.getMonth()+1).padStart(2,'0'),String(d.getDate()).padStart(2,'0')].join('-')}
function selectedRaceDate(){return (document.getElementById('raceDate')?.value||localDateString()).replaceAll('-','')}
function setRaceDate(offsetDays){document.getElementById('raceDate').value=localDateString(offsetDays);onRaceDateChange()}
function onRaceDateChange(){const v=document.getElementById('raceDate').value;persistSelectedRaceState();document.getElementById('dailyRaceTitle').textContent=v===localDateString()?'本日のレース一覧':v===localDateString(-1)?'前日のレース一覧':v+'のレース一覧';updateCurrentRaceBanner();racePage=1;scheduleSelectedOfficialOddsFetch('開催日変更');refreshRaceData().then(async()=>{if(document.querySelector('[data-panel="ai"]')?.hidden===false){const status=document.getElementById('headStatus');if(status)status.textContent='開催日変更：最新データを取得しています…';const loaded=await loadLive(75000,true,true);if(status)status.textContent=loaded?'最新データを取得しました。手動で頭候補を選択できます。':'取得失敗：前回データを保持しています。';}})}
async function refreshRaceData(){await loadVenueRaces()}
let venueRefreshTimer=null;
let venueRefreshInFlight=false;
let venueStatusRetryTimer=null;
function scheduleVenueStatusRetry(requestedDate){
  if(venueStatusRetryTimer)clearTimeout(venueStatusRetryTimer);
  const waitUntilSeven=isDailyVenueFetchPaused(requestedDate);
  venueStatusRetryTimer=setTimeout(()=>{
    venueStatusRetryTimer=null;
    if(requestedDate!==selectedRaceDate())return;
    if(isDailyVenueFetchPaused(requestedDate)){scheduleVenueStatusRetry(requestedDate);return;}
    const racePanel=document.querySelector('[data-panel="race"]');
    if(document.visibilityState==='visible'&&racePanel&&!racePanel.hidden){
      refreshVenueStatuses();
    }else{
      scheduleVenueStatusRetry(requestedDate);
    }
  },waitUntilSeven?msUntilDailyVenueFetchStart():5*60*1000);
}
async function refreshVenueStatuses(force=false){
  if(!force&&isDailyVenueFetchPaused()) {showDailyVenueFetchWait();scheduleVenueStatusRetry(selectedRaceDate());return;}
  if(venueRefreshInFlight)return;
  venueRefreshInFlight=true;
  const requestedDate=selectedRaceDate();
  if(venueStatusSavedDate!==requestedDate){
    venueStatusData={};
    venueStatusSavedDate='';
    venueStatusCacheSavedAt=0;
  }
  const statusNode=document.getElementById('venueRefreshStatus');
  const controller=new AbortController();
  const timeoutId=setTimeout(()=>controller.abort(),20000);
  if(statusNode)statusNode.textContent='最新の開催情報を取得中…';
  try{
    const response=await fetch('/api/venues/today?date='+requestedDate+'&refresh=false',{cache:'no-store',signal:controller.signal});
    let data={};try{data=await response.json()}catch(_){}
    if(!response.ok)throw new Error('HTTP '+response.status+'：'+(data.detail||'サーバーから詳細エラーが返りませんでした。'));
    if(requestedDate!==selectedRaceDate())return;
    if(!data.venues||typeof data.venues!=='object')throw new Error('開催情報の形式が正しくありません');
    if(venueStatusRetryTimer){clearTimeout(venueStatusRetryTimer);venueStatusRetryTimer=null;}
    venueStatusData=data.venues;
    venueStatusSavedDate=String(data.date||requestedDate);
    venueStatusCacheSavedAt=Date.now();
    const refreshedAt=new Date();
    const refreshedLabel=document.getElementById('krIphoneUpdatedAt');
    if(refreshedLabel)refreshedLabel.textContent='開催情報 更新 '+refreshedAt.toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
    try{localStorage.setItem(VENUE_STATUS_CACHE_KEY,JSON.stringify({date:venueStatusSavedDate,venues:venueStatusData,savedAt:venueStatusCacheSavedAt}))}catch(_){}
    renderKrestivaRaceHub();
    const entries=Object.keys(venueNames);
    const activeCount=entries.filter(code=>venueIsActive(venueInfo(code))).length;
    const todayCount=entries.filter(code=>!!venueInfo(code)).length;
    // Keep the active-only filter selected even when no venues are racing.
    // Do not silently fall back to today's full schedule (which includes ended venues).
    const dateLabel=data.date?('（'+data.date.slice(4,6)+'/'+data.date.slice(6,8)+'）'):'';
    document.getElementById('venueModalTitle').textContent='競艇場を選択'+dateLabel;
    document.querySelectorAll('[data-venue-filter]').forEach(button=>button.classList.toggle('active',button.dataset.venueFilter===venueFilter));
    renderVenueTiles();
    const scheduled=entries.filter(code=>{const state=String(venueInfo(code)?.status||'').trim();return !!venueInfo(code)&&state!==''&&state!=='未開催'&&state!=='情報待ち';});
    const finished=scheduled.filter(code=>String(venueInfo(code)?.status||'').trim()==='終了').length;
    const allEnded=scheduled.length>0&&finished===scheduled.length&&activeCount===0;
    if(statusNode)statusNode.textContent=allEnded?'本日の開催は終了しました（開催場 '+finished+'場）。': '最新情報に更新済み：'+todayCount+'場／開催中 '+activeCount+'場';
  }catch(error){
    const hasSaved=venueStatusSavedDate===requestedDate&&Object.keys(venueStatusData).length>0;
    const detail=String(error?.message||error||'取得エラー');
    const pending=/まだ公開されていません|データ公開後|HTTP 502|HTTP 503/i.test(detail);
    const refreshedLabel=document.getElementById('krIphoneUpdatedAt');
    const retryText='5分後に自動再確認します。';
    if(refreshedLabel)refreshedLabel.textContent=(pending?'当日データ公開待ち':'開催情報の取得に失敗')+'｜'+retryText;
    const countLabel=document.getElementById('krIphoneVenueCount');
    if(countLabel&&!hasSaved)countLabel.textContent='開催状況確認中';
    const activeLabel=document.getElementById('krIphoneActiveFilter');
    if(activeLabel&&!hasSaved)activeLabel.textContent='開催中（確認中）';
    const hubStatus=document.getElementById('krRaceHubStatus');
    if(hubStatus&&!hasSaved)hubStatus.textContent=(pending?'当日分の公式レースデータはまだ公開されていません。':'開催情報を取得できませんでした。')+'開催なしとは判定せず、'+retryText;
    document.getElementById('venueModalTitle').textContent=hasSaved?'競艇場を選択（保存済み情報・更新失敗）':'競艇場を選択（当日データ公開待ち）';
    if(statusNode)statusNode.textContent=(pending?'当日レースデータはまだ公開されていません。':'最新情報の更新に失敗：'+(error?.name==='AbortError'?'通信タイムアウト':detail))+' '+retryText;
    renderKrestivaRaceHub();
    renderVenueTiles();
    scheduleVenueStatusRetry(requestedDate);
  }finally{
    clearTimeout(timeoutId);
    venueRefreshInFlight=false;
  }
}
function startVenueAutoRefresh(){
  if(venueRefreshTimer)clearInterval(venueRefreshTimer);
  if(isDailyVenueFetchPaused()){showDailyVenueFetchWait();scheduleVenueStatusRetry(selectedRaceDate());}
  else refreshVenueStatuses();
  venueRefreshTimer=setInterval(()=>{
    if(document.getElementById('venueModal')?.classList.contains('show')&&!isDailyVenueFetchPaused())refreshVenueStatuses();
  },5*60*1000);
}
function closeVenuePicker(){
  document.getElementById('venueModal').classList.remove('show');
  document.body.classList.remove('venue-picker-open');
  if(venueRefreshTimer){clearInterval(venueRefreshTimer);venueRefreshTimer=null;}
}
document.addEventListener('keydown',event=>{if(event.key==='Escape')closeVenuePicker()});

let oddsBoardRows=[];
let oddsBoardSort='normal';
let oddsAutoRefreshTimer=null;
let safariConnectionStatusTimer=null;
let fundOddsRefreshTimer=null;
let fundOddsFetchInProgress=false;
let fundOddsRetryCount=0;
let fundOddsRetryTimer=null;
function scheduleFundOddsRetry(reason=''){
 if(fundOddsRetryTimer||isFundRaceDeadlineReached())return;
 if(fundOddsRetryCount>=3){
  setFundOddsAutoStatus('自動再取得を3回試しましたが、120点そろいません。30秒後に再確認します。'+(reason?'（'+reason+'）':''),'warn');
  return;
 }
 fundOddsRetryCount++;
 const attempt=fundOddsRetryCount;
 setFundOddsAutoStatus('オッズ不足 '+attempt+'/3回目の自動再取得を予約しました。4秒後に再確認します。','warn');
 fundOddsRetryTimer=setTimeout(()=>{fundOddsRetryTimer=null;refreshFundOdds();},4000);
}

let oddsAutoRetryInProgress=false;
function raceDeadlineMsFor(dateValue,venueValue,raceValue){
 const date=String(dateValue||'').replaceAll('-','');
 const venue=Number(venueValue||0),race=Number(raceValue||0);
 if(date.length!==8||!venue||!race)return null;
 const raceList=typeof venueRaceCache!=='undefined'?venueRaceCache.get(String(venue)+':'+date):null;
 const item=raceList?.races?.find(row=>Number(row.race_no)===race);
 const raw=String(item?.closed_at||'').trim();
 if(raw){
  let normalized=raw;
  if(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(normalized))normalized=normalized.replace(' ','T');
  if(!/(Z|[+-]\d{2}:?\d{2})$/.test(normalized))normalized+='+09:00';
  const parsed=Date.parse(normalized);
  if(Number.isFinite(parsed))return parsed;
 }
 const selectedDate=(document.getElementById('raceDate')?.value||localDateString()).replaceAll('-','');
 const selectedVenue=Number(document.getElementById('venue')?.value||0);
 const selectedRace=Number(document.getElementById('race')?.value||0);
 if(date===selectedDate&&venue===selectedVenue&&race===selectedRace&&aiPreviewDeadlineMs!=null&&Number.isFinite(Number(aiPreviewDeadlineMs)))return Number(aiPreviewDeadlineMs);
 return null;
}
function isSelectedRaceDeadlineReached(){
 const ms=raceDeadlineMsFor(document.getElementById('raceDate')?.value,document.getElementById('venue')?.value,document.getElementById('race')?.value);
 return Number.isFinite(ms)&&Date.now()>=ms;
}
function isFundRaceDeadlineReached(){
 const ms=raceDeadlineMsFor(document.getElementById('fundDate')?.value,document.getElementById('fundVenue')?.value,document.getElementById('fundRace')?.value);
 return Number.isFinite(ms)&&Date.now()>=ms;
}
function stopRaceOddsAutoRefresh(message='締切時刻に到達したため、自動取得を停止しました。'){
 if(oddsRefreshTimer){clearInterval(oddsRefreshTimer);oddsRefreshTimer=null;}
 if(oddsAutoRefreshTimer){clearInterval(oddsAutoRefreshTimer);oddsAutoRefreshTimer=null;}
 if(fundOddsRefreshTimer){clearInterval(fundOddsRefreshTimer);fundOddsRefreshTimer=null;}
 if(fundOddsRetryTimer){clearTimeout(fundOddsRetryTimer);fundOddsRetryTimer=null;}
 const oddsStatus=document.getElementById('oddsStatus');
 if(oddsStatus)oddsStatus.textContent=message;
 const fundStatus=document.getElementById('fundOddsAutoStatus');
 if(fundStatus)fundStatus.textContent=message;
}
async function autoLoadOddsWithRetry(){
  if(oddsAutoRetryInProgress)return false;
  oddsAutoRetryInProgress=true;
  try{
    // Keep the return-to-app path responsive: one immediate check plus two
    // short retries for the Safari import persistence race.
    for(let attempt=1;attempt<=3;attempt++){
      if(isSelectedRaceDeadlineReached()){
        stopRaceOddsAutoRefresh('締切時刻に到達したため、自動再取得を停止しました。締切後のオッズは投票用に使用しません。');
        return false;
      }
      const status=document.getElementById("oddsStatus");
      if(status)status.textContent=attempt===1
        ?"Safari保存済みオッズを確認中…"
        :"保存反映を待って再確認中…（"+attempt+"/3）";
      const ok=await loadOdds(true);
      if(ok)return true;
      if(attempt<3)await new Promise(resolve=>setTimeout(resolve,attempt===1?350:650));
    }
    const status=document.getElementById("oddsStatus");
    if(status)status.textContent="最新データがまだ届いていません。BOATERSの送信完了後に「受信した最新120点を反映」を押してください。";
    return false;
  }finally{
    oddsAutoRetryInProgress=false;
  }
}
let dashboardUpcomingRows=[];
let dashboardUpcomingRefreshTimer=null;
let dashboardUpcomingFetchInFlight=false;
let dashboardUpcomingLastFetchAt=0;
(function ensureUpcomingLaunchStyles(){if(document.getElementById('krestiva-upcoming-launch-styles'))return;const style=document.createElement('style');style.id='krestiva-upcoming-launch-styles';style.textContent="\n/* Unified navy card and explicit loading/empty/error states. */\n.dashboard-upcoming{background:linear-gradient(145deg,#102d49,#0a2036)!important;border:1px solid #315a79!important;border-radius:15px!important;overflow:hidden!important}\n.dashboard-upcoming>.dashboard-head{background:linear-gradient(145deg,#102d49,#0d2944)!important;color:#edf6ff!important;border:0!important;border-bottom:1px solid rgba(91,145,184,.35)!important;padding:12px 13px!important}\n.dashboard-upcoming>.dashboard-head h3{color:#edf6ff!important}\n.dashboard-upcoming>.dashboard-head .muted,#dashboardUpcomingClock{color:#b9cee0!important}\n.dashboard-upcoming .dashboard-boaters-launch{background:rgba(7,25,43,.38)!important}\n.dashboard-boaters-launch #openNextBoatersRaceButton[hidden]{display:none!important}\n.dashboard-boaters-launch.is-loading #openNextBoatersRaceButton,.dashboard-boaters-launch.is-error #openNextBoatersRaceButton{display:none!important}\n.dashboard-boaters-launch.is-loading #openNextBoatersRaceStatus{color:#b9cee0!important}\n.dashboard-boaters-launch.is-error #openNextBoatersRaceStatus{color:#ffd39b!important}\n.dashboard-upcoming-list[hidden]{display:none!important}\n\n\n/* High-specificity mobile override: preserve navy and keep refresh aligned to the right. */\nbody .wrap #homeDashboard .dashboard-upcoming{background:linear-gradient(145deg,#102d49,#0a2036)!important;color:#edf6ff!important;border:1px solid #315a79!important}\nbody .wrap #homeDashboard .dashboard-upcoming>.dashboard-upcoming-header{display:flex!important;flex-direction:row!important;flex-wrap:nowrap!important;align-items:center!important;justify-content:space-between!important;gap:10px!important;width:100%!important;min-width:0!important;padding:12px 13px!important;margin:0!important;background:linear-gradient(145deg,#102d49,#0d2944)!important;border:0!important;border-bottom:1px solid rgba(91,145,184,.35)!important}\nbody .wrap #homeDashboard .dashboard-upcoming-header-meta{display:flex!important;flex:1 1 auto!important;flex-direction:column!important;align-items:flex-start!important;min-width:0!important}\nbody .wrap #homeDashboard .dashboard-upcoming-header h3{color:#edf6ff!important}\nbody .wrap #homeDashboard .dashboard-upcoming-header #dashboardUpcomingClock{color:#b9cee0!important;white-space:normal!important}\nbody .wrap #homeDashboard .dashboard-upcoming-header #dashboardUpcomingRefresh{display:inline-flex!important;flex:0 0 auto!important;align-items:center!important;justify-content:center!important;min-width:72px!important;min-height:38px!important;margin:0!important;padding:7px 12px!important}\nbody .wrap #homeDashboard .dashboard-upcoming .dashboard-boaters-launch{background:rgba(7,25,43,.38)!important}\n\n\n/* Explicit ID-level contrast fixes: legacy styles targeted the title more specifically. */\nbody .wrap #homeDashboard .dashboard-upcoming #dashboardUpcomingTitle{display:block!important;visibility:visible!important;color:#f3f8ff!important;-webkit-text-fill-color:#f3f8ff!important;font-size:18px!important;font-weight:900!important;line-height:1.35!important;opacity:1!important}\nbody .wrap #homeDashboard .dashboard-upcoming #dashboardUpcomingClock{color:#bfd3e5!important;-webkit-text-fill-color:#bfd3e5!important;font-size:12px!important;line-height:1.4!important}\n";document.head.appendChild(style);})();
function renderUpcomingRaces(){
 const list=document.getElementById('dashboardUpcomingList');
 const clock=document.getElementById('dashboardUpcomingClock');
 if(!list)return;
 const now=Date.now();
 const rows=dashboardUpcomingRows
  .map(row=>({...row,remaining:Math.max(1,Math.ceil((row.deadlineMs-now)/60000))}))
  .filter(row=>row.deadlineMs>now&&row.deadlineMs-now<=60*60*1000)
  .sort((a,b)=>a.deadlineMs-b.deadlineMs)
  .slice(0,10);
 if(clock)clock.textContent='全国24場・締切まで60分以内 ／ '+new Date().toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit'})+'現在';
 const launch=document.getElementById('openNextBoatersRaceButton');
 const launchStatus=document.getElementById('openNextBoatersRaceStatus');
 const launchWrap=launch?.closest('.dashboard-boaters-launch');
 const nextTarget=rows.find(row=>row.deadlineMs>Date.now());
 const hasTarget=!!nextTarget;
 if(launch){
  launch.hidden=!hasTarget;
  launch.disabled=!hasTarget;
  launch.textContent='次の締切レースをこの画面で表示';
 }
 if(launchWrap){
  launchWrap.classList.remove('is-loading','is-error');
  launchWrap.classList.toggle('has-target',hasTarget);
  launchWrap.classList.toggle('no-target',!hasTarget);
 }
 if(launchStatus){
  launchStatus.textContent=hasTarget
   ?'次の対象：'+nextTarget.venueName+' '+nextTarget.raceNo+'R ／ 締切 '+nextTarget.time+'（あと'+nextTarget.remaining+'分）'
   :'現在、60分以内の対象レースはありません。次の開催を待っています。';
 }
 list.replaceChildren();
 list.hidden=!rows.length;
 if(!rows.length)return;
 rows.forEach(row=>{
  const item=document.createElement('button');item.type='button';item.className='dashboard-upcoming-row';
  item.setAttribute('aria-label',row.venueName+' '+row.raceNo+'R、締切 '+row.time+'。タップしてレースを開く');
  const time=document.createElement('span');time.className='dashboard-upcoming-time'+(row.remaining<=15?' is-urgent':'')+(row.remaining<=5?' is-critical':'');
  const timeValue=document.createElement('strong');timeValue.textContent=row.time;
  const left=document.createElement('small');left.textContent='あと'+row.remaining+'分';
  time.append(timeValue,left);
  const detail=document.createElement('span');detail.className='dashboard-upcoming-detail';
  const title=document.createElement('strong');title.textContent=row.venueName+' '+row.raceNo+'R';
  const subtitle=document.createElement('small');subtitle.textContent=row.title||'本日のレース';
  detail.append(title,subtitle);
  const arrow=document.createElement('span');arrow.className='dashboard-upcoming-arrow';arrow.textContent='›';
  item.append(time,detail,arrow);
  item.addEventListener('click',()=>openUpcomingRace(row));
  list.append(item);
 });
}

async function openNextBoatersRace(){
 const now=Date.now();
 const row=dashboardUpcomingRows.filter(x=>x.deadlineMs>now&&x.deadlineMs-now<=60*60*1000).sort((a,b)=>a.deadlineMs-b.deadlineMs)[0];
 const status=document.getElementById('openNextBoatersRaceStatus');
 const button=document.getElementById('openNextBoatersRaceButton');
 if(!row){if(status)status.textContent='対象レースがありません。「締切直近」の更新を押してください。';if(button)button.disabled=true;return;}
 if(status)status.textContent=row.venueName+' '+row.raceNo+'Rをこの画面に読み込んでいます…';
 if(button){button.disabled=true;button.textContent='レース切替中…';}
 try{
  const dateInput=document.getElementById('raceDate'),venueInput=document.getElementById('venue'),raceInput=document.getElementById('race');
  if(dateInput)dateInput.value=localDateString();
  if(venueInput)venueInput.value=String(row.venue);
  if(raceInput)raceInput.value=String(row.raceNo);
  persistSelectedRaceState();updateVenueLabel();
  await selectRaceAndLoad(row.raceNo,'odds');
  if(status)status.textContent=row.venueName+' '+row.raceNo+'Rに切替えました。このAI予想画面のまま表示しています。';
 }catch(error){
  if(status)status.textContent='レース切替に失敗しました：'+(error?.message||String(error));
 }finally{
  if(button){button.disabled=false;button.textContent='次の締切レースをこの画面で表示';}
 }
}
async function loadUpcomingRaces(force=false){
 const list=document.getElementById('dashboardUpcomingList');
 const refresh=document.getElementById('dashboardUpcomingRefresh');
 if(!list)return;
 // Home-tab handlers can fire more than once during startup/return. Suppress
 // duplicate requests and rapid repeat refreshes; explicit refresh bypasses cooldown.
 if(dashboardUpcomingFetchInFlight)return;
 if(!force&&dashboardUpcomingLastFetchAt&&Date.now()-dashboardUpcomingLastFetchAt<5000)return;
 dashboardUpcomingFetchInFlight=true;
 const launch=document.getElementById('openNextBoatersRaceButton');
 const status=document.getElementById('openNextBoatersRaceStatus');
 const wrap=launch?.closest('.dashboard-boaters-launch');
 if(launch){launch.hidden=true;launch.disabled=true;}
 if(wrap){wrap.classList.remove('has-target','no-target','is-error');wrap.classList.add('is-loading');}
 if(status)status.textContent='締切情報を読み込み中…';
 // Keep the last successful list visible while refreshing; never blank the home panel on a slow feed.
 if(!list.childElementCount)list.hidden=true;
 if(refresh){refresh.disabled=true;refresh.textContent='更新中…';}
 try{
  const date=localDateString().replaceAll('-','');
  const controller=new AbortController();
  const timeoutId=setTimeout(()=>controller.abort(),18000);
  let response;
  try{response=await fetch('/api/venues/today?date='+date+(force?'&refresh=true':''),{cache:'no-store',signal:controller.signal});}
  finally{clearTimeout(timeoutId);}
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
  const now=Date.now();
  const rows=[];
  const venues=data.venues&&typeof data.venues==='object'?data.venues:{};
  Object.entries(venues).forEach(([code,venue])=>{
   const name=venueNames[Number(code)]||('場'+code);
   (Array.isArray(venue.upcoming_races)?venue.upcoming_races:[]).forEach(race=>{
    const deadlineMs=Date.parse(race.deadline||'');
    if(!Number.isFinite(deadlineMs)||deadlineMs<=now||deadlineMs-now>60*60*1000)return;
    const deadline=new Date(deadlineMs);
    rows.push({venue:Number(code),venueName:name,raceNo:Number(race.race_no),deadlineMs,time:deadline.toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit'}),title:String(race.title||'')});
   });
  });
  dashboardUpcomingRows=rows.sort((a,b)=>a.deadlineMs-b.deadlineMs);
  renderUpcomingRaces();
 }catch(error){
  // Preserve the previous successful race list on network/API failure.
  if(!list.childElementCount)list.hidden=true;else list.hidden=false;
  const launch=document.getElementById('openNextBoatersRaceButton');
  const status=document.getElementById('openNextBoatersRaceStatus');
  const wrap=launch?.closest('.dashboard-boaters-launch');
  if(launch){launch.hidden=true;launch.disabled=true;}
  if(wrap){wrap.classList.remove('has-target','is-loading');wrap.classList.add('no-target','is-error');}
  if(status)status.textContent='締切情報を取得できません。通信を確認して「更新」を押してください。';
 }finally{
  dashboardUpcomingFetchInFlight=false;
  dashboardUpcomingLastFetchAt=Date.now();
  if(refresh){refresh.disabled=false;refresh.textContent='更新';}
 }
}
async function openUpcomingRace(row){
 const date=document.getElementById('raceDate');
 const venue=document.getElementById('venue');
 const race=document.getElementById('race');
 if(!date||!venue||!race)return;
 date.value=localDateString();
 venue.value=String(row.venue);
 race.value=String(row.raceNo);
 persistSelectedRaceState();
 updateVenueLabel();
 const status=document.getElementById('headStatus');
 if(status)status.textContent=row.venueName+' '+row.raceNo+'Rを読み込んでいます…';
 await selectRaceAndLoad(row.raceNo,'odds');
 if(status)status.textContent=row.venueName+' '+row.raceNo+'Rに切替えました。AI予想画面を維持しています。';
}
function startUpcomingRaceRefresh(){
 if(dashboardUpcomingRefreshTimer)clearInterval(dashboardUpcomingRefreshTimer);
 loadUpcomingRaces(false);
 dashboardUpcomingRefreshTimer=setInterval(()=>{
  renderUpcomingRaces();
  if(document.visibilityState!=='hidden'&&document.querySelector('[data-panel="home"]')?.hidden===false)loadUpcomingRaces(false);
 },60000);
}
async function loadHomeDashboard(force=false){
 const dateNode=document.getElementById('dashboardDate');
 const statusNode=document.getElementById('dashboardStatus');
 const refresh=document.getElementById('dashboardRefreshButton');
 if(!statusNode)return;
 // Show the last successful dashboard snapshot immediately while fresh data loads.
 const cacheKey='krestivaHomeDashboardCacheV1';
 const todayKey=localDateString().replaceAll('-','');
 let cachedDashboard=null;
 try{
  cachedDashboard=JSON.parse(localStorage.getItem(cacheKey)||'null');
  if(cachedDashboard&&cachedDashboard.date===todayKey&&Date.now()-Number(cachedDashboard.savedAt||0)<10*60*1000){
   if(dateNode&&cachedDashboard.dateText)dateNode.textContent=cachedDashboard.dateText+'（保存済み）';
   Object.entries(cachedDashboard.kpis||{}).forEach(([id,value])=>{const node=document.getElementById(id);if(node)node.textContent=value;});
   if(cachedDashboard.statusHTML)statusNode.innerHTML=cachedDashboard.statusHTML;
  }else cachedDashboard=null;
 }catch(_){cachedDashboard=null;}
 // On tab return, reuse a fresh same-day snapshot for 60 seconds.
 // The explicit refresh button still forces a live request.
 if(!force&&cachedDashboard&&Date.now()-Number(cachedDashboard.savedAt||0)<60000)return;
 // Prevent startup refresh and manual refresh from racing each other.
 if(refresh?.dataset.loading==='1')return;
 if(refresh){refresh.dataset.loading='1';refresh.disabled=true;refresh.textContent='更新中…';}
 statusNode.textContent='全国24場の自動保存状況を確認しています…';
 const controller=new AbortController();
 const timeoutId=setTimeout(()=>controller.abort(),20000);
 try{
  const data=await getAutoPredictionStatusData();
  // Read-only New AI waiting-worker summary; keep the home KPI tied to its dedicated status endpoint.
  let newAiWaiting=null,newAiWaitingList=null;
  const waitingResponses=await Promise.allSettled([
   fetch('/api/verification/model-race/waiting-status',{cache:'no-store'}),
   fetch('/api/verification/model-race/waiting-list?date='+encodeURIComponent(todayKey),{cache:'no-store'})
  ]);
  if(waitingResponses[0].status==='fulfilled'&&waitingResponses[0].value.ok)newAiWaiting=await waitingResponses[0].value.json().catch(()=>null);
  if(waitingResponses[1].status==='fulfilled'&&waitingResponses[1].value.ok)newAiWaitingList=await waitingResponses[1].value.json().catch(()=>null);
  // Detailed DB/Apify diagnostics are intentionally not fetched on home startup.
  // They remain available from the dedicated diagnostics view.
  const daily=data.daily_database_counts||{};
  const coverage=data.daily_data_coverage||{};
  const set=(id,value)=>{const node=document.getElementById(id);if(node)node.textContent=value;};
  const fmt=value=>Number.isFinite(Number(value))?Number(value).toLocaleString('ja-JP'):'—';
  const date=data.date||daily.date||'本日';
  const previousRaceCount=Number.parseInt(String(cachedDashboard?.kpis?.dashboardRaces??'').replace(/[^0-9-]/g,''),10);
  const previousVenueCount=Number.parseInt(String(cachedDashboard?.kpis?.dashboardVenues??'').split('/')[0].replace(/[^0-9-]/g,''),10);
  const liveRaceCount=Number(data.race_items_seen||0);
  const liveVenueCount=Number(data.venues_checked||0);
  // Prefer the server's last completed scan snapshot while the next cycle is initializing.
  const completedVenueRows=Array.isArray(data.last_completed_venue_progress)?data.last_completed_venue_progress:[];
  const completedRaceCount=completedVenueRows.reduce((sum,row)=>sum+Number(row.races||0),0);
  const completedVenueCount=Number(data.last_completed_venues_checked||0);
  const keepCompletedRaceCount=liveRaceCount===0&&completedRaceCount>0;
  const keepCompletedVenueCount=liveVenueCount===0&&completedVenueCount>0;
  const keepPreviousRaceCount=!keepCompletedRaceCount&&liveRaceCount===0&&Number.isFinite(previousRaceCount)&&previousRaceCount>0;
  const keepPreviousVenueCount=!keepCompletedVenueCount&&liveVenueCount===0&&Number.isFinite(previousVenueCount)&&previousVenueCount>0;
  const displayRaceCount=keepCompletedRaceCount?completedRaceCount:(keepPreviousRaceCount?previousRaceCount:liveRaceCount);
  const displayVenueCount=keepCompletedVenueCount?completedVenueCount:(keepPreviousVenueCount?previousVenueCount:liveVenueCount);
  const usingPreviousScan=keepCompletedRaceCount||keepCompletedVenueCount||keepPreviousRaceCount||keepPreviousVenueCount;
  if(dateNode)dateNode.textContent=date+' ／ 最終巡回 '+(data.last_scan_at||data.last_scan||'未確認')+(usingPreviousScan?'（巡回更新中・前回完了値を保持）':'');
  set('dashboardRaces',fmt(displayRaceCount)+(keepCompletedRaceCount||keepPreviousRaceCount?'（前回）':''));

  set('dashboardPredictions',fmt(daily.predictions_saved??coverage.predictions));
  set('dashboardResults',fmt(daily.results_saved??coverage.results));
  set('dashboardEvaluated',fmt(daily.evaluated??coverage.evaluations));
  set('dashboardOdds',fmt(coverage.odds_snapshots));
  set('dashboardHitRate',daily.rideside_hit_rate==null?'—':daily.rideside_hit_rate+'% ('+fmt(daily.rideside_hits??0)+'/'+fmt(daily.evaluated??0)+')');
  set('dashboardVenues',fmt(displayVenueCount)+' / 24'+(keepCompletedVenueCount||keepPreviousVenueCount?'（前回）':''));
  const errors=Number(data.errors||0)+Number((coverage.odds_failures||[]).length||0);
  set('dashboardErrors',fmt(errors));
  const waitingCard=document.getElementById('dashboardWaitingCard');
  const waitingCountRaw=newAiWaiting?.remaining;
  const waitingCount=waitingCountRaw!==undefined&&waitingCountRaw!==null&&waitingCountRaw!==''?Number(waitingCountRaw):NaN;
  const waitingListCount=newAiWaitingList?.available===true&&Number.isFinite(Number(newAiWaitingList?.count))?Number(newAiWaitingList.count):NaN;
  const waitingStatusLabel=(()=>{
   const state=String(newAiWaiting?.state||'').toLowerCase();
   if(state==='paused_night')return '夜間停止';
   if(state==='database_unavailable'||newAiWaitingList?.available===false)return 'DB未接続';
   if(state==='task_error'||state==='stopped'||state==='cancelled')return 'worker停止';
   if(Number.isFinite(waitingCount))return fmt(waitingCount);
   if(Number.isFinite(waitingListCount))return fmt(waitingListCount);
   if(state==='starting'||!newAiWaiting)return '確認中';
   if(newAiWaiting.running)return '確認中';
   return '状態確認中';
  })();
  set('dashboardWaiting',waitingStatusLabel);
  const waitingDetails=document.getElementById('dashboardWaitingDetails');
  if(waitingDetails){
   const rows=[
    ['確認済み',newAiWaiting?.checked],['保存完了',newAiWaiting?.saved],
    ['展示・ST待ち',newAiWaiting?.waiting_preview],['公式コース履歴待ち',newAiWaiting?.waiting_history],
    ['タイムアウト',newAiWaiting?.timed_out],['処理失敗',newAiWaiting?.failed]
   ];
   waitingDetails.replaceChildren();
   const heading=document.createElement('strong');heading.textContent='新AI保存待ちの内訳';waitingDetails.append(heading);
   const list=document.createElement('ul');
   rows.forEach(([label,value])=>{const item=document.createElement('li');item.textContent=label+'：'+(value===undefined||value===null?'—':fmt(value))+'件';list.append(item);});
   const state=document.createElement('p');state.style.margin='7px 0 0';
   const workerState=String(newAiWaiting?.state||'').toLowerCase();
   const workerLabel=!newAiWaiting?'状態取得失敗':workerState==='paused_night'?'夜間停止（8:00再開予定）':workerState==='database_unavailable'?'DB未接続・再確認待ち':workerState==='task_error'||workerState==='stopped'||workerState==='cancelled'?'worker停止・要確認':newAiWaiting.running?'稼働中':'待機中';
   state.textContent='自動確認：'+workerLabel+' ／ 最終確認 '+(newAiWaiting?.last_check||'未確認');
   waitingDetails.append(list,state);
   const waitingItems=Array.isArray(newAiWaitingList?.items)?newAiWaitingList.items:[];
   const itemHeading=document.createElement('strong');itemHeading.style.display='block';itemHeading.style.marginTop='10px';itemHeading.textContent='対象レース・未保存理由'+(newAiWaitingList?.available===false?'（DB未接続）':'');waitingDetails.append(itemHeading);
   if(waitingItems.length){const raceList=document.createElement('ul');waitingItems.forEach(item=>{const row=document.createElement('li');const code=String(item.venue||'');const name=venueNames[Number(code)]||('場'+code);row.textContent=name+' '+Number(item.race_no||0)+'R：'+(item.reason||item.status||'理由未記録');raceList.append(row);});waitingDetails.append(raceList);}
   else{const empty=document.createElement('p');empty.style.margin='4px 0 0';empty.textContent=!newAiWaitingList?'保存待ち一覧を取得できません。':newAiWaitingList.available===false?'DBから一覧を取得できません。':Number(newAiWaitingList.count)===0?'DB上の未保存ステータス記録は0件です。':'未保存理由の記録がありません。';waitingDetails.append(empty);}
  }
  if(waitingCard){waitingCard.onclick=()=>{const panel=document.getElementById('dashboardWaitingDetails');if(!panel)return;const opening=panel.hidden;panel.hidden=!opening;waitingCard.setAttribute('aria-expanded',opening?'true':'false');};}
  const raceSamples=Array.isArray(data.race_samples)?data.race_samples:[];
  const venueRows=Array.isArray(data.venue_progress)?data.venue_progress:[];
  const totalInventory=displayRaceCount;
  const completed=Number(data.completed_races_seen||0);
  const deadlinePassed=Number(data.past_deadline_races_recorded||0);
  const unknownSchedule=Number(data.missing_deadline_races||0);
  const future=Number(data.scheduled_races_found||0);
  const previewReady=venueRows.reduce((sum,row)=>sum+Number(row.preview_ready||0),0);
  const savedNow=Number(data.predictions_saved||0);
  const alreadySaved=Number(data.already_saved||0);
  const progressNode=document.getElementById('dashboardProgress');
  if(progressNode){
   const rows=[
    {label:'全レース台帳登録',value:totalInventory,detail:keepPreviousRaceCount?'前回巡回で確認したレース枠（現在の巡回値を取得中）':'今回確認できたレース枠（全国24場・最大288R）',max:288},
    {label:'締切前・予想対象',value:future,detail:'締切前として確認されたレース',max:Math.max(totalInventory,1)},
    {label:'展示・ST確認済み',value:previewReady,detail:'展示データがそろったレース',max:Math.max(future,1)},
    {label:'DB保存済みAI予想',value:Number(daily.predictions_saved??coverage.predictions??0),detail:'自動保存 '+fmt(daily.auto_predictions_saved??coverage.auto_predictions)+'件 ／ 全保存 '+fmt(daily.predictions_saved??coverage.predictions)+'件',max:288},
    {label:'今回巡回での新規保存',value:savedNow,detail:'今回の巡回で新しく保存した件数（既存保存分は含まない）',max:Math.max(future,1)},
    {label:'結果確認済み',value:completed,detail:'公式結果ありとして確認されたレース',max:Math.max(totalInventory,1)},
    {label:'締切経過・台帳記録',value:deadlinePassed,detail:'締切後のため事前予想対象外',max:Math.max(totalInventory,1)}
   ];
   progressNode.replaceChildren();
   rows.forEach(row=>{
    const item=document.createElement('div');item.className='dashboard-progress-item';
    const head=document.createElement('div');head.className='dashboard-progress-head';
    const label=document.createElement('span');label.textContent=row.label;
    const denominator=Math.max(0,Number(row.max)||0);
    const numerator=Math.max(0,Number(row.value)||0);
    const percent=denominator>0?Math.min(100,Math.max(0,numerator/denominator*100)):0;
    const count=document.createElement('span');
    count.textContent=fmt(numerator)+' / '+fmt(denominator)+'件　｜　'+percent.toFixed(1)+'%';
    head.append(label,count);
    const track=document.createElement('div');track.className='dashboard-progress-track';
    track.setAttribute('role','progressbar');
    track.setAttribute('aria-valuemin','0');track.setAttribute('aria-valuemax','100');
    track.setAttribute('aria-valuenow',percent.toFixed(1));
    const fill=document.createElement('div');fill.className='dashboard-progress-fill';
    fill.style.width=percent.toFixed(1)+'%';track.append(fill);
    const meta=document.createElement('div');meta.className='dashboard-progress-meta';meta.textContent=row.detail;
    item.append(head,track,meta);progressNode.append(item);
   });
   if(unknownSchedule){
    const note=document.createElement('div');note.className='dashboard-progress-meta';
    note.textContent='締切時刻不明：'+fmt(unknownSchedule)+'件（台帳に残し、予想対象には含めません）';progressNode.append(note);
   }
  }
  const venueGrid=document.getElementById('dashboardVenueGrid');
  if(venueGrid){
   venueGrid.replaceChildren();
   const byVenue=new Map(venueRows.map(row=>[Number(row.venue),row]));
   const inventoryByVenue=new Map((Array.isArray(data.venue_inventory)?data.venue_inventory:[]).map(row=>[Number(row.venue),row]));
   const samplesByVenue=new Map();
   raceSamples.forEach(row=>{const key=Number(row.venue);if(!samplesByVenue.has(key))samplesByVenue.set(key,[]);samplesByVenue.get(key).push(row);});
   for(let code=1;code<=24;code++){
    const row=byVenue.get(code);
    const samples=samplesByVenue.get(code)||[];
    const inventory=inventoryByVenue.get(code);
    const name=inventory?.name||row?.name||('場'+code);
    const venueStatus=inventory?.status||'情報なし';
    const allResults=samples.length>0&&samples.every(x=>x.has_result);
    const allPast=samples.length>0&&samples.every(x=>x.has_result||x.classification==='締切経過');
    const state=venueStatus==='終了'?(allResults?'終了・結果確認済み':allPast?'終了・締切経過':'終了・一部確認'):venueStatus==='開催中'?'開催中':venueStatus==='未開催'?'未開催':!inventory?'未確認':venueStatus;
    const card=document.createElement('div');card.className='dashboard-venue'+(venueStatus==='開催中'?' is-active':'');
    const title=document.createElement('strong');title.textContent=String(code).padStart(2,'0')+' '+name+' · '+state;
    const detail=document.createElement('small');
    const inventoryDetail=inventory?('番組 '+Number(inventory.race_count||0)+'R／結果 '+Number(inventory.result_count||0)+'R'+(inventory.current_race?'／次 '+inventory.current_race+'R '+(inventory.current_deadline||''):'／次の締切なし')):'';
    detail.textContent=row?('確認 '+Number(row.races||0)+'R／展示 '+Number(row.preview_ready||0)+'／新規予想 '+Number(row.saved||0)+'／保存済 '+Number(row.already_saved||0)+'／結果 '+Number(row.result_skipped||0)):(inventoryDetail|| (samples.length?'台帳 '+samples.length+'R':'この巡回では未確認'));
    card.append(title,detail);
    card.tabIndex=0;card.setAttribute('role','button');card.setAttribute('aria-label',name+'の1Rから12Rを表示');
    card.addEventListener('click',()=>openDashboardVenue(code,name));
    card.addEventListener('keydown',event=>{if(event.key==='Enter'||event.key===' '){event.preventDefault();openDashboardVenue(code,name);}});
    venueGrid.append(card);
   }
  }
  const lines=[
   '<strong>自動巡回：</strong>'+(data.running?'稼働中':'状態確認中'),
   '<strong>予想：</strong>'+fmt(daily.predictions_saved??coverage.predictions)+'件（自動 '+fmt(daily.auto_predictions_saved??coverage.auto_predictions)+'件）',
   '<strong>結果照合待ち：</strong>'+fmt(daily.awaiting_evaluation??coverage.results_without_evaluation)+'件',
   '<strong>オッズ：</strong>T-10 成功 '+fmt(coverage.odds_t10_success)+' / '+fmt(coverage.odds_t10_attempted)+'回、T-5 成功 '+fmt(coverage.odds_t5_success)+' / '+fmt(coverage.odds_t5_attempted)+'回',
   '<strong>最終確認：</strong>'+(data.last_result_check_at||'未確認')
  ];
  if(coverage.error)lines.push('<strong>監査エラー：</strong>'+String(coverage.error).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])));
  statusNode.innerHTML=lines.join('<br>');
  try{
   const kpis={};
   ['dashboardRaces','dashboardPredictions','dashboardResults','dashboardEvaluated','dashboardOdds','dashboardHitRate','dashboardVenues','dashboardErrors','dashboardWaiting'].forEach(id=>{const node=document.getElementById(id);if(node)kpis[id]=node.textContent;});
   localStorage.setItem(cacheKey,JSON.stringify({date:todayKey,savedAt:Date.now(),dateText:dateNode?.textContent||'',kpis,statusHTML:statusNode.innerHTML}));
  }catch(_){}
 }catch(error){
  const message=error?.name==='AbortError'?'応答が15秒以内にありません。時間をおいて「状況を更新」を押してください。':(error?.message||String(error));
  if(dateNode)dateNode.textContent='状況を取得できませんでした';
  statusNode.textContent='ダッシュボードの取得に失敗しました：'+message;
 }finally{
  clearTimeout(timeoutId);
  if(refresh){refresh.dataset.loading='';refresh.disabled=false;refresh.textContent='状況を更新';}
 }
}

/* KRESTIVA_FAVORITE_RACERS_V1 — search, save and show upcoming entries */
(function(){
 const KEY='krestiva_favorite_racers_v1';
 const $=id=>document.getElementById(id);
 const cleanRacerName=s=>String(s??'').normalize('NFKC').replace(/[\s\u3000]+/g,'').trim();
 const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const read=()=>{try{return JSON.parse(localStorage.getItem(KEY)||'[]').filter(x=>x&&/^\d{1,5}$/.test(String(x.number)));}catch(_){return[];}};
 const save=list=>{try{localStorage.setItem(KEY,JSON.stringify(list));}catch(_){}};
 let searching=false;
 function ensureUI(){
  const home=document.querySelector('[data-panel="home"]');if(!home||$('favoriteRacersPanel'))return;
  const panel=document.createElement('section');panel.id='favoriteRacersPanel';panel.className='card';
  panel.style.cssText='margin:10px 0;padding:12px;border:1px solid #b99a60;border-radius:14px;background:linear-gradient(145deg,#10223c,#193451);color:#f4f7fb;letter-spacing:normal;line-height:1.45;overflow:hidden';
  if(!document.getElementById('favoriteRacersTypographyFix')){
   const style=document.createElement('style');style.id='favoriteRacersTypographyFix';style.textContent=`
    #favoriteRacersPanel,#favoriteRacersPanel *{box-sizing:border-box;letter-spacing:normal!important;word-spacing:normal!important}
    #favoriteRacersPanel{font-size:14px;line-height:1.5}
    #favoriteRacersPanel p{font-size:13px!important;line-height:1.65!important;margin:7px 0 10px!important}
    #favoriteRacersPanel input{font-size:15px!important;line-height:1.3!important;min-height:44px}
    #favoriteRacersPanel button{font-size:13px!important;line-height:1.25!important;white-space:nowrap;min-height:42px;padding:9px 12px!important}
    #favoriteRacersPanel a{font-size:13px!important;line-height:1.3!important}
    #favoriteRacersPanel #favList>div{grid-template-columns:minmax(0,1fr) minmax(82px,auto) minmax(54px,auto)!important;gap:7px!important;padding:10px 0!important}
    #favoriteRacersPanel #favList strong{font-size:clamp(13px,3.7vw,15px)!important;line-height:1.35!important;letter-spacing:0!important;white-space:nowrap!important;word-break:normal!important}
    #favoriteRacersPanel #favList button{min-width:0!important;padding:9px 8px!important;font-size:12px!important}
    #favoriteRacersPanel #favRacerImportStatus,#favoriteRacersPanel #favRacerImportPercent,#favoriteRacersPanel #favNotifyStatus{font-size:12px!important;line-height:1.5!important}
    @media(max-width:390px){#favoriteRacersPanel{padding:12px!important}#favoriteRacersPanel #favList>div{grid-template-columns:minmax(0,1fr) 78px 52px!important;gap:5px!important}#favoriteRacersPanel #favList button{font-size:11px!important;padding:8px 5px!important}}
   `;
   document.head.appendChild(style);
  }
  panel.innerHTML='<div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><strong style="color:#f2d18b;font-size:16px">☆ お気に入りレーサー</strong><button type="button" id="favRefresh" class="secondary">出走予定を更新</button></div><p style="font-size:12px;line-height:1.55;color:#c8d7e8;margin:6px 0 9px">選手名または登録番号で検索して追加できます。</p><div style="display:flex;gap:7px"><input id="favSearchInput" type="search" placeholder="選手名・登録番号" style="min-width:0;flex:1;padding:11px;border-radius:9px"><button type="button" id="favSearchButton" class="primary">検索</button></div><div id="favSearchResults" style="margin-top:8px"></div><div style="margin-top:12px;padding:11px;border:1px solid #54718f;border-radius:10px;background:#0b1c30"><strong style="font-size:13px;line-height:1.4;letter-spacing:0;color:#f2d18b">公式選手データを一括登録</strong><p style="font-size:11px;line-height:1.65;letter-spacing:0;color:#c8d7e8;margin:6px 0 9px">公式ページで「2027年前期」を保存。下のファイル選択からLZHを選び「取込」を押してください。解凍は不要です。</p><a href="https://www.boatrace.jp/owpc/pc/extra/data/download.html" target="_blank" rel="noopener" style="display:block;text-align:center;padding:9px;border-radius:8px;background:#244b70;color:#fff;text-decoration:none;font-size:12px;font-weight:800">公式データをダウンロード ↗</a><div style="display:flex;gap:7px;align-items:center;margin-top:8px"><input type="file" id="favRacerImportFile" accept=".lzh,.csv,.txt" style="min-width:0;flex:1;font-size:11px;color:#dce8f5"><button type="button" id="favRacerImportButton" class="primary" style="white-space:nowrap">取込</button></div><div id="favRacerImportStatus" role="status" aria-live="polite" style="font-size:11px;line-height:1.5;letter-spacing:0;color:#c8d7e8;margin-top:6px">対応：LZH・CSV・TXT（12MBまで）</div><div id="favRacerImportProgressWrap" style="display:none;margin-top:7px"><div style="height:9px;border-radius:99px;background:#263f58;overflow:hidden"><div id="favRacerImportProgress" style="height:100%;width:0%;background:linear-gradient(90deg,#12a7ee,#45d7c4);transition:width .15s"></div></div><div id="favRacerImportPercent" style="font-size:11px;text-align:right;color:#d8e9f8;margin-top:3px">0%</div></div></div><div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:12px"><button type="button" id="favNotifyEnable" class="secondary">出走通知を有効にする</button><span id="favNotifyStatus" style="font-size:11px;color:#c8d7e8">ブラウザ通知</span></div><div style="display:flex;align-items:center;gap:8px;margin-top:8px"><button type="button" id="favLineNotifyEnable" class="primary">LINE通知を有効にする</button><span id="favLineNotifyStatus" style="font-size:11px;color:#c8d7e8">通知許可不要・アプリ起動中に確認</span></div><div style="margin-top:12px;font-weight:800;color:#f2d18b">登録済み選手</div><div id="favList" style="margin-top:7px"></div><div id="favSchedule" style="margin-top:10px"></div>';
  const guide=$('krestivaBeginnerGuide');if(guide)guide.insertAdjacentElement('afterend',panel);else home.prepend(panel);
  $('favSearchButton').addEventListener('click',searchRacers);
  $('favRacerImportButton').addEventListener('click',importRacerDirectory);
  $('favSearchInput').addEventListener('keydown',e=>{if(e.key==='Enter')searchRacers();});
  $('favRefresh').addEventListener('click',showSchedules);
  $('favNotifyEnable').addEventListener('click',enableFavoriteNotifications);
  $('favLineNotifyEnable').addEventListener('click',toggleFavoriteLineNotifications);
  updateFavoriteLineNotificationStatus();
  if(localStorage.getItem(FAV_LINE_NOTIFY_KEY)==='1')startFavoriteLineNotifications();
  updateFavoriteNotificationStatus();
  if(localStorage.getItem(FAV_NOTIFY_KEY)==='1'&&'Notification' in window&&Notification.permission==='granted'){checkFavoriteNotifications();if(favoriteNotifyTimer)clearInterval(favoriteNotifyTimer);favoriteNotifyTimer=setInterval(()=>{if(document.visibilityState==='visible')checkFavoriteNotifications();},5*60*1000);}
  panel.addEventListener('click',e=>{
   const add=e.target.closest('[data-fav-add]');if(add){const item=JSON.parse(decodeURIComponent(add.dataset.favAdd));const list=read();if(!list.some(x=>String(x.number)===String(item.number))){list.push(item);save(list);}renderList();return;}
   const remove=e.target.closest('[data-fav-remove]');if(remove){save(read().filter(x=>String(x.number)!==remove.dataset.favRemove));renderList();return;}
   const schedule=e.target.closest('[data-fav-schedule]');if(schedule){const item=read().find(x=>String(x.number)===schedule.dataset.favSchedule);if(item)showOneSchedule(item);return;}
  });
  renderList();
 }
 function renderList(){
  const root=$('favList');if(!root)return;root.replaceChildren();
  const list=read();if(!list.length){root.textContent='まだ登録されていません。上の検索から選手を追加してください。';return;}
  list.forEach(x=>{const row=document.createElement('div');row.style.cssText='display:grid;grid-template-columns:minmax(0,1fr) 76px 50px;align-items:center;gap:6px;padding:11px 0;border-top:1px solid #ffffff24;min-width:0';
   const name=document.createElement('strong');name.style.cssText='display:block;min-width:0;font-size:15px!important;line-height:1.35!important;letter-spacing:-.035em!important;word-spacing:normal!important;text-align:left;white-space:nowrap;word-break:keep-all;overflow:hidden;text-overflow:ellipsis;font-weight:700';
   name.textContent=String(cleanRacerName(x.name)||x.name||'').normalize('NFKC').replace(/[\\s\\p{Z}\\u200B-\\u200D\\uFEFF]+/gu,'')+'（'+x.number+'）';
   const view=document.createElement('button');view.type='button';view.className='primary';view.style.cssText='width:76px;min-width:0;padding:9px 3px;font-size:12px!important;letter-spacing:0!important;white-space:nowrap;line-height:1.2';view.textContent='出走予定';view.dataset.favSchedule=x.number;
   const del=document.createElement('button');del.type='button';del.className='secondary';del.style.cssText='width:50px;min-width:0;padding:9px 3px;font-size:12px!important;letter-spacing:0!important;white-space:nowrap;line-height:1.2';del.textContent='解除';del.dataset.favRemove=x.number;
   row.append(name,view,del);root.append(row);
  });
 }
 async function importRacerDirectory(){
  const input=$('favRacerImportFile'),status=$('favRacerImportStatus'),button=$('favRacerImportButton');
  const wrap=$('favRacerImportProgressWrap'),bar=$('favRacerImportProgress'),percent=$('favRacerImportPercent');
  const file=input?.files?.[0];if(!file){status.textContent='先に公式LZHまたはCSVファイルを選択してください。';return;}
  if(file.size>12*1024*1024){status.textContent='12MBを超えています。';return;}
  button.disabled=true;wrap.style.display='block';bar.style.width='0%';percent.textContent='0%';status.textContent='アップロード中…';
  try{
   const form=new FormData();form.append('file',file);
   const data=await new Promise((resolve,reject)=>{
    const xhr=new XMLHttpRequest();xhr.open('POST','/api/racers/import');xhr.responseType='json';xhr.timeout=180000;
    xhr.upload.onprogress=e=>{if(e.lengthComputable){const n=Math.max(0,Math.min(100,Math.round(e.loaded/e.total*100)));bar.style.width=n+'%';percent.textContent=n+'%';status.textContent=n<100?'ファイル送信中…':'送信完了。サーバー処理を開始しています…';}};
    xhr.onload=()=>{const body=xhr.response||(()=>{try{return JSON.parse(xhr.responseText||'{}')}catch(_){return {}}})();if(xhr.status>=200&&xhr.status<300)resolve(body);else reject(new Error(body.detail||('HTTP '+xhr.status)));};
    xhr.onerror=()=>reject(new Error('通信に失敗しました。通信状態を確認して再試行してください。'));
    xhr.ontimeout=()=>reject(new Error('アップロードがタイムアウトしました。'));
    xhr.send(form);
   });
   if(!data.job_id)throw new Error(data.detail||'取込ジョブを開始できませんでした。');
   let done=false;
   for(let attempt=0;attempt<180;attempt++){
    const response=await fetch('/api/racers/import/'+encodeURIComponent(data.job_id),{cache:'no-store'});
    const state=await response.json().catch(()=>({}));
    if(!response.ok)throw new Error(state.detail||('HTTP '+response.status));
    const n=Math.max(0,Math.min(100,Number(state.percent||0)));
    bar.style.width=n+'%';percent.textContent=n+'%';status.textContent=state.message||'サーバーで登録中…';
    if(state.state==='completed'){
     done=true;input.value='';status.textContent='✓ '+state.message;
     const query=$('favSearchInput')?.value.trim();if(query)await searchRacers();
     break;
    }
    if(state.state==='failed')throw new Error(state.message||'取込に失敗しました。');
    await new Promise(resolve=>setTimeout(resolve,1000));
   }
   if(!done)throw new Error('処理に時間がかかっています。画面を閉じずに再度状態を確認してください。');
  }catch(error){status.textContent='取込失敗：'+(error.message||error);}
  finally{button.disabled=false;}
 }
 async function searchRacers(){
  if(searching)return;
  const q=$('favSearchInput')?.value.trim();const out=$('favSearchResults');
  if(!q||!out)return;
  searching=true;$('favSearchButton').disabled=true;
  out.textContent='登録済みの公式選手データ全体から検索しています…';
  try{
   const response=await fetch('/api/racers/search?q='+encodeURIComponent(q)+'&limit=40',{cache:'no-store',headers:{'Accept':'application/json'}});
   const data=await response.json().catch(()=>({}));
   if(!response.ok)throw new Error(data.detail||'選手検索に失敗しました');
   const matches=Array.isArray(data.results)?data.results:[];
   out.replaceChildren();
   if(!matches.length){
    out.textContent='該当する選手が見つかりません。公式データを取り込んでから再検索してください。';
    return;
   }
   const summary=document.createElement('p');summary.style.cssText='font-size:12px;color:#c8d7e8;margin:4px 0 8px';
   summary.textContent=matches.length+'人見つかりました（名前の一部・登録番号の一部で検索できます）。';
   out.append(summary);
   matches.forEach(x=>{
    const item={number:String(x.number||''),name:String(x.name||'').replace(/[\\s　]+/g,''),grade:String(x.grade||'')};
    if(!/^\d{1,5}$/.test(item.number)||!item.name)return;
    const row=document.createElement('div');row.style.cssText='display:grid;grid-template-columns:48px minmax(0,1fr) auto;align-items:center;gap:9px;padding:10px 0;border-top:1px solid #ffffff24;min-height:66px;min-width:0';
    const photo=document.createElement('img');photo.alt=item.name+'の選手写真';photo.loading='lazy';photo.referrerPolicy='no-referrer';photo.style.cssText='width:48px;height:58px;object-fit:cover;object-position:top center;border-radius:7px;border:1px solid #7890aa;background:#263d56;flex:0 0 48px';
    photo.src='https://www.boatrace.jp/racerphoto/'+item.number.padStart(4,'0')+'.jpg';
    photo.onerror=()=>{const fallback=document.createElement('div');fallback.textContent='写真なし';fallback.style.cssText='width:48px;height:58px;display:flex;align-items:center;justify-content:center;text-align:center;font-size:10px;color:#c8d7e8;background:#263d56;border-radius:7px;flex:0 0 48px';photo.replaceWith(fallback);};
    const label=document.createElement('span');label.style.cssText='display:block;min-width:0;font-size:13px;line-height:1.4;letter-spacing:-.02em;text-align:left;white-space:normal;word-break:keep-all;overflow-wrap:anywhere;font-weight:650';label.textContent=item.name+'（'+item.number+'）'+(item.grade?'｜'+item.grade:'');
    const already=read().some(y=>String(y.number)===item.number);
    const btn=document.createElement('button');btn.type='button';btn.className='primary';btn.textContent=already?'登録済み':'☆追加';btn.disabled=already;btn.dataset.favAdd=encodeURIComponent(JSON.stringify(item));btn.style.cssText='min-width:66px;padding:9px 10px;font-size:12px;white-space:nowrap;letter-spacing:0';
    row.append(photo,label,btn);out.append(row);
   });
  }catch(e){out.textContent='検索できませんでした：'+(e.message||e);}
  finally{searching=false;$('favSearchButton').disabled=false;}
 }
 let favoriteScheduleSnapshot=null;
 let favoriteScheduleSnapshotAt=0;
 let favoriteScheduleSnapshotRequest=null;
 async function getFavoriteScheduleSnapshot(){
  const now=Date.now();
  if(favoriteScheduleSnapshot&&now-favoriteScheduleSnapshotAt<60000)return favoriteScheduleSnapshot;
  if(favoriteScheduleSnapshotRequest)return favoriteScheduleSnapshotRequest;
  favoriteScheduleSnapshotRequest=(async()=>{
   const response=await fetch('/api/venues/today',{cache:'no-store'});
   if(!response.ok)throw new Error('開催場情報 HTTP '+response.status);
   const d=await response.json();
   const venues=Object.entries(d.venues||{});
   const data=await Promise.all(venues.map(async([code,v])=>{
    try{
     const raceResponse=await fetch('/api/venue/'+encodeURIComponent(code)+'/races/today?date='+encodeURIComponent(d.date||''),{cache:'no-store'});
     if(!raceResponse.ok)return null;
     const races=await raceResponse.json();
     return {code,name:venueNames[Number(code)]||v.name||('会場'+code),races:Array.isArray(races?.races)?races.races:[]};
    }catch(_){return null;}
   }));
   const snapshot={date:d.date||'',venues:data.filter(Boolean)};
   favoriteScheduleSnapshot=snapshot;
   favoriteScheduleSnapshotAt=Date.now();
   return snapshot;
  })();
  try{return await favoriteScheduleSnapshotRequest;}
  finally{favoriteScheduleSnapshotRequest=null;}
 }
 async function showSchedules(filterNumber){const root=$('favSchedule');if(!root)return;root.textContent='お気に入り選手の出走予定を確認しています…';const list=read();if(!list.length){root.textContent='お気に入り選手を登録してください。';return;}
  try{const snapshot=await getFavoriteScheduleSnapshot();const d={date:snapshot.date};const all=[];snapshot.venues.forEach(v=>v.races.forEach(r=>(r.racers||[]).forEach(p=>{const f=list.find(x=>String(x.number)===String(p.racer_number));if(f&&(!filterNumber||String(f.number)===String(filterNumber)))all.push({favorite:f,venue:v.name,code:v.code,race:r.race_no,boat:p.boat,date:d.date});})));
   root.replaceChildren();if(!all.length){root.textContent='本日の出走予定は見つかりませんでした。番組未公開の会場は掲載されません。';return;}
   all.forEach(x=>{const card=document.createElement('div');card.style.cssText='padding:10px;margin-top:7px;border:1px solid #526b89;border-radius:10px;background:#132a45';const title=document.createElement('strong');title.textContent=x.favorite.name+'（'+x.favorite.number+'）';const detail=document.createElement('div');detail.style.cssText='font-size:12px;margin-top:4px;color:#d4e0ef';const dateDigits=String(x.date||'');const dateLabel=/^\d{8}$/.test(dateDigits)?Number(dateDigits.slice(4,6))+'月'+Number(dateDigits.slice(6,8))+'日':dateDigits;detail.textContent=(dateLabel?dateLabel+'｜':'')+(venueNames[Number(x.code)]||x.venue||('会場'+x.code))+'｜'+x.race+'R｜'+x.boat+'号艇';card.append(title,detail);card.setAttribute('role','button');card.tabIndex=0;card.style.cursor='pointer';card.setAttribute('aria-label',(venueNames[Number(x.code)]||x.venue)+' '+x.race+'Rを開く');const openRace=()=>{const venueInput=$('venue'),raceInput=$('race');if(!venueInput||!raceInput)return;venueInput.value=String(x.code);raceInput.value=String(x.race);if(typeof updateVenueLabel==='function')updateVenueLabel();if(typeof selectRace==='function')selectRace(x.race);if(typeof switchMainTab==='function')switchMainTab('race');if(typeof loadKrestivaVenueDetail==='function')loadKrestivaVenueDetail();setTimeout(()=>{const target=$('dailyRaceList')||$('krRaceDetailCard');if(target)target.scrollIntoView({behavior:'smooth',block:'start'});},220);};card.addEventListener('click',openRace);card.addEventListener('keydown',event=>{if(event.key==='Enter'||event.key===' '){event.preventDefault();openRace();}});root.append(card);});
  }catch(e){root.textContent='出走予定を取得できませんでした：'+(e.message||e);}
 }
 const FAV_LINE_NOTIFY_KEY='krestiva_fav_line_notify_enabled_v1';
 let favoriteLineNotifyTimer=null;
 function updateFavoriteLineNotificationStatus(){
  const status=$('favLineNotifyStatus'),button=$('favLineNotifyEnable');if(!status||!button)return;
  const enabled=localStorage.getItem(FAV_LINE_NOTIFY_KEY)==='1';
  status.textContent=enabled?'LINE通知ON（アプリ起動中・5分ごと）':'LINE通知OFF（ブラウザ通知の許可は不要）';
  button.textContent=enabled?'LINE通知を停止':'LINE通知を有効にする';
 }
 let favoriteLineNotificationCheckInFlight=false;
 async function checkFavoriteLineNotifications(){
  const list=read();if(!list.length||favoriteLineNotificationCheckInFlight)return;
  favoriteLineNotificationCheckInFlight=true;
  try{
   const response=await fetch('/api/telegram/favorite-racer-check',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({favorites:list.map(x=>({number:String(x.number),name:String(x.name||'')}))})});
   const data=await response.json().catch(()=>({}));
   if(!response.ok)throw new Error((data&&data.detail)?String(data.detail):'HTTP '+response.status);
   const status=$('favLineNotifyStatus');
   if(status)status.textContent='LINE通知ON｜確認 '+Number(data.matched||0)+'件・送信 '+Number(data.sent||0)+'件';
  }catch(error){console.warn('favorite LINE notification check failed',error);const status=$('favLineNotifyStatus');if(status)status.textContent='LINE確認エラー｜'+String(error&&error.message||'通信エラー').slice(0,70)+'｜次回再試行';}
  finally{favoriteLineNotificationCheckInFlight=false;}
 }
 function startFavoriteLineNotifications(){
  if(favoriteLineNotifyTimer)clearInterval(favoriteLineNotifyTimer);
  updateFavoriteLineNotificationStatus();
  checkFavoriteLineNotifications();
  favoriteLineNotifyTimer=setInterval(()=>{if(document.visibilityState==='visible'&&localStorage.getItem(FAV_LINE_NOTIFY_KEY)==='1')checkFavoriteLineNotifications();},5*60*1000);
 }
 function toggleFavoriteLineNotifications(){
  if(localStorage.getItem(FAV_LINE_NOTIFY_KEY)==='1'){
   localStorage.removeItem(FAV_LINE_NOTIFY_KEY);
   if(favoriteLineNotifyTimer)clearInterval(favoriteLineNotifyTimer);
   favoriteLineNotifyTimer=null;updateFavoriteLineNotificationStatus();return;
  }
  localStorage.setItem(FAV_LINE_NOTIFY_KEY,'1');startFavoriteLineNotifications();
 }
 const FAV_NOTIFY_KEY='krestiva_fav_notify_enabled_v1';
 const FAV_NOTIFY_SENT='krestiva_fav_notify_sent_v1';
 let favoriteNotifyTimer=null;
 function updateFavoriteNotificationStatus(){
  const status=$('favNotifyStatus'),button=$('favNotifyEnable');if(!status||!button)return;
  const enabled=localStorage.getItem(FAV_NOTIFY_KEY)==='1';
  const supported='Notification' in window;
  status.textContent=!supported?'このSafariでは通知非対応':Notification.permission==='denied'?'通知がブロックされています':enabled?'有効（画面を開いている間、5分ごとに確認）':'許可後、画面を開いている間に確認';
  button.textContent=enabled?'出走通知を停止':'出走通知を有効にする';
 }
 async function enableFavoriteNotifications(){
  if(!('Notification' in window)){const status=$('favNotifyStatus');if(status)status.textContent='この環境はブラウザ通知に対応していません';return;}
  if(localStorage.getItem(FAV_NOTIFY_KEY)==='1'){localStorage.removeItem(FAV_NOTIFY_KEY);if(favoriteNotifyTimer)clearInterval(favoriteNotifyTimer);favoriteNotifyTimer=null;updateFavoriteNotificationStatus();return;}
  let permission=Notification.permission;
  if(permission==='default')permission=await Notification.requestPermission();
  if(permission!=='granted'){const status=$('favNotifyStatus');if(status)status.textContent='通知が許可されていません';return;}
  localStorage.setItem(FAV_NOTIFY_KEY,'1');updateFavoriteNotificationStatus();await checkFavoriteNotifications();
  if(favoriteNotifyTimer)clearInterval(favoriteNotifyTimer);
  favoriteNotifyTimer=setInterval(()=>{if(document.visibilityState==='visible')checkFavoriteNotifications();},5*60*1000);
 }
 async function checkFavoriteNotifications(){
  const list=read();if(!list.length)return;
  try{
   const snapshot=await getFavoriteScheduleSnapshot();
   const d={date:snapshot.date};
   const found=[];snapshot.venues.forEach(v=>v.races.forEach(r=>(r.racers||[]).forEach(p=>{const fav=list.find(x=>String(x.number)===String(p.racer_number));if(fav)found.push({fav,venue:v.name,race:r.race_no,boat:p.boat,deadline:r.deadline_time||r.deadline||r.close_time||''});})));
   const sent=(()=>{try{return JSON.parse(localStorage.getItem(FAV_NOTIFY_SENT)||'{}');}catch(_){return{};}})();
   const today=d.date||new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Tokyo'}).replaceAll('-','');
   found.forEach(x=>{
    const key=today+'-'+x.fav.number+'-'+x.venue+'-'+x.race;
    if(!sent[key]){
     new Notification('お気に入り選手の出走予定',{body:x.fav.name+'｜'+x.venue+' '+x.race+'R｜'+x.boat+'号艇'});
     sent[key]=Date.now();
    }
    if(x.deadline){
     const raw=String(x.deadline),match=raw.match(/(\\d{1,2}):(\\d{2})/);
     if(match){
      const deadline=new Date();deadline.setHours(Number(match[1]),Number(match[2]),0,0);
      if(deadline-Date.now()<=30*60*1000&&deadline-Date.now()>0){
       const key30=key+'-30min';if(!sent[key30]){new Notification('締切30分前',{body:x.fav.name+'｜'+x.venue+' '+x.race+'R｜締切 '+match[0]});sent[key30]=Date.now();}
      }
     }
    }
   });
   localStorage.setItem(FAV_NOTIFY_SENT,JSON.stringify(sent));
  }catch(error){console.warn('favorite notification check failed',error);}
 }
 async function showOneSchedule(item){await showSchedules(item.number);const root=$('favSchedule');if(root)root.scrollIntoView({behavior:'smooth',block:'nearest'});}
 window.krestivaShowFavoriteRacers=ensureUI;window.krestivaRefreshFavoriteRacers=renderList;
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',ensureUI,{once:true});else ensureUI();
 document.addEventListener('click',e=>{if(e.target.closest('[data-tab="home"]')){setTimeout(()=>{ensureUI();startUpcomingRaceRefresh();},180);}});
 document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible'&&document.querySelector('[data-panel="home"]')?.hidden===false)startUpcomingRaceRefresh();});
})();

// Avoid competing with the first dashboard request during mobile Safari startup.
setTimeout(()=>{if(document.getElementById('dashboardUpcomingList'))startUpcomingRaceRefresh();},800);
document.addEventListener('click',event=>{if(event.target.closest('.main-tab[data-tab="home"], .krx-topnav [data-krx-tab="home"]'))setTimeout(()=>startUpcomingRaceRefresh(),80);},true);
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible'&&document.getElementById('dashboardUpcomingList'))startUpcomingRaceRefresh();});
let dashboardSelectedVenue=0;
let dashboardSelectedRace=0;
async function openDashboardVenue(venue,name){
 dashboardSelectedVenue=venue;dashboardSelectedRace=0;
 const panel=document.getElementById('dashboardRaceDetail');
 const title=document.getElementById('dashboardRaceVenueTitle');
 const buttons=document.getElementById('dashboardRaceButtons');
 const output=document.getElementById('dashboardRaceOutput');
 if(!panel||!buttons||!output)return;
 title.textContent=String(venue).padStart(2,'0')+' '+name+'｜全12レース';
 buttons.replaceChildren();
 for(let race=1;race<=12;race++){
  const button=document.createElement('button');button.type='button';button.className='secondary';button.textContent=race+'R';
  button.addEventListener('click',()=>loadDashboardRace(venue,name,race,button));
  buttons.append(button);
 }
 panel.hidden=false;
 output.textContent='確認したいレース番号を選択してください。';
 panel.scrollIntoView({behavior:'smooth',block:'start'});
}
async function loadDashboardRace(venue,name,race,button){
 const output=document.getElementById('dashboardRaceOutput');
 const buttons=document.querySelectorAll('#dashboardRaceButtons button');
 buttons.forEach(item=>item.classList.toggle('active',item===button));
 output.textContent=name+' '+race+'Rの出走データを取得しています…';
 const date=new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Tokyo'}).replaceAll('-','');
 try{
  const response=await fetch('/api/live/'+venue+'/'+race+'?date='+date,{cache:'no-store'});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
  const raceData=data.race||data;
  const boats=Array.isArray(raceData.boats)?raceData.boats:[];
  const odds=data.trifecta_odds||{};
  const oddsCount=Object.keys(odds).filter(key=>Number(odds[key])>0).length;
  const scratchedBoats=Array.isArray(data.scratched_boats)?data.scratched_boats:(Array.isArray(raceData.scratched_boats)?raceData.scratched_boats:[]);
  const expectedOddsCount=expectedTrifectaCount(scratchedBoats);
  const heading=document.createElement('strong');heading.textContent=name+' '+race+'R';
  const summary=document.createElement('div');
  summary.textContent='出走データ '+boats.length+'/6艇 ／ オッズ '+oddsCount+'/'+expectedOddsCount+'点';
  const note=document.createElement('div');note.className='dashboard-progress-meta';
  note.textContent='この画面は現在の出走表・オッズ取得結果を表示します。保存済みAI予想と確定結果は、各専用タブの検証画面で確認してください。未取得データは補完せず、そのまま表示します。';
  const grid=document.createElement('div');grid.className='dashboard-race-boats';
  boats.forEach((boat,index)=>{
   const item=document.createElement('div');item.className='dashboard-race-boat';
   const top=document.createElement('div');top.className='dashboard-racer-top';
   const reg=Number(boat.racer_number||boat.registration_number||0);
   if(Number.isInteger(reg)&&reg>0){
    const photo=document.createElement('img');photo.className='dashboard-racer-photo';
    photo.alt=(boat.racer||boat.name||'選手')+'の公式プロフィール写真';
    photo.loading='lazy';photo.referrerPolicy='no-referrer';
    photo.src='https://www.boatrace.jp/racerphoto/'+String(reg).padStart(4,'0')+'.jpg';
    photo.onerror=()=>{const fallback=document.createElement('div');fallback.className='dashboard-racer-photo-fallback';fallback.textContent='写真なし';photo.replaceWith(fallback);};
    top.append(photo);
   }else{
    const fallback=document.createElement('div');fallback.className='dashboard-racer-photo-fallback';fallback.textContent='写真なし';top.append(fallback);
   }
   const nameWrap=document.createElement('div');
   const nameNode=document.createElement('div');nameNode.className='dashboard-racer-name';
   nameNode.textContent=(boat.boat||index+1)+'号艇 '+(boat.racer||boat.name||'選手データ未取得');
   nameWrap.append(nameNode);
   if(reg){const numberNode=document.createElement('span');numberNode.className='dashboard-racer-number';numberNode.textContent='登録番号 '+reg;nameWrap.append(numberNode);}
   top.append(nameWrap);
   const details=document.createElement('div');details.className='dashboard-racer-stats';
   const fields=[['級別',boat.racer_grade],['全国勝率',boat.racer_win_rate],['モーター2連率',boat.motor_win_rate],['展示',boat.exhibition_time],['ST',boat.start_timing]];
   fields.filter(pair=>pair[1]!==null&&pair[1]!==undefined&&pair[1]!=='').forEach(pair=>{
    const stat=document.createElement('div');stat.className='dashboard-racer-stat';
    const label=document.createElement('small');label.textContent=pair[0];
    const value=document.createElement('strong');value.textContent=pair[1];
    stat.append(label,value);details.append(stat);
   });
   if(!details.children.length){const empty=document.createElement('div');empty.className='dashboard-racer-stat';empty.textContent='追加データ未取得';details.append(empty);}
   item.append(top,details);
   item.tabIndex=0;item.setAttribute('role','button');item.setAttribute('aria-label',(boat.racer||boat.name||'選手')+'の詳細プロフィールを表示');
   item.addEventListener('click',()=>openDashboardRacerProfile(boat,name,venue,date));
   item.addEventListener('keydown',event=>{if(event.key==='Enter'||event.key===' '){event.preventDefault();openDashboardRacerProfile(boat,name,venue,date);}});
   grid.append(item);
  });
  output.replaceChildren(heading,summary,note,grid);
 }catch(error){output.textContent=name+' '+race+'Rのデータ取得に失敗しました：'+(error?.message||String(error));}
}
function closeDashboardRacerProfile(){
 const modal=document.getElementById('dashboardRacerProfile');if(modal)modal.hidden=true;
}
function addProfileMetric(parent,label,value){
 const card=document.createElement('div');card.className='dashboard-racer-profile-stat';
 const title=document.createElement('small');title.textContent=label;
 const val=document.createElement('strong');val.textContent=value===null||value===undefined||value===''?'データなし':String(value);
 card.append(title,val);parent.append(card);
}
async function openDashboardRacerProfile(boat,venueName,venue,date){
 const reg=Number(boat.racer_number||boat.registration_number||0);
 const modal=document.getElementById('dashboardRacerProfile');
 const content=document.getElementById('dashboardRacerProfileContent');
 const title=document.getElementById('dashboardRacerProfileTitle');
 if(!modal||!content||!title)return;
 title.textContent=(boat.racer||boat.name||'選手')+'｜詳細プロフィール';
 modal.hidden=false;content.textContent='公式プロフィール・過去成績を取得しています…';
 if(!Number.isInteger(reg)||reg<=0){content.textContent='選手登録番号がないため、プロフィールを特定できません。';return;}
 try{
  const [profileResponse,statsResponse]=await Promise.all([
   fetch('/api/racer/'+reg+'/profile',{cache:'no-store'}),
   fetch('/api/racer/'+reg+'/statistics?venue='+venue+'&date='+date,{cache:'no-store'})
  ]);
  const profileData=await profileResponse.json();const statsData=await statsResponse.json();
  const root=document.createElement('div');
  const intro=document.createElement('p');intro.textContent='登録番号 '+reg+' ／ '+venueName+'での出走を含む成績';root.append(intro);
  const favoriteButton=document.createElement('button');favoriteButton.type='button';favoriteButton.style.cssText='width:100%;min-height:44px;margin:8px 0 12px;font-weight:850';
  const favoriteKey='krestiva_favorite_racers_v1';
  const favoriteRead=()=>{try{return JSON.parse(localStorage.getItem(favoriteKey)||'[]')}catch(_){return[]}};
  const refreshFavoriteButton=()=>{favoriteButton.textContent=favoriteRead().some(x=>String(x.number)===String(reg))?'★ お気に入り登録済み（解除）':'☆ お気に入りに追加';};
  refreshFavoriteButton();favoriteButton.addEventListener('click',()=>{let list=favoriteRead().filter(x=>x&&x.number);if(list.some(x=>String(x.number)===String(reg)))list=list.filter(x=>String(x.number)!==String(reg));else list.push({number:String(reg),name:String(boat.racer||boat.name||'選手'),grade:String(boat.racer_grade||'')});try{localStorage.setItem(favoriteKey,JSON.stringify(list));}catch(_){}refreshFavoriteButton();window.krestivaRefreshFavoriteRacers?.();});
  root.append(favoriteButton);

  if(profileResponse.ok){
   const profileGrid=document.createElement('div');profileGrid.className='dashboard-racer-profile-grid';
   const season=profileData.season||{};
   [['級別',profileData.grade],['支部',profileData.branch],['出身地',profileData.hometown],['登録期',profileData.期],['身長',profileData.height_cm?profileData.height_cm+'cm':null],['体重',profileData.weight_kg?profileData.weight_kg+'kg':null],['今期勝率',season.win_rate],['今期2連対率',season.top2_rate],['今期3連対率',season.top3_rate],['平均ST',season.average_st],['出走回数',season.starts],['優勝回数',season.wins]].forEach(pair=>addProfileMetric(profileGrid,pair[0],pair[1]));
   root.append(profileGrid);
   if(season.period){const period=document.createElement('p');period.className='dashboard-racer-profile-note';period.textContent='今期集計期間：'+season.period;root.append(period);}
  }else{const p=document.createElement('p');p.textContent='公式プロフィール：'+(profileData.detail||'取得できませんでした');root.append(p);}
  const hasHistoryData=!!(
   (Array.isArray(statsData.recent10_results)&&statsData.recent10_results.length)||
   Object.keys(statsData.lane_6m||{}).length||
   ['recent10','recent6m','local_6m'].some(key=>Number(statsData[key]?.starts||0)>0)
  );
  if(statsResponse.ok && statsData.available!==false && statsData.status!=='rate_limited' && statsData.status!=='unavailable' && hasHistoryData){
   const heading=document.createElement('h4');heading.textContent='過去成績';root.append(heading);
   const statsGrid=document.createElement('div');statsGrid.className='dashboard-racer-profile-grid';
   const groups=[['直近10走',statsData.recent10],['直近6か月',statsData.recent6m],['当地・直近6か月',statsData.local_6m]];
   groups.forEach(([label,data])=>{if(!data)return;addProfileMetric(statsGrid,label+' 勝率',data.win_rate);addProfileMetric(statsGrid,label+' 2連対率',data.top2_rate);addProfileMetric(statsGrid,label+' 3連対率',data.top3_rate);addProfileMetric(statsGrid,label+' 出走数',data.starts);});
   root.append(statsGrid);
   const courseHeading=document.createElement('h4');courseHeading.textContent='コース別成績（直近6か月）';root.append(courseHeading);
   const table=document.createElement('table');table.className='dashboard-racer-profile-table';
   const thead=document.createElement('thead');const trh=document.createElement('tr');
   ['コース','出走','勝率','2連対率','3連対率'].forEach(label=>{const th=document.createElement('th');th.textContent=label;trh.append(th);});thead.append(trh);table.append(thead);
   const tbody=document.createElement('tbody');
   Object.entries(statsData.lane_6m||{}).forEach(([lane,data])=>{const tr=document.createElement('tr');[lane+'コース',data.starts,data.win_rate,data.top2_rate,data.top3_rate].forEach(value=>{const td=document.createElement('td');td.textContent=value===null||value===undefined?'—':String(value);tr.append(td);});tbody.append(tr);});
   table.append(tbody);root.append(table);
   const recentHeading=document.createElement('h4');recentHeading.textContent='直近10走の結果';root.append(recentHeading);
   const recent=document.createElement('div');recent.className='dashboard-racer-profile-note';
   recent.textContent=(statsData.recent10_results||[]).map(row=>row.date+'｜'+row.venue+'場 '+row.lane+'コース｜'+row.place+'着').join('\n')||'直近成績データなし';
   recent.style.whiteSpace='pre-line';root.append(recent);
   const source=document.createElement('p');source.className='dashboard-racer-profile-note';source.textContent='成績出典：'+(statsData.source||'取得元情報なし')+(statsData.note?(String(statsData.note).startsWith('。')?'':'。')+statsData.note:'');root.append(source);
  }else if(statsData.status==='rate_limited'||statsData.status==='unavailable'||!statsResponse.ok||!hasHistoryData){
   const heading=document.createElement('h4');heading.textContent='過去成績';root.append(heading);
   const p=document.createElement('p');p.className='dashboard-racer-profile-note';
   p.textContent=statsData.detail||(hasHistoryData?'過去成績の取得に失敗しました。時間をおいて再試行してください。':'保存済みの公式Kファイル・履歴に該当データがありません。外部提供元の制限解除後に再取得できます。未取得の成績は推測で補完しません。');root.append(p);
   if(statsData.source){const source=document.createElement('p');source.className='dashboard-racer-profile-note';source.textContent=statsData.source;root.append(source);}
   const retry=document.createElement('button');retry.type='button';retry.className='secondary';retry.textContent='過去成績を再取得';
   retry.addEventListener('click',()=>openDashboardRacerProfile(boat,venueName,venue,date));
   const retryWrap=document.createElement('div');retryWrap.className='dashboard-racer-retry-wrap';retryWrap.append(retry);root.append(retryWrap);
  }else{
   const p=document.createElement('p');p.textContent='過去成績：取得できる記録がありません。未取得データは補完していません。';root.append(p);
   const retry=document.createElement('button');retry.type='button';retry.className='secondary';retry.textContent='過去成績を再取得';retry.addEventListener('click',()=>openDashboardRacerProfile(boat,venueName,venue,date));root.append(retry);
  }
  content.replaceChildren(root);
 }catch(error){content.textContent='プロフィール取得に失敗しました：'+(error?.message||String(error));}
}
const KRESTIVA_SETTINGS_KEY='krestivaUserSettingsV1';
const KRESTIVA_DEFAULT_SETTINGS={raceBudget:5000,dailyBudget:50000,combinedTarget:2.0,oddsTiming:'5',autoOdds:true,autoSave:true};
function readKrestivaSettings(){try{return {...KRESTIVA_DEFAULT_SETTINGS,...(JSON.parse(localStorage.getItem(KRESTIVA_SETTINGS_KEY)||'{}')||{})}}catch(_){return {...KRESTIVA_DEFAULT_SETTINGS}}}
function loadKrestivaSettings(){const v=readKrestivaSettings();const set=(id,value)=>{const el=document.getElementById(id);if(el){if(el.type==='checkbox')el.checked=Boolean(value);else el.value=String(value)}};set('settingRaceBudget',v.raceBudget);set('settingDailyBudget',v.dailyBudget);set('settingCombinedTarget',v.combinedTarget);set('settingOddsTiming',v.oddsTiming==='10'?'10':'5');set('settingAutoOdds',v.autoOdds);set('settingAutoSave',v.autoSave)}
function saveKrestivaSettings(){const num=(id,fallback,min)=>{const n=Number(document.getElementById(id)?.value);return Number.isFinite(n)&&n>=min?n:fallback};const value={raceBudget:Math.floor(num('settingRaceBudget',5000,100)/100)*100,dailyBudget:Math.floor(num('settingDailyBudget',50000,0)/1000)*1000,combinedTarget:num('settingCombinedTarget',2,0.1),oddsTiming:document.getElementById('settingOddsTiming')?.value==='10'?'10':'5',autoOdds:Boolean(document.getElementById('settingAutoOdds')?.checked),autoSave:Boolean(document.getElementById('settingAutoSave')?.checked)};try{localStorage.setItem(KRESTIVA_SETTINGS_KEY,JSON.stringify(value));const target=document.getElementById('target');if(target)target.value=String(value.combinedTarget);const fund=document.getElementById('fundBudget');if(fund&&!Number(fund.value))fund.value=String(value.raceBudget);const memo=document.getElementById('oddsMemoBudget');if(memo&&!Number(memo.value))memo.value=String(value.raceBudget);const status=document.getElementById('settingsSaveStatus');if(status)status.textContent='設定を保存しました。基本予算・合成オッズ目標を対応画面に反映しました。自動確認・自動保存の切替は設定値として保存されます（既存の処理動作は変更しません）。'}catch(error){const status=document.getElementById('settingsSaveStatus');if(status)status.textContent='保存できませんでした：'+(error?.message||String(error))}}
function resetKrestivaSettings(){try{localStorage.removeItem(KRESTIVA_SETTINGS_KEY)}catch(_){}loadKrestivaSettings();const status=document.getElementById('settingsSaveStatus');if(status)status.textContent='初期値に戻しました。必要なら「設定を保存」を押してください。'}
function formatSafariHeartbeatAge(seconds){
 if(seconds==null||!Number.isFinite(Number(seconds)))return '応答履歴なし';
 const n=Math.max(0,Math.floor(Number(seconds)));
 if(n<60)return n+'秒前';
 return Math.floor(n/60)+'分'+(n%60)+'秒前';
}
function renderBoatersAiMetricsPanel(snapshot){
 const root=document.getElementById('boatersAiMetricsContent');
 const source=document.getElementById('boatersAiMetricsSource');
 if(!root)return;
 const esc=v=>String(v??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
 const pct=v=>v===null||v===undefined||!Number.isFinite(Number(v))?'—':Number(v).toFixed(1)+'%';
 const metrics=snapshot&&snapshot.metrics?snapshot.metrics:{};
 const periods=metrics.periods&&typeof metrics.periods==='object'?metrics.periods:{};
 const entries=Object.entries(periods);
 if(!entries.length&&Array.isArray(metrics.boats)&&metrics.boats.length)entries.push([metrics.period||'取得期間', {boats:metrics.boats,captured_at:snapshot.captured_at}]);
 if(!entries.length){
  root.innerHTML='<div style="padding:12px;border:1px dashed #6486a8;border-radius:10px;color:#c7d9eb">このレースのBOATERS連対率はまだ保存されていません。BOATERSの「連対率・展開」タブを開き、データ送信後に更新してください。</div>';
  if(source)source.textContent='未受信';
  return;
 }
 const boatColors=['#f1f5f9','#20242b','#c6423d','#2871c8','#f4df45','#159c83'];
 const boatText=['#15283c','#fff','#fff','#fff','#17283b','#fff'];
 root.innerHTML=entries.map(([period,group])=>{
  const rows=Array.isArray(group?.boats)?group.boats:[];
  const body=Array.from({length:6},(_,i)=>{
   const boat=i+1,item=rows.find(x=>Number(x.boat)===boat)||{};
   const top2=item.top2??(item.first!=null&&item.second!=null?Number(item.first)+Number(item.second):null);
   return '<tr><th style="padding:8px 5px;text-align:center;background:'+boatColors[i]+';color:'+boatText[i]+'">'+boat+'</th>'+
    '<td style="padding:8px 5px;text-align:right">'+pct(item.ai_top3)+'</td>'+
    '<td style="padding:8px 5px;text-align:right">'+pct(item.top3)+'</td>'+
    '<td style="padding:8px 5px;text-align:right">'+pct(item.first)+'</td>'+
    '<td style="padding:8px 5px;text-align:right">'+pct(item.second)+'</td>'+
    '<td style="padding:8px 5px;text-align:right">'+pct(item.third)+'</td></tr>';
  }).join('');
  const captured=group?.captured_at?' · '+new Date(group.captured_at).toLocaleString('ja-JP',{hour:'2-digit',minute:'2-digit'}):'';
  return '<section style="margin-top:10px;padding:10px;border:1px solid #355b7b;border-radius:11px;background:#0b2038">'+
   '<strong style="display:block;margin-bottom:8px;color:#fff">'+esc(period)+esc(captured)+'</strong>'+
   '<div style="overflow-x:auto"><table style="width:100%;min-width:440px;border-collapse:collapse;color:#edf6ff;font-size:12px"><thead><tr style="color:#b9d1e7"><th>艇</th><th>AI3連対率</th><th>3連対率</th><th>1着率</th><th>2着率</th><th>3着率</th></tr></thead><tbody>'+body+'</tbody></table></div></section>';
 }).join('');
 if(source)source.textContent='BOATERS保存済み · '+entries.length+'期間';
}

function updateAiDataReadiness(){
 const panel=document.getElementById('aiDataReadinessPanel');if(!panel)return;
 const textOf=id=>{const n=document.getElementById(id);return n?String(n.innerText||n.textContent||'').trim():''};
 const entry=textOf('racerPhotoGrid');
 const preview=textOf('previewStart')+' '+textOf('previewWeather')+' '+textOf('previewNote');
 const odds=textOf('krRaceOddsContent');
 const boatInputs=document.querySelectorAll('#boats input,#boats select');
 const inputText=Array.from(boatInputs).map(n=>(n.value||'')+' '+(n.getAttribute('aria-label')||'')+' '+(n.name||'')).join(' ');
 const states={
  entry:entry&&!/取得すると|取得中|未取得/.test(entry),
  exhibition:/展示|タイム/.test(preview+' '+inputText)&&!/(未取得|未公開|取得できません)/.test(preview),
  st:/ST|スタート/.test(preview+' '+inputText)&&!/(未取得|未公開|取得できません)/.test(preview),
  odds:/\d-\d-\d|倍/.test(odds)
 };
 let ready=0;
 Object.entries(states).forEach(([key,ok])=>{
  const node=panel.querySelector('[data-readiness="'+key+'"]');if(!node)return;
  node.textContent=({entry:'出走表',exhibition:'展示',st:'ST',odds:'オッズ'})[key]+'：'+(ok?'表示あり':'未確認');
  node.style.cssText='padding:8px;border-radius:8px;background:'+(ok?'#123d39':'#27384a')+';color:'+(ok?'#a9f0d7':'#d6e1ec')+';font-size:12px;font-weight:700';
  if(ok)ready++;
 });
 const summary=document.getElementById('aiDataReadinessSummary');
 if(summary)summary.textContent=ready+'/4項目を確認';
 const note=document.getElementById('aiDataReadinessNote');
 if(note)note.textContent=ready===4?'必要な4項目を画面上で確認しました。値の正確性は各データ元も確認してください。':'未確認項目があります。公開前・未取得のデータは予想の根拠に使わず、取得後に更新してください。';
}

async function refreshBoatersConnectionStatus(){
 if(refreshBoatersConnectionStatus.inFlight)return;
 const refreshButton=document.getElementById('boatersConnectionRefresh');
 if(refreshButton){
  if(refreshButton.dataset.bound!=='1'){
   refreshButton.dataset.bound='1';
   refreshButton.addEventListener('click',()=>refreshBoatersConnectionStatus());
  }
  refreshButton.disabled=true;
  refreshButton.textContent='確認中…';
  refreshButton.style.opacity='.65';
 }
 const date=(document.getElementById('raceDate')?.value||localDateString()).replaceAll('-','');
 const venue=Number(document.getElementById('venue')?.value||0);
 const race=Number(document.getElementById('race')?.value||0);
 const oddsNode=document.getElementById('boatersOddsHeartbeatStatus');
 const aiNode=document.getElementById('boatersAiHeartbeatStatus');
 const checkedNode=document.getElementById('boatersConnectionChecked');
 if(!oddsNode||!aiNode||!venue||!race)return;
 refreshBoatersConnectionStatus.inFlight=true;
 const setStatus=(node,message,color)=>{node.textContent=message;node.style.color=color;};
 setStatus(oddsNode,'確認中…','#64748b');
 setStatus(aiNode,'確認中…','#64748b');
 const params=new URLSearchParams({race_date:date});
 for(let boat=1;boat<=6;boat++)params.append('heads',String(boat));
 const stamp=()=>new Date().toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
 // Check odds and AI independently. A failure in one endpoint must never
 // overwrite a successful result from the other endpoint.
 const oddsTask=(async()=>{
  try{
   const response=await fetch('/api/odds/safari-import/'+venue+'/'+race+'?'+params.toString(),{cache:'no-store'});
   const data=await response.json();
   if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
   const map=data.all_odds&&typeof data.all_odds==='object'?data.all_odds:(data.odds&&typeof data.odds==='object'?data.odds:{});
   const count=Object.keys(map).filter(ticket=>/^([1-6])-([1-6])-([1-6])$/.test(ticket)&&new Set(ticket.split('-')).size===3&&Number.isFinite(Number(map[ticket]))&&Number(map[ticket])>=1).length;
   const expected=expectedTrifectaCount(data.scratched_boats);
   if(data.available&&count===expected&&count>0){
    const key=[date,venue,race,data.captured_at||data.fetched_at||'',data.odds_phase||data.freshness||'',count].join('|');
    const prev=refreshBoatersConnectionStatus.lastOddsSnapshotKey||'';
    refreshBoatersConnectionStatus.lastOddsSnapshotKey=key;
    const panel=document.querySelector('[data-panel="odds"]');
    if(prev&&prev!==key&&panel&&!panel.hidden&&!oddsFetchInProgress){
     const status=document.getElementById('oddsStatus');
     if(status)status.textContent='BOATERSの新しいオッズを受信しました。一覧へ自動反映しています…';
     loadOdds(true).then(ok=>{if(status&&ok)status.textContent='BOATERSの新しいオッズを自動反映しました。';})
      .catch(error=>{if(status)status.textContent='オッズ受信済み・画面反映エラー：'+(error?.message||String(error));});
    }
    const closing=data.odds_phase==='closing'||data.freshness==='closing'||!!data.closing_fetched_at;
    setStatus(oddsNode,(closing?'✓ 締切オッズ保存済み ':'✓ オッズ保存済み ')+count+'/'+expected+'点'+(data.fetched_at?' · '+new Date(data.fetched_at).toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit'}):''),'#16845d');
   }else if(data.stale){
    setStatus(oddsNode,'△ 保存データあり・時刻が古い（最新オッズではありません）','#b7791f');
   }else{
    const ps=data.persistence_status||{};
    if(ps.status==='saving'||ps.status==='queued'){
     setStatus(oddsNode,'… 受信済み・サーバー保存処理中（'+(Number(ps.odds_count)||0)+'点）','#b7791f');
    }else if(ps.status==='failed'){
     setStatus(oddsNode,'× DB保存失敗：'+(ps.error||'詳細未取得'),'#b91c1c');
    }else{
     setStatus(oddsNode,'未取得：有効な3連単オッズ '+count+'/'+expected+'点','#b7791f');
    }
   }
  }catch(error){
   setStatus(oddsNode,'確認エラー：'+(error?.message||String(error)),'#b91c1c');
  }
 })();
 const aiTask=(async()=>{
  try{
   const response=await fetch('/api/boaters-ai/'+venue+'/'+race+'?race_date='+encodeURIComponent(date),{cache:'no-store'});
   const data=await response.json();
   if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
   if(!data.available){
    try{renderBoatersAiMetricsPanel(null);}catch(renderError){console.warn('[KRESTIVA] AI metrics panel render failed',renderError);}
    setStatus(aiNode,'未受信：AI展開・連対率データなし','#b7791f');
    return;
   }
   const events=Array.isArray(data.events)?data.events.length:0;
   const periods=data.metrics?.periods&&typeof data.metrics.periods==='object'?Object.values(data.metrics.periods):[];
   const groups=periods.length?periods:[{boats:Array.isArray(data.metrics?.boats)?data.metrics.boats:[]}];
   const metricCount=Math.max(0,...groups.map(group=>(Array.isArray(group?.boats)?group.boats:[]).filter(item=>{
    if(!item)return false;
    const values=['ai_top3','top3','top2'].map(key=>item[key]!=null?Number(item[key]):NaN).concat(item.first!=null&&item.second!=null?[Number(item.first)+Number(item.second)]:[]);
    return values.some(value=>Number.isFinite(value)&&value>=0&&value<=100);
   }).length));
   try{renderBoatersAiMetricsPanel(data);}catch(renderError){console.warn('[KRESTIVA] AI metrics panel render failed',renderError);}
   const captured=data.captured_at?new Date(data.captured_at).toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit'}):'';
   if(events>0&&metricCount>0){
    setStatus(aiNode,'✓ 展開'+events+'件・AI3連対率等'+metricCount+'艇 保存済み'+(captured?' · '+captured:''),'#16845d');
   }else if(events>0){
    setStatus(aiNode,'△ 展開'+events+'件は保存済み／連対率データは未取得（BOATERS側を確認）'+(captured?' · '+captured:''),'#b7791f');
   }else if(metricCount>0){
    setStatus(aiNode,'△ AI3連対率等'+metricCount+'艇を保存済み／展開データなし'+(captured?' · '+captured:''),'#b7791f');
   }else{
    setStatus(aiNode,'受信記録あり・有効な展開／連対率データなし','#b7791f');
   }
  }catch(error){
   setStatus(aiNode,'確認エラー：'+(error?.message||String(error)),'#b91c1c');
  }
 })();
 await Promise.allSettled([oddsTask,aiTask]);
 if(checkedNode)checkedNode.textContent='確認日時 '+stamp()+'（'+date+'・'+venue+'場 '+race+'R）';
 if(refreshButton){refreshButton.disabled=false;refreshButton.textContent='↻ 更新';refreshButton.style.opacity='1';}
 refreshBoatersConnectionStatus.inFlight=false;
}
async function loadKrestivaAfterRaceAudit(){
 const status=document.getElementById('krAuditStatus'),button=document.getElementById('krAuditRefresh');
 const dateInput=document.getElementById('krAuditDate');
 if(!status)return;
 if(dateInput&&!dateInput.value){
  dateInput.value=typeof localDateString==='function'?localDateString():new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Tokyo'});
 }
 const date=(dateInput?.value||'').replaceAll('-','');
 const dateQ=date?'?date='+encodeURIComponent(date):'',raceQ=date?'?race_date='+encodeURIComponent(date):'';
 const set=(id,v)=>{const e=document.getElementById(id);if(e)e.textContent=v};
 const n=v=>Number(v||0).toLocaleString('ja-JP'),pct=v=>v==null?'—':Number(v).toFixed(1)+'%',yen=v=>v==null?'—':(Number(v)<0?'−':'')+'¥'+Math.abs(Number(v)).toLocaleString('ja-JP');
 if(button){button.disabled=true;button.textContent='取得中…'}status.textContent='保存済みデータを読み込み中（読み取り専用）…';
 try{
  // Detailed scenario summary, pending list and condition analysis are loaded by the scenario screen.
  // Avoid requesting those expensive full-history aggregates twice on verification entry.
  const urls=['/api/history/performance'+raceQ,'/api/scenario-evaluation/data-coverage','/api/funds/performance'];
  const rs=await Promise.all(urls.map(u=>fetch(u,{cache:'no-store'})));
  const bad=rs.find(r=>!r.ok);if(bad){let msg='HTTP '+bad.status;try{msg=(await bad.json()).detail||msg}catch(_){}throw new Error(msg)}
  const [p,cov,funds]=await Promise.all(rs.map(r=>r.json()));
  set('krPredCount',n(p.predictions_saved)+'件');set('krEvalCount',n(p.evaluated_races)+'レース');set('krHeadRate',pct(p.head_candidate_hit_rate));set('krRideRate',pct(p.rideside_hit_rate));
  const unmatched=Math.max(0,Number(p.predictions_saved||0)-Number(p.evaluated_races||0));
  set('krPendingCount',n(unmatched)+'件');
  set('krRealRecords',n(funds.settled_records)+'件（全期間）');set('krRealRoi',pct(funds.roi));set('krRealNet',yen(funds.net));
  set('krPurchaseNote','購入記録：登録 '+n(funds.records)+'件／確定 '+n(funds.settled_records)+'件／未確定 '+n(funds.pending_records)+'件／テスト '+n(funds.test_records)+'件。確定記録が0件の場合、回収率・収支は算出できません。');
  const vm=new Map((p.venue_stats||[]).map(v=>[String(v.venue_code),v]));
  document.querySelectorAll('#krestivaAfterRacePanel tbody tr[data-krestiva-venue]').forEach(row=>{
   const v=vm.get(String(Number(row.dataset.krestivaVenue)));
   const put=(s,x)=>{const e=row.querySelector(s);if(e)e.textContent=x};
   if(!v){put('.kr-v-eval','0件');put('.kr-v-hit','—');put('.kr-v-state','照合データなし');return}
   put('.kr-v-eval',n(v.evaluated_races)+'件');put('.kr-v-hit',n(v.rideside_hits)+'件 / '+pct(v.rideside_hit_rate));put('.kr-v-state','照合済み');
  });
  const coverage=(cov.tables||[]).map(t=>t.table+'：'+n(t.rows)+'行（'+(t.first_date||'—')+'〜'+(t.last_date||'—')+'）');
  if(cov.feature_evidence)coverage.push('特徴量保存：'+n(cov.feature_evidence.rows)+'件（'+(cov.feature_evidence.first_date||'—')+'〜'+(cov.feature_evidence.last_date||'—')+'）');
  set('krCoverage',cov.enabled===false?'DB未接続または取得不可':coverage.join(' ／ ')||'保存データなし');
  set('krConditions','詳細な条件別分析は「展開予想」画面で表示します。');
  status.textContent='更新完了。保存予想 '+n(p.predictions_saved)+'件のうち結果照合 '+n(p.evaluated_races)+'件、未照合 '+n(unmatched)+'件。結果未取得・未照合は不的中扱いにしていません。展開シミュレーション・実購入は別集計です。実購入成績は全期間。対象日：'+(date||'全期間');
 }catch(e){status.textContent='取得失敗：'+(e?.message||String(e))+'。保存データは変更していません。'}
 finally{if(button){button.disabled=false;button.textContent='データ更新'}}
}
function switchMainTab(name){
  if(name==='funds'){
    const input=document.getElementById('fundDate');
    const today=localDateString();
    const raceDate=document.getElementById('raceDate')?.value||'';
    if(input&&!input.dataset.userEdited&&(!input.value||(input.value!==today&&(!raceDate||raceDate===today))))input.value=today;
    if(input&&!input.dataset.todayDefaultBound){input.dataset.todayDefaultBound='1';input.addEventListener('change',()=>{input.dataset.userEdited='1';});}
  }
  document.body.classList.toggle('kr-race-active',name==='race');
  if(name==='dice'){bindDiceRaceSelector();}
  if(name==='afterRace'){loadKrestivaAfterRaceAudit();}
  if(name==='race'){
    renderKrestivaRaceHub();
    loadKrestivaVenueDetail();
    const hasTodayCache=venueStatusSavedDate===selectedRaceDate()&&Object.keys(venueStatusData||{}).length>0;
    const updatedLabel=document.getElementById('krIphoneUpdatedAt');
    if(hasTodayCache){
      if(updatedLabel)updatedLabel.textContent='保存済み情報 '+(venueStatusCacheSavedAt?new Date(venueStatusCacheSavedAt).toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit'}):'を表示中');
      if(!venueStatusCacheSavedAt||Date.now()-venueStatusCacheSavedAt>90000)refreshVenueStatuses();
    }else if(isDailyVenueFetchPaused()){
      showDailyVenueFetchWait();
      scheduleVenueStatusRetry(selectedRaceDate());
    }else{
      if(updatedLabel)updatedLabel.textContent='開催情報を取得中…';
      refreshVenueStatuses();
    }
  }

  const previousTab=switchMainTab.lastTab||null;
  document.querySelectorAll(".main-tab").forEach(button=>button.classList.toggle("active",button.dataset.tab===name));
  document.querySelectorAll("[data-krx-tab]").forEach(button=>button.classList.toggle("active",button.dataset.krxTab===name));
  document.querySelectorAll("[data-panel]").forEach(panel=>{panel.hidden=panel.dataset.panel!==name});
  const fundDeadlineSticky=document.getElementById('fundDeadlineSticky');
  if(fundDeadlineSticky)fundDeadlineSticky.style.display=name==='funds'?'block':'none';
  if(oddsAutoRefreshTimer){clearInterval(oddsAutoRefreshTimer);oddsAutoRefreshTimer=null;}
  if(safariConnectionStatusTimer){clearInterval(safariConnectionStatusTimer);safariConnectionStatusTimer=null;}
  if(fundOddsRefreshTimer){clearInterval(fundOddsRefreshTimer);fundOddsRefreshTimer=null;}
  if(name!=="ai")stopAiPreviewAutoRefresh();
  if(name==="ai"){syncHeadModeLabel();syncAiPreviewAutoRefresh();}
  if(name==="settings"){
    loadKrestivaSettings();
    // Refresh push status on every settings-tab entry, after the panel is visible.
    ensureKrestivaPushPanel();
    updateKrestivaPushUi();
  }
  if(name==="home"){loadHomeDashboard();startUpcomingRaceRefresh();}
  if(name==="analysis")loadAiAnalysis();
  if(name==="researchLab"&&typeof loadKrestivaResearchLab==="function")loadKrestivaResearchLab();
  if(name==="ssOdds"&&typeof loadSsOddsHunt==="function")loadSsOddsHunt();
  if(name==="audit")loadScenarioEvaluation();
  if(name==="venueMode")syncVenueModePanel();
  if(name==="scenario")loadScenarioPrediction(false);
  if(name==="odds"){
    // Official server fetch is primary; Safari/BOATERS import remains a manual fallback.
    setTimeout(()=>{
      if(document.querySelector('[data-panel="odds"]')?.hidden===false){
        loadScheduledApifyAuditStatus();
        refreshBoatersConnectionStatus();
      }
    },1200);
    safariConnectionStatusTimer=setInterval(()=>{if(document.querySelector('[data-panel="odds"]')?.hidden===false)refreshBoatersConnectionStatus();},30000);
    const oddsStatusNode=document.getElementById("oddsStatus");
    if(oddsStatusNode)oddsStatusNode.textContent="選択中レースの公式オッズを自動取得しています…";
    scheduleSelectedOfficialOddsFetch('オッズ画面表示');
    syncOddsAutoRefresh();
  }else if(name==="funds"){
    // Prefer the exact race attached to the latest AI prediction.
    const aiDateRaw=String(lastRideSideFundData?.race_date||"").replaceAll("-","");
    const aiVenue=Number(lastRideSideFundData?.venue||0);
    const aiRace=Number(lastRideSideFundData?.race_no||0);
    const hasValidAiRace=/^\d{8}$/.test(aiDateRaw)&&aiVenue>=1&&aiVenue<=24&&aiRace>=1&&aiRace<=12;
    const selectedDate=hasValidAiRace?aiDateRaw.slice(0,4)+"-"+aiDateRaw.slice(4,6)+"-"+aiDateRaw.slice(6,8):(document.getElementById("raceDate")?.value||localDateString());
    const selectedVenue=String(hasValidAiRace?aiVenue:(document.getElementById("venue")?.value||"14"));
    const selectedRace=String(hasValidAiRace?aiRace:(document.getElementById("race")?.value||"1"));
    // Keep the global race selector and the funding selector on the same race.
    const mainDate=document.getElementById("raceDate"),mainVenue=document.getElementById("venue"),mainRace=document.getElementById("race");
    if(mainDate)mainDate.value=selectedDate;
    if(mainVenue)mainVenue.value=selectedVenue;
    if(mainRace)mainRace.value=selectedRace;
    if(typeof updateVenueLabel==="function")updateVenueLabel();
    if(typeof selectRace==="function")selectRace(Number(selectedRace));
    if(typeof persistSelectedRaceState==="function")persistSelectedRaceState();
    const fundDate=document.getElementById("fundDate");
    const fundVenue=document.getElementById("fundVenue");
    const fundRace=document.getElementById("fundRace");
    if(fundDate)fundDate.value=selectedDate;
    if(fundVenue){
      if(![...fundVenue.options].some(option=>option.value===selectedVenue)){
        fundVenue.innerHTML=Object.keys(venueNames).map(code=>"<option value='"+code+"'>"+code.padStart(2,"0")+"｜"+venueNames[code]+"</option>").join("");
      }
      fundVenue.value=selectedVenue;
    }
    if(fundRace)fundRace.value=selectedRace;
    // Query Safari persistence independently of odds-row state and odds-fetch locks.
    const persistenceDate=String(fundDate?.value||selectedDate).replaceAll("-","");
    const persistenceVenue=Number(fundVenue?.value||selectedVenue);
    const persistenceRace=Number(fundRace?.value||selectedRace);
    refreshFundServerPersistenceStatus(persistenceDate,persistenceVenue,persistenceRace);
    ["fundDate","fundVenue","fundRace"].forEach(id=>{
      const field=document.getElementById(id);
      if(field&&!field.dataset.persistenceStatusBound){
        field.dataset.persistenceStatusBound="1";
        field.addEventListener("change",()=>{
          const d=String(document.getElementById("fundDate")?.value||"").replaceAll("-","");
          const v=Number(document.getElementById("fundVenue")?.value||0);
          const r=Number(document.getElementById("fundRace")?.value||0);
          if(d&&v>=1&&v<=24&&r>=1&&r<=12)refreshFundServerPersistenceStatus(d,v,r);
        });
      }
    });
    const fundSignalNode=document.getElementById("fundStakeSignal");
    const fundSignal=lastRideSideFundData?.low_odds_stake_signal||null;
    const aiMatchesCurrent=Boolean(lastRideSideFundData&&
      String(lastRideSideFundData.venue).padStart(2,"0")===selectedVenue.padStart(2,"0")&&
      String(lastRideSideFundData.race_date||selectedDate).replaceAll("-","")===selectedDate.replaceAll("-","")&&
      Number(lastRideSideFundData.race_no)===Number(selectedRace));
    if(fundSignalNode){
      if(fundSignal&&aiMatchesCurrent){
        const label=fundSignal.tier==="S"?"Sランク｜厚張り候補":fundSignal.tier==="A"?"Aランク｜通常ベット候補":fundSignal.tier==="見送り"?"見送り候補":"判定保留";
        fundSignalNode.textContent="厚張り判定："+label+"。"+(fundSignal.reason||"")+(fundSignal.budget_policy||"")+(fundSignal.tier==="S"?" 対象："+(fundSignal.stake_tickets||[]).map(x=>x.ticket).join("／"):"");
        fundSignalNode.style.borderColor=fundSignal.tier==="S"?"#86c99e":fundSignal.tier==="見送り"?"#efb2b2":"#dbe3ef";
      }else{
        const memoRows=typeof currentOddsMemo==="function"?currentOddsMemo():[];
        const memoCount=memoRows.filter(x=>x.ticket).length;
        fundSignalNode.textContent=aiMatchesCurrent
          ?"AI予想の厚張り判定はありません。保存済み買い目メモ "+memoCount+"点と取得済みオッズから資金配分できます。"
          :"AI予想が現在のレースと一致していません。AI予想がなくても、保存済み買い目メモとオッズから資金配分できます。買い目メモ "+memoCount+"点。";
        fundSignalNode.style.borderColor="#dbe3ef";
      }
    }
    // Restore the selected race's saved allocation whenever the funding form
    // is empty, even if an AI prediction object happens to match this race.
    // The importer resolves the memo by fundDate/fundVenue/fundRace and merges
    // server + device copies; it preserves every saved ticket and stake amount.
    const existingFundTickets=typeof fundRows==="function"?fundRows().filter(x=>x.ticket):[];
    if(!existingFundTickets.length){
      setFundOddsAutoStatus("選択レースの保存済み買い目を確認中…");
      Promise.resolve(importOddsMemoToFunds({silent:true,auto:true})).then(restored=>{
        const panel=document.querySelector('[data-panel="funds"]');
        if(!panel||panel.hidden)return;
        if(restored){
          // importOddsMemoToFunds starts the first odds refresh after restoring rows.
          return;
        }
        setFundOddsAutoStatus("このレースの保存済み買い目はありません。買い目を追加すると公式オッズの自動更新を開始します。","warn");
      }).catch(error=>{
        setFundOddsAutoStatus("保存済み買い目の復元に失敗しました："+(error?.message||String(error)),"warn");
      });
    }else{
      // Existing user-entered rows are never replaced or reallocated.
      refreshFundOdds();
    }
    // Keep checking while the funding tab remains open, including after deadline.
    // Post-deadline checks continue until the official closing snapshot is saved.
    fundOddsRefreshTimer=setInterval(()=>{
      const fundsPanel=document.querySelector('[data-panel="funds"]');
      if(!fundsPanel||fundsPanel.hidden){
        clearInterval(fundOddsRefreshTimer);fundOddsRefreshTimer=null;return;
      }
      refreshFundOdds();
    },30000);
  }
  if(previousTab!==name)window.scrollTo({top:0,behavior:"instant"});
  // Re-align the race panel to the top after its async hub setup; prevent
  // race-tab entry from leaving Safari midway down the page.
  if(name==="race"&&!window.__krxRaceTabViewportLockV1){
    window.__krxRaceTabViewportLockV1=true;
    const alignRaceTop=()=>{if(document.querySelector('[data-panel="race"]')?.hidden===false)window.scrollTo({top:0,left:0,behavior:"instant"});};
    requestAnimationFrame(alignRaceTop);
    setTimeout(alignRaceTop,80);
    setTimeout(()=>{alignRaceTop();window.__krxRaceTabViewportLockV1=false;},260);
  }
  switchMainTab.lastTab=name;
  // When returning from the odds screen, automatically fetch the just-imported
  // Safari/BOATERS snapshot and reflect it in the AI screen.
  if(name==="ai"&&previousTab==="odds"){
    setTimeout(()=>{
      if(document.querySelector('[data-panel="ai"]')?.hidden===false){
        autoRefreshOddsOnAiEntry().catch(error=>{
          const button=document.getElementById("aiQuickRefreshOddsButton");
          if(button)button.textContent="オッズ未取得・再確認";
          const status=document.getElementById("oddsStatus");
          if(status)status.textContent="AI画面へ戻った後の自動反映に失敗しました："+(error?.message||String(error))+"。オッズを確認してから使用してください。";
        });
      }
    },80);
  }
}
switchMainTab.lastTab=null;
async function autoRefreshOddsOnAiEntry(){
 const button=document.getElementById("aiQuickRefreshOddsButton");
 if(button){button.disabled=true;button.textContent="最新オッズ自動反映中…";}
 const status=document.getElementById("oddsStatus");
 if(status)status.textContent="オッズ画面から戻りました。Safariで受信した最新オッズを自動確認しています…";
 try{
  const ok=await autoLoadOddsWithRetry();
  if(button)button.textContent=ok?"最新オッズ反映済み ✓":"オッズ未取得・再確認";
  if(status&&!ok)status.textContent="最新オッズを自動確認しましたが、有効な受信データがありません。BOATERSで対象レースのオッズを再取得してください。";
  return ok;
 }finally{
  if(button)button.disabled=false;
 }
}
let racePage=1;
const racesPerPage=3;
let dailyRaceSortMode='deadline';
// Share concurrent reads for the same race and keep only short-lived display data.
// A null score is retried sooner because a missing model may be saved moments later.
const dailyRaceAgreementCache=new Map();
const dailyRaceAgreementInFlight=new Map();
const DAILY_RACE_AGREEMENT_TTL_MS=30000;
const DAILY_RACE_AGREEMENT_MISSING_TTL_MS=5000;
function applyDailyRaceSort(){
 const list=document.getElementById('dailyRaceList');if(!list)return;
 const cards=[...list.querySelectorAll(':scope > .daily-race')];
 const mode=document.getElementById('dailyRaceSort')?.value||dailyRaceSortMode;dailyRaceSortMode=mode;
 cards.sort((a,b)=>{
  if(mode==='agreement'){
   const av=Number(a.dataset.aiAgreement),bv=Number(b.dataset.aiAgreement),ah=Number.isFinite(av),bh=Number.isFinite(bv);
   if(ah!==bh)return ah?-1:1;if(ah&&av!==bv)return bv-av;
  }else if(mode==='deadline'){
   const av=Date.parse(a.dataset.closedAt||''),bv=Date.parse(b.dataset.closedAt||''),ah=Number.isFinite(av),bh=Number.isFinite(bv);
   if(ah!==bh)return ah?-1:1;if(ah&&av!==bv)return av-bv;
  }
  return Number(a.dataset.race||0)-Number(b.dataset.race||0);
 });
 cards.forEach(card=>list.append(card));updateRacePagination();
}
async function loadDailyRaceAgreement(card,raceDate,venue,raceNo,requestId){
 const key=raceDate+'-'+venue+'-'+raceNo;
 const now=Date.now(),cached=dailyRaceAgreementCache.get(key);
 const ttl=cached?.score===null?DAILY_RACE_AGREEMENT_MISSING_TTL_MS:DAILY_RACE_AGREEMENT_TTL_MS;
 if(cached&&now-cached.at<ttl){
  const score=cached.score;
  if(score!==null)card.dataset.aiAgreement=String(score);
  renderDailyRaceAgreement(card,score);
  return;
 }
 try{
  let pending=dailyRaceAgreementInFlight.get(key);
  if(!pending){
   pending=(async()=>{
    const response=await fetch('/api/verification/model-race/'+raceDate+'/'+venue+'/'+raceNo,{cache:'no-store',headers:{Accept:'application/json'}});
    if(!response.ok)throw new Error('HTTP '+response.status);
    const snapshot=await response.json(),models=snapshot.models||{};
    const keys=['new_ai_v2','legacy_ai','rideside','krestiva_character'];
    const heads=keys.map(key=>Array.isArray(models[key]?.heads)?Number(models[key].heads[0]):NaN).filter(n=>Number.isInteger(n)&&n>=1&&n<=6);
    const score=heads.length===4?Math.max(...[1,2,3,4,5,6].map(n=>heads.filter(x=>x===n).length))/4*100:null;
    dailyRaceAgreementCache.set(key,{score,at:Date.now()});
    return score;
   })().finally(()=>dailyRaceAgreementInFlight.delete(key));
   dailyRaceAgreementInFlight.set(key,pending);
  }
  const score=await pending;
  if(requestId!==raceLoadRequestId||!card.isConnected)return;
  if(score!==null)card.dataset.aiAgreement=String(score);
  renderDailyRaceAgreement(card,score);
  if((document.getElementById('dailyRaceSort')?.value||dailyRaceSortMode)==='agreement')applyDailyRaceSort();
 }catch(_){
  if(requestId===raceLoadRequestId&&card.isConnected)renderDailyRaceAgreement(card,null);
 }
}
function renderDailyRaceAgreement(card,score){
 let node=card.querySelector('.daily-ai-agreement');
 if(!node){node=document.createElement('span');node.className='muted daily-ai-agreement';node.style.cssText='font-size:12px;margin-left:8px';card.querySelector('.daily-race-head')?.append(node);}
 node.textContent=score===null?'AI一致度 —（4モデル未揃い）':'AI一致度 '+Math.round(score)+'%';
}
function onDailyRaceSortChange(){applyDailyRaceSort();}
function updateRacePagination(){
  const list=document.getElementById("dailyRaceList");
  const nav=document.getElementById("racePagination");
  if(!list||!nav)return;
  const cards=[...list.children];
  const pageCount=Math.ceil(cards.length/racesPerPage);
  if(!pageCount){nav.innerHTML="";return}
  racePage=Math.max(1,Math.min(racePage,pageCount));
  cards.forEach((card,index)=>{card.hidden=index<((racePage-1)*racesPerPage)||index>=(racePage*racesPerPage)});
  nav.innerHTML="";
  const prev=document.createElement("button");prev.type="button";prev.className="secondary";prev.textContent="前へ";prev.disabled=racePage===1;prev.addEventListener("click",()=>goRacePage(racePage-1));nav.append(prev);
  const label=document.createElement("span");label.className="race-page-label";label.textContent=((racePage-1)*racesPerPage+1)+"〜"+Math.min(racePage*racesPerPage,cards.length)+"R / "+cards.length+"R";nav.append(label);
  const next=document.createElement("button");next.type="button";next.className="secondary";next.textContent="次へ";next.disabled=racePage===pageCount;next.addEventListener("click",()=>goRacePage(racePage+1));nav.append(next);
  for(let page=1;page<=pageCount;page++){const b=document.createElement("button");b.type="button";b.textContent=String(page);b.className=page===racePage?"":"secondary";b.setAttribute("aria-label",page+"ページ");b.addEventListener("click",()=>goRacePage(page));nav.append(b)}
}
function goRacePage(page){racePage=page;updateRacePagination();document.getElementById("dailyRaceCard").scrollIntoView({behavior:"smooth",block:"start"})}

function toggleDeadlineDrawer(force){
 const dock=document.getElementById('krestivaDeadlineDock');
 const toggle=document.getElementById('krestivaDeadlineToggle');
 if(!dock||!toggle)return;
 const open=typeof force==='boolean'?force:!dock.classList.contains('open');
 dock.classList.toggle('open',open);
 toggle.setAttribute('aria-expanded',String(open));
 const chevron=toggle.querySelector('.deadline-chevron');
 if(chevron)chevron.textContent=open?'›':'‹';
}
function updateDeadlineDrawer(left,timeLabel,closed){
 const race=document.getElementById('deadlineDrawerRace');
 const time=document.getElementById('deadlineDrawerTime');
 const remain=document.getElementById('deadlineDrawerLeft');
 const date=document.getElementById('deadlineDrawerDate');
 const dock=document.getElementById('krestivaDeadlineDock');
 const tabTime=document.getElementById('deadlineDrawerTabTime');
 const toggle=document.getElementById('krestivaDeadlineToggle');
 const fundSticky=document.getElementById('fundDeadlineSticky');
 if(!race||!time||!remain||!date)return;
 const venue=(document.getElementById('currentRaceVenue')?.textContent||'').trim();
 const raceDate=(document.getElementById('currentRaceDate')?.textContent||'').trim();
 race.textContent=venue||'選択中レース';
 date.textContent=raceDate;
 time.textContent=closed?'締切済み':(timeLabel?'締切 '+timeLabel:'締切時刻を取得中…');
 remain.textContent=closed?'このレースの投票締切を過ぎています':(left||'残り時間を確認中…');
 let seconds=null;
 if(!closed&&typeof aiPreviewDeadlineMs==='number'&&Number.isFinite(aiPreviewDeadlineMs)){
  seconds=Math.max(0,Math.ceil((aiPreviewDeadlineMs-Date.now())/1000));
 }
 let glance='--:--',state='unavailable';
 if(closed){glance='済';state='closed'}
 else if(seconds!==null){
  const hh=Math.floor(seconds/3600),mm=Math.floor((seconds%3600)/60),ss=seconds%60;
  glance=hh>0?String(hh)+':'+String(mm).padStart(2,'0')+':'+String(ss).padStart(2,'0'):String(mm).padStart(2,'0')+':'+String(ss).padStart(2,'0');
  state=seconds<=300?'critical':seconds<=900?'urgent':'normal';
 }
 if(tabTime)tabTime.textContent=glance;
 if(fundSticky){
  fundSticky.innerHTML=closed
   ?'締切済み｜'+(timeLabel?'締切 '+timeLabel:'')
   :(timeLabel?'締切 '+timeLabel+'　':'締切時刻未取得　')+'<strong>'+(seconds===null?'残り --:--':glance)+'</strong>';
  fundSticky.classList.remove('deadline-urgent','deadline-critical','deadline-closed');
  if(state==='urgent'||state==='critical'||state==='closed')fundSticky.classList.add('deadline-'+state);
 }
 if(dock){dock.classList.remove('deadline-urgent','deadline-critical','deadline-closed','deadline-unavailable');if(state!=='normal')dock.classList.add('deadline-'+state);}
 if(toggle)toggle.setAttribute('aria-label',closed?'締切済み':seconds===null?'締切時刻未取得':'締切まで '+glance);
}
let raceDeadlineTimer=null;
function renderRaceDeadline(closedAt){
  const node=document.getElementById('currentRaceDeadline');
  const oddsNode=document.getElementById('oddsRaceDeadlineValue');
  const oddsRace=document.getElementById('oddsRaceDeadlineRace');
  if(oddsRace){const v=Number(document.getElementById('venue')?.value||0),r=Number(document.getElementById('race')?.value||0);oddsRace.textContent=(venueNames[v]||'競艇場未選択')+' '+(r?r+'R':'レース未選択');}
  if(raceDeadlineTimer){clearInterval(raceDeadlineTimer);raceDeadlineTimer=null}
  if(!node){if(oddsNode)oddsNode.textContent='締切時刻：未取得';return;}
  if(!closedAt){aiPreviewDeadlineMs=null;node.textContent='締切時刻：未取得';if(oddsNode)oddsNode.textContent='締切時刻：未取得';updateDeadlineDrawer('締切時刻を取得できていません','',false);const fundNode=document.getElementById('fundRaceDeadline');if(fundNode)fundNode.textContent='締切まで：締切時刻を取得中';return}
  let raw=String(closedAt).trim();
  if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(raw))raw=raw.replace(' ','T');
  if (!/(Z|[+-]\d{2}:?\d{2})$/.test(raw))raw+='+09:00';
  const deadline=new Date(raw);
  if(Number.isNaN(deadline.getTime())){aiPreviewDeadlineMs=null;node.textContent='締切時刻：未取得';updateDeadlineDrawer('締切時刻を取得できていません','',false);return}
  aiPreviewDeadlineMs=deadline.getTime();
  const timeLabel=new Intl.DateTimeFormat('ja-JP',{timeZone:'Asia/Tokyo',hour:'2-digit',minute:'2-digit',hour12:false}).format(deadline);
  const update=()=>{
    const remain=deadline.getTime()-Date.now();
    if(remain<=0){
      node.textContent='締切予定 '+timeLabel+' ／ 締切済み';if(oddsNode){oddsNode.textContent='締切予定 '+timeLabel+' ／ 締切済み';oddsNode.classList.remove('is-warning','is-urgent','is-critical');oddsNode.classList.add('is-expired');}
      updateDeadlineDrawer('',timeLabel,true);
      const fundNode=document.getElementById('fundRaceDeadline');if(fundNode)fundNode.textContent='締切済み（'+timeLabel+'）';
      if(typeof updateFundCombinedOdds==='function')updateFundCombinedOdds();
      syncVenueModePanel();
      // Stop only the general race/odds-board timers here. The funds tab
      // owns its own 30-second official closing-odds polling until DB+history
      // persistence is confirmed; do not cancel it from the global countdown.
      if(oddsRefreshTimer){clearInterval(oddsRefreshTimer);oddsRefreshTimer=null;}
      if(oddsAutoRefreshTimer){clearInterval(oddsAutoRefreshTimer);oddsAutoRefreshTimer=null;}
      const oddsStatusNode=document.getElementById('oddsStatus');
      if(oddsStatusNode)oddsStatusNode.textContent='締切時刻に到達しました。資金配分画面では公式締切時オッズを確認中です。';
      const finalCaptureKey=(document.getElementById('raceDate')?.value||'')+'-'+(document.getElementById('venue')?.value||'')+'-'+(document.getElementById('race')?.value||'');
      if(raceDeadlineFinalCaptureKey!==finalCaptureKey&&typeof refreshFundOdds==='function'){
        raceDeadlineFinalCaptureKey=finalCaptureKey;
        refreshFundOdds();
      }
      if(raceDeadlineTimer){clearInterval(raceDeadlineTimer);raceDeadlineTimer=null}
      return;
    }
    const total=Math.floor(remain/1000);
    const hours=Math.floor(total/3600),minutes=Math.floor((total%3600)/60),seconds=total%60;
    const left=hours>0?'あと'+hours+'時間'+minutes+'分':minutes>0?'あと'+minutes+'分'+seconds+'秒':'あと'+seconds+'秒';
    node.textContent='締切予定 '+timeLabel+' ／ '+left;
    if(oddsNode){oddsNode.textContent='締切予定 '+timeLabel+' ／ '+left;const warning=remain<=5*60*1000&&remain>3*60*1000;const urgent=remain<=3*60*1000&&remain>60*1000;const critical=remain<=60*1000;oddsNode.classList.toggle('is-warning',warning);oddsNode.classList.toggle('is-urgent',urgent);oddsNode.classList.toggle('is-critical',critical);oddsNode.classList.remove('is-expired');oddsNode.style.color=critical?'#ff7777':urgent?'#ffbd72':warning?'#ffe4a3':'#f4f8ff';oddsNode.style.textShadow=critical?'0 0 12px rgba(255,70,70,.48)':urgent?'0 0 10px rgba(255,166,75,.28)':'none';}
    updateDeadlineDrawer(left,timeLabel,false);
    const fundNode=document.getElementById('fundRaceDeadline');if(fundNode)fundNode.textContent='締切まで：'+left+'（'+timeLabel+'）';
    syncVenueModePanel();
  };
  update();
  raceDeadlineTimer=setInterval(update,1000);
}
function syncVenueModePanel(){
  const venueCode=Number(document.getElementById('venue')?.value||14);
  const raceNo=Number(document.getElementById('race')?.value||1);
  const date=selectedRaceDate();
  const venueName=venueNames[venueCode]||('場コード'+venueCode);
  const raceNode=document.getElementById('venueModeRace');
  const dateNode=document.getElementById('venueModeDate');
  const deadlineNode=document.getElementById('venueModeDeadline');
  if(raceNode)raceNode.textContent=String(venueCode).padStart(2,'0')+'｜'+venueName+'　'+raceNo+'R';
  if(dateNode)dateNode.textContent=date.length===8?date.slice(0,4)+'年'+Number(date.slice(4,6))+'月'+Number(date.slice(6,8))+'日':'開催日未設定';
  const source=document.getElementById('currentRaceDeadline');
  if(deadlineNode)deadlineNode.textContent=source?.textContent||'締切時刻：未取得';
}
function updateCurrentRaceBanner(){
  const venueCode=Number(document.getElementById('venue')?.value||14);
  const raceNo=Number(document.getElementById('race')?.value||1);
  const date=selectedRaceDate();
  const venueName=venueNames[venueCode]||('場コード'+venueCode);
  const dateLabel=date.length===8?date.slice(0,4)+'年'+Number(date.slice(4,6))+'月'+Number(date.slice(6,8))+'日':'開催日未設定';
  const venueNode=document.getElementById('currentRaceVenue');
  const dateNode=document.getElementById('currentRaceDate');
  if(venueNode)venueNode.textContent=String(venueCode).padStart(2,'0')+'｜'+venueName+'　'+raceNo+'R';
  if(dateNode)dateNode.textContent=dateLabel+' のレースを分析中';
  const fundVenue=document.getElementById('fundRaceVenue');if(fundVenue)fundVenue.textContent='会場：'+venueName+'　｜　レース：'+raceNo+'R　｜　'+dateLabel;
  // The race-list endpoint carries the scheduled closing time even when /api/live omits it.
  const raceList=typeof venueRaceCache!=='undefined'?venueRaceCache.get(String(venueCode)+':'+date):null;
  const selectedRace=raceList?.races?.find(item=>Number(item.race_no)===raceNo);
  renderRaceDeadline(selectedRace?.closed_at||null);
  aiPreviewLastSignature='';
  const board=document.getElementById('oddsBoard');
  if(board)board.hidden=true;
  if(typeof renderOddsMemo==='function')renderOddsMemo();
  syncVenueModePanel();
}
function selectRace(number){
  const raceNo=Math.max(1,Math.min(12,Number(number)||1));
  document.getElementById('race').value=String(raceNo);
  // Mirror the race number synchronously into the integrated selector before
  // dispatching async selection events. Menu buttons read the legacy field;
  // dashboard loaders read the integrated field, so both must change together.
  const integratedRace=document.getElementById('krxRaceSelect');
  if(integratedRace&&[...integratedRace.options].some(option=>Number(option.value)===raceNo))integratedRace.value=String(raceNo);
  // Keep the historical Apify form independent: changing the main race
  // selector must never change the date, venue, or race sent to an Actor.
  persistSelectedRaceState();
  document.querySelectorAll('.race-tab').forEach(btn=>btn.classList.toggle('active',Number(btn.dataset.race)===raceNo));
  updateCurrentRaceBanner();
  const quickRace=document.getElementById('aiRaceQuickSelect');if(quickRace)quickRace.value=String(raceNo);
  // Keep every race-detail heading bound to the same canonical venue/race
  // selection, including calls that bypass selectRaceAndLoad().
  const venueCode=Number(document.getElementById('venue')?.value||14);
  const venueName=venueNames[venueCode]||('場コード'+venueCode);
  const selectedTitle=venueName+' '+raceNo+'R';
  const selectedHeading=document.getElementById('krRaceSelectedVenue');if(selectedHeading)selectedHeading.textContent=selectedTitle;
  const quickTitle=document.getElementById('krSelectedRaceQuickNavTitle');if(quickTitle)quickTitle.textContent=selectedTitle+' メニュー';
  const listTitle=document.getElementById('krRaceListTitle');if(listTitle)listTitle.textContent=selectedTitle+' のレース情報';
  document.querySelectorAll('.daily-race').forEach(card=>card.classList.toggle('selected-race',Number(card.dataset.race)===raceNo));
  const cards=[...document.getElementById("dailyRaceList").children];
  const index=cards.findIndex(card=>Number(card.dataset.race)===raceNo);
  if(index>=0){racePage=Math.floor(index/racesPerPage)+1;updateRacePagination()}
  scheduleSelectedOfficialOddsFetch('レース変更');
  window.dispatchEvent(new CustomEvent('krestiva:selected-race-change',{detail:{reason:'race',venue:venueCode,race:raceNo,date:selectedRaceDate()}}));
}
let raceLoadRequestId=0;
const venueRaceCache=new Map();
let raceProgressRefreshTimer=null;
async function refreshRaceProgress(){
  const venue=document.getElementById('venue')?.value;
  const date=selectedRaceDate();
  const cards=[...document.querySelectorAll('.daily-race')];
  if(!venue||!cards.length||date!==localDateString().replaceAll('-','')) return;
  try{
    const response=await fetch('/api/venue-progress/'+encodeURIComponent(venue)+'?date='+date,{cache:'no-store'});
    const data=await response.json();
    if(!response.ok||!data.available||!data.progress) return;
    const current=Number(data.progress.current_race);
    const progress=data.progress.progress;
    currentOfficialProgress=progress;
    const venueFinished=current>=12 && progress==='終了';
    const summary=document.getElementById('venueFinishSummary');
    if(summary){
      summary.textContent=venueFinished
        ? '開催終了：公式進行情報で12Rまで終了を確認しました。購入・払戻の記録は「資金配分」タブで確認してください。'
        : '開催中：'+current+'R／'+(progress||'状況確認中')+'。12R終了までは自動で再確認します。';
      summary.className=venueFinished?'status good':'status';
    }
    const labels={'発売開始前':'開催前','発売中':'発売中','レース中':'レース中','終了':'結果確認中'};
    cards.forEach(card=>{
      const raceNo=Number(card.dataset.race);
      const badge=card.querySelector('.race-progress');
      if(!badge)return;
      const raceInfo=venueRaceCache.get(String(venue)+':'+date)?.races?.find(item=>Number(item.race_no)===raceNo);
      const closeMs=Date.parse(String(raceInfo?.closed_at||''));
      const resultConfirmed=!!raceInfo?.has_result||String(raceInfo?.status||'').trim()==='結果確定';
      const deadlinePassed=Number.isFinite(closeMs)&&closeMs<=Date.now();
      let label;
      if(venueFinished||resultConfirmed) label='終了';
      else if(deadlinePassed) label='締切済み・結果確認中';
      else if(raceNo>current) label='開催前';
      else if(raceNo===current) label=labels[progress]||'開催状況確認中';
      else label='結果確認中';
      badge.textContent=label;
      badge.title='BOAT RACE公式開催一覧：'+progress+'（'+current+'R）'+(Number.isFinite(closeMs)?'／締切 '+new Date(closeMs).toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit'}):'');
    });
  }catch(error){
    // Keep the schedule-feed status visible if the official progress page is unavailable.
  }
}

let automaticResultImportRunning=false;
async function autoImportFinishedResults(){
 const selected=(document.getElementById('raceDate')?.value||localDateString()).replaceAll('-','');
 if(selected!==localDateString().replaceAll('-','')||document.visibilityState==='hidden'||automaticResultImportRunning||document.getElementById('importFinishedResultsButton')?.disabled)return;
 automaticResultImportRunning=true;
 try{await importFinishedResults(true)}finally{automaticResultImportRunning=false}
}
let finishedResultsImportInProgress=false;
async function importFinishedResults(isAutomatic=false){
  if(finishedResultsImportInProgress)return;
  finishedResultsImportInProgress=true;
  const button=document.getElementById('importFinishedResultsButton');
  const status=document.getElementById('bulkResultsStatus');
  const dateInput=document.getElementById('raceDate');
  const date=(dateInput?.value||localDateString()).replaceAll('-','');
  if(button)button.disabled=true;
  if(status)status.textContent=isAutomatic?'自動確認中｜終了レースの結果を確認しています…':'0%｜結果データ取得を開始しています…';
  try{
    const response=await fetch('/api/results/import-finished?date='+encodeURIComponent(date),{method:'POST'});
    const started=await response.json();
    if(!response.ok)throw new Error(started.detail||'結果の一括保存を開始できませんでした');
    let data=null;
    for(let attempt=0;attempt<300;attempt++){
      await new Promise(resolve=>setTimeout(resolve,800));
      const progressResponse=await fetch('/api/results/import-finished/status',{cache:'no-store'});
      const progress=await progressResponse.json();
      if(!progressResponse.ok)throw new Error('進捗を取得できませんでした');
      const percent=Math.max(0,Math.min(100,Number(progress.percent||0)));
      if(status)status.textContent=percent+'%｜'+(progress.message||progress.stage||'処理中…');
      if(!progress.running){
        if(progress.error)throw new Error(progress.error);
        if(percent>=100){data=progress.result;break}
      }
    }
    if(!data)throw new Error('処理が長時間続いています。進捗を再確認してください。');
    const venues=Number(data.venues_with_results||0);
    const saved=Number(data.saved_races||0);
    const evaluated=Number(data.evaluated_predictions||0);
    const settled=await applyImportedSettlements(date,data.settlements||[]);
    const summaryDate=document.getElementById('fundSummaryDate');
    if(summaryDate)summaryDate.value=date.slice(0,4)+'-'+date.slice(4,6)+'-'+date.slice(6,8);
    renderFundDaily();
    renderLocalBetSummary();
    // These summaries use independent endpoints. Refresh them together so
    // the bulk-results workflow does not add three sequential network waits.
    const refreshResults=await Promise.allSettled([
      loadPredictionAudit(),
      loadFundPerformance(),
      refreshVirtual5000Summary()
    ]);
    const refreshFailures=refreshResults.filter(result=>result.status==='rejected').length;
    if(status)status.textContent='100%｜保存完了：'+venues+'場／'+saved+'レース。予想検証 '+evaluated+'件。資金配分の自動精算 '+settled.updated+'レース（払戻 '+settled.payout.toLocaleString()+'円）。未公開・欠損 '+Number(data.skipped_or_unavailable||0)+'件は対象外。'+(refreshFailures?' 画面更新 '+refreshFailures+'件は再読込が必要です。':'');
  }catch(error){
    if(status)status.textContent='取得できませんでした：'+(error?.message||String(error));
  }finally{if(button)button.disabled=false;finishedResultsImportInProgress=false}
}

function normalizeVenueMeetingTitle(value){
  return String(value||'').normalize('NFKC').replace(/[\\s　]+/g,'').trim();
}
function isVenueRacePayloadForSelection(payload,venue,date){
  const payloadVenue=Number(payload?.venue);
  const payloadDate=String(payload?.date||'').replaceAll('-','');
  if(!Number.isInteger(payloadVenue)||payloadVenue!==Number(venue)||payloadDate!==String(date).replaceAll('-','')||!Array.isArray(payload?.races))return false;
  if(venueStatusSavedDate===String(date).replaceAll('-','')){
    const expected=normalizeVenueMeetingTitle(venueInfo(venue)?.title);
    const first=payload.races.find(item=>Number(item?.race_no)===1)||payload.races[0];
    const actual=normalizeVenueMeetingTitle(first?.title);
    if(expected&&actual&&expected!==actual)return false;
  }
  return true;
}
async function loadVenueRaces(){
  const requestId=++raceLoadRequestId;
  const venue=document.getElementById('venue').value;
  const date=selectedRaceDate();
  const status=document.getElementById('dailyRaceStatus');
  const list=document.getElementById('dailyRaceList');
  const venueName=venueNames[Number(venue)]||('場コード'+venue);
  // The daily list is venue-specific. Clear the previous venue immediately
  // when a new request starts so old Kiryu cards cannot remain under Kojima.
  // A stale response is still rejected by requestId and current selection.
  if(list)list.replaceChildren();
  const pagination=document.getElementById('racePagination');if(pagination)pagination.replaceChildren();
  racePage=1;
  status.textContent=venueName+'のレース情報を取得中…';
  status.setAttribute('aria-busy','true');
  let refreshError=null;
  try{
    const cacheKey=venue+':'+date;
    let data=venueRaceCache.get(cacheKey);
    if(!data){
      try{
        const saved=localStorage.getItem('boatAiVenueRace:'+cacheKey);
        if(saved){
          const parsed=JSON.parse(saved);
          if(isVenueRacePayloadForSelection(parsed,venue,date)&&parsed.races.length){
            data={...parsed,savedAt:Number(parsed.savedAt)||0,fromLocalCache:true};
            venueRaceCache.set(cacheKey,data);
          }else if(parsed){
            localStorage.removeItem('boatAiVenueRace:'+cacheKey);
            venueRaceCache.delete(cacheKey);
            console.warn('Discarded mismatched saved race list',{selectedVenue:venue,selectedDate:date,payloadVenue:parsed.venue,payloadDate:parsed.date});
          }
        }
      }catch(_){}
    }
    if(isDailyVenueFetchPaused(date)&&data?.races?.length){data.savedAt=Date.now();data.fromLocalCache=true;}
    if(!data || Date.now()-Number(data.savedAt||0)>600000){
      if(isDailyVenueFetchPaused(date)){showDailyVenueFetchWait();status.textContent='当日分のレース情報は7:00から自動取得します。';status.setAttribute('aria-busy','false');return;}
      const controller=new AbortController();
      const timeoutId=setTimeout(()=>controller.abort(),90000);
      try{
        try{
          let response=null,lastFetchError=null;
          for(let attempt=0;attempt<2;attempt++){
            try{
              response=await fetch('/api/venue/'+encodeURIComponent(venue)+'/races/today?date='+date,{signal:controller.signal,cache:'no-store'});
              if(!response.ok){
                let errorBody={};try{errorBody=await response.json()}catch(_){}
                throw new Error(errorBody.detail||('HTTP '+response.status));
              }
              lastFetchError=null;break;
            }catch(fetchError){
              lastFetchError=fetchError;
              if(attempt===0)await new Promise(resolve=>setTimeout(resolve,700));
            }
          }
          if(lastFetchError)throw lastFetchError;
          const freshData=await response.json();
          if(!isVenueRacePayloadForSelection(freshData,venue,date))throw new Error('取得したレース情報の開催場または開催日が選択内容と一致しません。誤表示防止のため表示を停止しました。');
          data={...freshData,savedAt:Date.now(),fromLocalCache:false};
          venueRaceCache.set(cacheKey,data);
          try{localStorage.setItem('boatAiVenueRace:'+cacheKey,JSON.stringify(data))}catch(_){}
        }catch(fetchError){
          refreshError=fetchError;
          if(!data?.races?.length)throw fetchError;
        }
      }finally{clearTimeout(timeoutId)}
    }
    if(requestId!==raceLoadRequestId || venue!==document.getElementById('venue').value || date!==selectedRaceDate()) return;
    if(!isVenueRacePayloadForSelection(data,venue,date))throw new Error('保存済みレース情報の開催場または開催日が選択内容と一致しません。誤表示防止のため表示を停止しました。');
     if(!data.races?.length){status.textContent='本日の出走表はまだ公開されていません。';status.setAttribute('aria-busy','false');return}
    // Refresh the selected race deadline only after the authoritative venue race list
    // has been loaded; never leave a previous race's /api/live deadline on screen.
    if(typeof updateCurrentRaceBanner==='function')updateCurrentRaceBanner();
    status.textContent=venueName+'（場コード'+venue+'）／ '+data.date+' ／ '+data.races.length+'レース ／ '+data.source+(refreshError?' ／ 最新取得に失敗したため保存済み一覧を表示中':(data.fromLocalCache?' ／ 保存済み一覧を表示中':'（非公式・前日は公開データが残っていない場合があります）'));
    status.setAttribute('aria-busy','false');
    // Always render the daily schedule in canonical race order (1R to 12R).
    // The selected race is highlighted independently; it must never be moved
    // ahead of earlier races in the chronological list.
    const orderedRaces=[...data.races].sort((a,b)=>{
      const aNo=Number(a.race_no),bNo=Number(b.race_no);
      return aNo-bNo;
    });
    orderedRaces.forEach(race=>{
      const card=document.createElement('section');card.className='daily-race';card.dataset.race=race.race_no;card.dataset.closedAt=race.closed_at||'';
      const head=document.createElement('div');head.className='daily-race-head';
      head.style.cursor='pointer';
      head.setAttribute('role','button');
      head.setAttribute('tabindex','0');
      head.setAttribute('aria-label',race.race_no+'Rを選択');
      head.addEventListener('click',()=>selectRace(Number(race.race_no)));
      head.addEventListener('keydown',event=>{if(event.key==='Enter'||event.key===' '){event.preventDefault();selectRace(Number(race.race_no));}});
      const title=document.createElement('div');
      title.innerHTML='<div class="daily-race-title">'+race.race_no+'R <span style="font-size:13px;color:#667085">'+(race.grade||'一般')+'</span></div><div class="daily-race-meta">'+(race.title||'')+' '+(race.closed_at?'締切 '+race.closed_at.slice(11,16):'')+'</div>';
      const badge=document.createElement('span');badge.className='muted race-progress';badge.dataset.race=String(race.race_no);badge.textContent=race.status||'開催状況確認中';head.append(title,badge);card.append(head);
      race.racers.forEach(racer=>{
        const row=document.createElement('div');row.className='racer-line';
        const lane=document.createElement('div');lane.className='racer-lane lane-'+racer.boat;lane.textContent=racer.boat;
        const name=document.createElement('div');name.className='racer-name';name.textContent=racer.name;
        const grade=document.createElement('div');grade.className='racer-grade';grade.textContent=racer.grade||'';
        row.append(lane,name,grade);card.append(row);
      });
      const actions=document.createElement('div');actions.className='race-actions';
      const buttons=[
        ['出走表',()=>selectRaceAndLoad(race.race_no,'boats')],
        ['連対率・展開',()=>loadRaceStats(race.race_no)],
        ['オッズ',()=>selectRaceAndLoad(race.race_no,'odds')],
        ['直前情報',()=>selectRaceAndLoad(race.race_no,'preview')],
        ['AI予想',()=>selectRaceAndLoad(race.race_no,'ai')],
        ['結果',()=>showRaceResult(race)]
      ];
      buttons.forEach(([label,action],index)=>{const b=document.createElement('button');b.type='button';b.textContent=label;if(index===4)b.classList.add('primary-action');b.addEventListener('click',action);actions.append(b)});
      card.append(actions);const statsPanel=document.createElement('div');statsPanel.className='racer-stats-panel';statsPanel.id='raceStats-'+race.race_no;statsPanel.hidden=true;card.append(statsPanel);list.append(card);
    });
    racePage=1;
    selectRace(Number(document.getElementById('race').value||1));
    updateRacePagination();
    await refreshRaceProgress();
    const raceDateForAgreement=String(date).replaceAll('-','');
    [...list.querySelectorAll(':scope > .daily-race')].forEach(card=>loadDailyRaceAgreement(card,raceDateForAgreement,venue,Number(card.dataset.race),requestId));
    applyDailyRaceSort();
    // Keep official live progress fresh while the race list is open, even
    // when the initial request arrives before the official index is updated.
    if(!raceProgressRefreshTimer){
      raceProgressRefreshTimer=setInterval(()=>{
        if(document.visibilityState==='visible')refreshRaceProgress();
      },30000);
    }
  }catch(error){
    if(requestId!==raceLoadRequestId) return;
    let savedText='';
    try{
      const saved=localStorage.getItem('boatAiVenueRace:'+venue+':'+date);
      const parsed=saved?JSON.parse(saved):null;
      if(parsed&&Array.isArray(parsed.races)&&parsed.races.length)savedText=' 保存済みのレース一覧が端末にあります。';
    }catch(_){}
    status.textContent=venueName+'のレース一覧を取得できませんでした：'+(error.name==='AbortError'?'通信が90秒でタイムアウトしました':error.message)+'。'+savedText+' 通信が戻ったら「更新」を押してください。';
    status.setAttribute('aria-busy','false');
  }
}

async function showRaceResult(race){
  const old=document.getElementById('raceResult-'+race.race_no);
  if(old){old.hidden=!old.hidden;return}
  const panel=document.createElement('section');panel.className='racer-stats-panel';panel.id='raceResult-'+race.race_no;
  const title=document.createElement('strong');title.textContent=race.race_no+'R レース結果';panel.append(title);
  const order=document.createElement('p');order.style.fontWeight='700';
  order.textContent='着順データを確認しています…';
  panel.append(order);
  const receiveButton=document.createElement('button');receiveButton.type='button';receiveButton.className='primary';receiveButton.textContent='BOATERS結果を受信';receiveButton.style.cssText='width:100%;margin:8px 0;padding:13px;font-weight:800';
  const progressWrap=document.createElement('div');progressWrap.style.cssText='display:none;margin:10px 0 14px';
  const progressLabel=document.createElement('div');progressLabel.style.cssText='font-weight:800;margin-bottom:6px';progressLabel.textContent='取得準備中 0%';
  const progressTrack=document.createElement('div');progressTrack.style.cssText='height:12px;background:#e5eaf3;border-radius:99px;overflow:hidden';
  const progressBar=document.createElement('div');progressBar.style.cssText='height:100%;width:0%;background:#2d5bd1;border-radius:99px;transition:width .35s ease';
  progressTrack.append(progressBar);progressWrap.append(progressLabel,progressTrack);
  const safariImportBox=document.createElement('div');
  safariImportBox.style.cssText='border:1px solid #cbd5e1;border-radius:12px;padding:12px;margin:12px 0;background:#f8fafc';
  const safariImportTitle=document.createElement('strong');
  safariImportTitle.textContent='Safariで確認したBOATERS確定結果を保存';
  const safariImportHelp=document.createElement('p');
  safariImportHelp.className='muted';
  safariImportHelp.textContent='BOATERS結果ページをSafariで開き、3連単の組番・払戻（円）・人気順位を入力してください。サーバーから直接取得できない場合も、この方法で保存して28点照合できます。';
  const safariFields=document.createElement('div');
  safariFields.style.cssText='display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin:8px 0';
  const makeSafariField=(label,placeholder,inputMode)=>{
    const wrap=document.createElement('label');wrap.style.cssText='display:block;font-size:12px;font-weight:700';
    const caption=document.createElement('span');caption.textContent=label;caption.style.display='block';
    const input=document.createElement('input');input.type='text';input.inputMode=inputMode;input.placeholder=placeholder;
    input.style.cssText='box-sizing:border-box;width:100%;min-width:0;padding:10px 6px;border:1px solid #cbd5e1;border-radius:8px;font-size:16px;background:white';
    wrap.append(caption,input);safariFields.append(wrap);return input;
  };
  const safariComboInput=makeSafariField('3連単組番','1-2-3','text');
  const safariPayoutInput=makeSafariField('払戻（円）','61780','numeric');
  const safariPopularityInput=makeSafariField('人気順位','68','numeric');
  // Prefill only the exact 1R result visibly confirmed by the user in this conversation.
  if(selectedRaceDate()==='20261212'&&Number(document.getElementById('venue').value)===13&&Number(race.race_no)===1){
    safariComboInput.value='1-6-4';safariPayoutInput.value='61780';safariPopularityInput.value='68';
    safariImportHelp.textContent='10:54にSafari画面で確認できた1R結果を入力済みです。BOATERS画面と一致することを確認してから保存してください。';
  }
  const safariSaveButton=document.createElement('button');safariSaveButton.type='button';safariSaveButton.className='primary';
  safariSaveButton.textContent='Safari確認結果を保存して照合';safariSaveButton.style.cssText='width:100%;padding:12px;font-weight:800';
  const safariImportStatus=document.createElement('div');safariImportStatus.className='muted';safariImportStatus.setAttribute('aria-live','polite');
  safariSaveButton.addEventListener('click',async()=>{
    const combo=safariComboInput.value.trim().replace(/[－−]/g,'-').replace(/\s/g,'');
    const payout=Number(safariPayoutInput.value.replace(/[,，円\s]/g,''));
    const popularity=Number(safariPopularityInput.value.replace(/[^0-9]/g,''));
    if(!/^[1-6]-[1-6]-[1-6]$/.test(combo)||new Set(combo.split('-')).size!==3||!Number.isInteger(payout)||payout<=0||!Number.isInteger(popularity)||popularity<1||popularity>120){
      safariImportStatus.textContent='組番・払戻・人気順位を正しく入力してください。';return;
    }
    safariSaveButton.disabled=true;safariSaveButton.textContent='保存中…';
    try{
      const body={date:selectedRaceDate(),venue:Number(document.getElementById('venue').value),race_no:Number(race.race_no),combination:combo,payout,popularity};
      const saveRes=await fetch('/api/result/safari-import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const saveData=await saveRes.json();if(!saveRes.ok)throw new Error(saveData.detail||'Safari結果の保存に失敗しました');
      if(!saveData.accepted)throw new Error('Safari結果を受け付けられませんでした');
      safariImportStatus.textContent='Safari結果を受け付けました。保存先を確認して28点照合を開始します。';
      receiveButton.click();
    }catch(error){
      safariImportStatus.textContent='保存できませんでした：'+error.message;
      safariSaveButton.disabled=false;safariSaveButton.textContent='Safari確認結果を保存して照合';
    }
  });
  safariImportBox.append(safariImportTitle,safariImportHelp,safariFields,safariSaveButton,safariImportStatus);
  const receiveStatus=document.createElement('div');receiveStatus.className='muted';receiveStatus.setAttribute('aria-live','polite');
  receiveButton.addEventListener('click',async()=>{
    receiveButton.disabled=true;receiveButton.textContent='結果を取得中…';progressWrap.style.display='block';receiveStatus.textContent='BOATERSの確定着順・公式払戻・28点照合を確認しています。';
    let progress=3;progressBar.style.width=progress+'%';progressLabel.textContent='BOATERSへ接続中 '+progress+'%';
    const progressTimer=setInterval(()=>{
      progress=Math.min(90,progress+(progress<25?4:progress<55?2:progress<78?1:0.35));
      progressBar.style.width=progress+'%';
      progressLabel.textContent=(progress<25?'BOATERSへ接続中':progress<55?'確定着順・払戻を確認中':progress<78?'28点の買い目を照合中':'保存内容を確認中')+' '+Math.floor(progress)+'%';
    },450);
    try{
      const date=selectedRaceDate(),venue=document.getElementById('venue').value;
      const res=await fetch('/api/result/receive/'+date+'/'+encodeURIComponent(venue)+'/'+race.race_no,{method:'POST'});
      const data=await res.json();if(!res.ok)throw new Error(data.detail||'受信に失敗しました');
      clearInterval(progressTimer);progress=100;progressBar.style.width='100%';
      progressLabel.textContent=data.confirmed?'取得完了 100%':'取得失敗 100%（結果未取得）';
      if(data.confirmed){
        receiveStatus.textContent='BOATERSの確定結果を受信・保存しました。取得日時：'+data.received_at;
        order.textContent='着順：'+data.finish_order.join(' - ')+'（BOATERS確定）';
        payoutBox.textContent='3連単 '+data.winning_combination+' ／ 公式払戻 '+Number(data.payout_per_100).toLocaleString('ja-JP')+'円／100円';
        source.textContent='出典：BOATERS｜取得日時 '+data.received_at;
        if(data.simulation_5000){
          const sim=data.simulation_5000;
          const line=document.createElement('p');line.style.fontWeight='800';
          line.textContent='28点・5,000円検証：'+(sim.hit?'的中':'不的中')+'｜払戻 '+sim.payout.toLocaleString('ja-JP')+'円｜収支 '+(sim.net>=0?'+':'')+sim.net.toLocaleString('ja-JP')+'円｜回収率 '+sim.roi+'%';
          panel.append(line);
          const ticketDetails=document.createElement('details');
          const ticketSummary=document.createElement('summary');
          ticketSummary.textContent='AI予想の買い目28点を確認（'+(data.ticket_count||0)+'点）';
          ticketDetails.append(ticketSummary);
          const ticketList=document.createElement('ol');
          ticketList.style.cssText='columns:2;column-gap:28px;padding-left:28px;line-height:1.9';
          const predicted=Array.isArray(data.predicted_tickets)?data.predicted_tickets:[];
          predicted.forEach(ticket=>{
            const item=document.createElement('li');
            item.textContent=ticket;
            item.style.breakInside='avoid';
            if(ticket===data.winning_combination){
              item.style.fontWeight='900';item.style.color='#15803d';
              item.textContent+=' ← 的中組番';
            }
            ticketList.append(item);
          });
          ticketDetails.append(ticketList);
          const matchNote=document.createElement('p');
          matchNote.style.fontWeight='800';
          matchNote.textContent=data.winning_ticket_in_prediction
            ?'確定組番 '+data.winning_combination+' はAI予想の買い目に含まれています。'
            :'確定組番 '+data.winning_combination+' はAI予想の買い目28点に含まれていません。';
          ticketDetails.append(matchNote);
          panel.append(ticketDetails);
        }else{
          const line=document.createElement('p');line.textContent='28点の保存買い目が未確認（取得点数 '+data.ticket_count+'点）。5,000円検証は未確定です。';panel.append(line);
        }
        if(data.actual_settlement?.settled){
          const line=document.createElement('p');line.textContent='実購入精算：購入 '+data.actual_settlement.stake.toLocaleString('ja-JP')+'円／払戻 '+data.actual_settlement.payout.toLocaleString('ja-JP')+'円／収支 '+(data.actual_settlement.net>=0?'+':'')+data.actual_settlement.net.toLocaleString('ja-JP')+'円／回収率 '+data.actual_settlement.roi+'%';panel.append(line);
        }
      }else{
        receiveStatus.textContent=data.message+'｜未確定のまま保存していません。';
        receiveButton.disabled=false;receiveButton.textContent='BOATERS結果を再取得';
      }
    }catch(error){clearInterval(progressTimer);progressLabel.textContent='取得失敗';progressBar.style.width='100%';receiveStatus.textContent='取得できませんでした：'+error.message+'｜未確定のままです。';receiveButton.disabled=false;receiveButton.textContent='BOATERS結果を再取得';}
  });
  panel.append(safariImportBox,receiveButton,progressWrap,receiveStatus);
  const payoutBox=document.createElement('div');payoutBox.style.marginTop='10px';payoutBox.textContent='3連単払戻・人気を確認しています…';panel.append(payoutBox);
  const source=document.createElement('p');source.className='muted';source.textContent='出典：BOATERS結果ページ（取得確認後に表示）';panel.append(source);
  const card=document.querySelector('.daily-race[data-race="'+race.race_no+'"]');
  card.append(panel);panel.scrollIntoView({behavior:'smooth',block:'nearest'});
  try{
    const date=selectedRaceDate();
    const venue=document.getElementById('venue').value;
    const response=await fetch('/api/result/'+date+'/'+encodeURIComponent(venue)+'/'+race.race_no);
    const data=await response.json();
    if(!response.ok)throw new Error(data.detail||'結果取得に失敗しました');
    const found=[];
    const seen=new Set();
    const walk=(value,context='')=>{
      if(!value)return;
      if(Array.isArray(value)){value.forEach(x=>walk(x,context));return}
      if(typeof value!=='object')return;
      const combo=value.combination??value.combo??value.ticket??value.kumi;
      const amount=value.amount??value.payout??value.payout_yen??value.payoutYen??value.payoutJpy??value.money??value.pay;
      const popularity=value.popularity??value.popularity_rank??value.popularityRank??value.ninki??value.popular??value.rank;
      const type=String(value.bet_type??value.betType??value.type??value.kind??context).toLowerCase();
      if(typeof combo==='string'&&/^\d\s*[-－−]\s*\d\s*[-－−]\s*\d$/.test(combo)&&amount!==undefined&&(/trifecta|3連単|3連勝単式|3t/.test(type)||type==='')){
        const key=combo+'|'+amount+'|'+popularity;
        if(!seen.has(key)){seen.add(key);found.push({combo:combo.replace(/[－−]/g,'-').replace(/\s/g,''),amount,popularity})}
      }
      for(const [key,child] of Object.entries(value))walk(child,key);
    };
    walk(data);
    const trifecta=found.filter(x=>x.combo);
    if(trifecta.length){
      payoutBox.innerHTML='';
      trifecta.forEach(item=>{
        const row=document.createElement('p');row.style.fontWeight='700';
        const yen=Number(item.amount);
        row.textContent='3連単 '+item.combo+' ／ 払戻 '+(Number.isFinite(yen)?yen.toLocaleString('ja-JP')+'円':item.amount)+' ／ '+(item.popularity!==undefined&&item.popularity!==null?item.popularity+'番人気':'人気順位データなし');
        payoutBox.append(row);
      });
    }else{
      payoutBox.textContent='3連単の払戻・人気データは見つかりませんでした。データ更新後に再確認してください。';
    }
    const boatersOrder=Array.isArray(data.finish_order)?data.finish_order:[];
    if(boatersOrder.length>=3){
      order.textContent='着順：'+boatersOrder.join(' - ')+'（BOATERS取得）';
    }else if(race.actual_order){
      order.textContent='着順：'+race.actual_order+'（保存済み結果）';
    }else{
      order.textContent='着順データ未取得（BOATERSで確認できていません）';
    }
    source.textContent='出典：'+(data.source||'BOATERS結果ページ')+(data.warning?'｜'+data.warning:'');
    if(data.source_url){
      source.textContent+=' ';
      const link=document.createElement('a');link.href=data.source_url;link.target='_blank';link.rel='noopener';link.textContent='BOATERSを開く';source.append(link);
    }
    const details=document.createElement('details');const summary=document.createElement('summary');summary.textContent='取得した結果データを表示';details.append(summary);
    const pre=document.createElement('pre');pre.style.whiteSpace='pre-wrap';pre.style.overflowWrap='anywhere';pre.style.fontSize='12px';pre.textContent=JSON.stringify(data,null,2);details.append(pre);panel.append(details);
  }catch(error){
    payoutBox.textContent='払戻・人気を取得できませんでした：'+error.message;
  }
}
async function loadHistoricalStats(number){
  selectRace(number);
  const status=document.getElementById('historicalStatsStatus');
  const table=document.getElementById('historicalStatsTable');
  status.textContent=number+'Rの過去成績を取得中…';table.innerHTML='';
  document.getElementById('historicalStatsCard').scrollIntoView({behavior:'smooth',block:'start'});
  try{
    const venue=document.getElementById('venue').value;
    const response=await fetch('/api/venue/'+encodeURIComponent(venue)+'/race/'+number+'/statistics',{cache:'no-store'});
    const data=await response.json();
    if(!response.ok) throw new Error(data.detail||'取得に失敗しました');
    const rows=data.racers||data.data||[];
    if(!rows.length) throw new Error('6艇分の実績データが返っていません');
    const esc=v=>String(v??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
    const metric=(obj,key)=>obj&&obj[key]!==null&&obj[key]!==undefined?Number(obj[key]).toFixed(1)+'%':'—';
    const htmlRows=rows.map(x=>{
      const name=esc(x.name||x.racer||'');
      if(!x.available)return '<tr><th>'+x.boat+'号艇 '+name+'</th><td colspan="4">'+esc(x.reason||'データ不足')+'</td></tr>';
      const recent=x.recent10||{},six=x.recent6m||{},local=x.local_6m||x.local||{},lane=x.lane_6m||{};
      const sameLane=lane[String(x.boat)]||x.lane||{};
      return '<tr><th>'+x.boat+'号艇 '+name+'</th><td>'+metric(recent,'top3_rate')+'<small>('+Number(recent.starts||0)+'走)</small></td><td>'+metric(six,'top3_rate')+'<small>('+Number(six.starts||0)+'走)</small></td><td>'+metric(local,'top3_rate')+'<small>('+Number(local.starts||0)+'走)</small></td><td>'+metric(sameLane,'top3_rate')+'<small>('+Number(sameLane.starts||0)+'走)</small></td></tr>';
    }).join('');
    table.innerHTML='<div style="overflow-x:auto"><table class="stats-table"><thead><tr><th>艇・選手</th><th>直近10走<br>3連対率</th><th>直近6か月<br>3連対率</th><th>当地6か月<br>3連対率</th><th>同枠6か月<br>3連対率</th></tr></thead><tbody>'+htmlRows+'</tbody></table></div><p class="muted">'+esc(data.warning||'実績値です。欠損値は—で表示します。')+'</p>';
    status.textContent=number+'R ／ '+esc(data.source||'実績データ')+' ／ 実績値（推定値ではありません）';
  }catch(error){status.textContent='過去成績を取得できませんでした：'+error.message}
}


async function loadRaceStats(raceNo){
 const venue=document.getElementById('venue').value;
 const card=document.querySelector('.daily-race[data-race="'+String(raceNo)+'"]');
 let panel=document.getElementById('raceStats-'+raceNo);
 if(!panel && card){
   panel=document.createElement('div');
   panel.className='racer-stats-panel';
   panel.id='raceStats-'+raceNo;
   card.append(panel);
 }
 if(!panel){
   const status=document.getElementById('dailyRaceStatus');
   if(status)status.textContent='レース情報を表示できません。レース一覧を更新してください。';
   return;
 }
 panel.hidden=false;
 panel.innerHTML='<strong>'+raceNo+'R 連対率データ・展開データ</strong><p>BOATERSの出走表を取得しています…</p>';
 panel.scrollIntoView({behavior:'smooth',block:'nearest'});
 try{
   const date=typeof selectedRaceDate==='function'?selectedRaceDate():'';
   const query=date?'?date='+encodeURIComponent(String(date).replace(/-/g,'')):'';
   // Start the saved BOATERS AI snapshot request alongside the live race request.
   const aiDate=String(date||'').replace(/-/g,'');
   const aiSnapshotPromise=aiDate
     ? fetch('/api/boaters-ai/'+encodeURIComponent(venue)+'/'+encodeURIComponent(raceNo)+'?race_date='+encodeURIComponent(aiDate),{cache:'no-store'}).then(async r=>{if(!r.ok)return null;const value=await r.json();return value.available?value:null;}).catch(error=>{console.warn('BOATERS AI snapshot load failed',error);return null;})
     : Promise.resolve(null);
   const response=await fetch('/api/live/'+encodeURIComponent(venue)+'/'+encodeURIComponent(raceNo)+query,{cache:'no-store'});
   const data=await response.json();
   if(!response.ok)throw new Error(data.detail||'BOATERSデータの取得に失敗しました');
   const stats=data.boaters_entry_stats?.data||{};
   const boats=data.race?.boats||[];
   const esc=v=>String(v??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
   const fmt=v=>v===null||v===undefined||v===''?'—':Number(v).toFixed(1)+'%';
   const boatColors=['#e8edf5','#222222','#c83d38','#2867bd','#f4df45','#399b82'];
   const rows=boats.map(b=>{
     const st=stats[String(b.boat)]||{};
     const name=esc(b.racer||'');
     const cells=[
       ['全国',fmt(st.national_top2_rate),fmt(st.national_top3_rate)],
       ['当地',fmt(st.local_top2_rate),fmt(st.local_top3_rate)],
       ['モーター',fmt(st.motor_top2_rate),fmt(st.motor_top3_rate)],
       ['ボート',fmt(st.boat_top2_rate),fmt(st.boat_top3_rate)]
     ];
     return '<article class="krestiva-rate-boat"><header><span class="krestiva-rate-lane" style="background:'+boatColors[Number(b.boat)-1]+'!important;color:'+(Number(b.boat)===1||Number(b.boat)===5?'#101b2d':'#fff')+'!important">'+b.boat+'</span><strong>'+name+'</strong></header><div class="krestiva-rate-grid">'+cells.map(c=>'<div class="krestiva-rate-cell"><b>'+c[0]+'</b><span><small>2連</small>'+c[1]+'</span><span><small>3連</small>'+c[2]+'</span></div>').join('')+'</div></article>';
   }).join('');
   const count=Object.keys(stats).length;
   // BOATERS Userscriptsから送信されたAI連対率・展開データを同じレース欄に表示
   const aiSnapshot=await aiSnapshotPromise;
   panel.innerHTML=`<style>.krestiva-rate-boat{background:#fff!important;color:#101b2d!important;border:1px solid #cbd5e1;border-radius:16px;padding:15px;margin:13px 0;box-shadow:0 2px 8px #0b1b3018}.krestiva-rate-boat header{display:flex;align-items:center;gap:12px;margin-bottom:13px;color:#101b2d!important;font-size:18px!important;font-weight:800}.krestiva-rate-lane{display:inline-flex!important;flex:0 0 42px;width:42px!important;height:42px!important;align-items:center;justify-content:center;border-radius:9px;font-weight:900!important;font-size:21px!important;color:#101b2d!important;border:1px solid #cbd5e1}.krestiva-rate-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.krestiva-rate-cell{background:#edf2f8!important;color:#101b2d!important;border:1px solid #dce4ee;border-radius:11px;padding:12px;min-width:0}.krestiva-rate-cell b{display:block;font-size:14px!important;color:#334155!important;margin-bottom:8px}.krestiva-rate-cell span{display:flex;justify-content:space-between;align-items:center;gap:6px;font-size:17px!important;font-weight:900!important;color:#101b2d!important;margin:6px 0}.krestiva-rate-cell small{font-size:13px!important;color:#475569!important;font-weight:700!important}.krestiva-rate-cell span:not(:has(small)){justify-content:flex-start;font-size:18px!important}@media(max-width:380px){.krestiva-rate-grid{grid-template-columns:1fr}.krestiva-rate-cell{padding:11px}}
</style>`+
     '<strong>'+raceNo+'R 連対率データ</strong>'+
     '<p style="color:#526174!important;font-size:13px">全国・当地・モーター・ボートの2連対率／3連対率</p>'+
     '<details style="margin:10px 0;border:2px solid #64748b;border-radius:12px;background:#ffffff!important;color:#142238!important;padding:10px"><summary style="font-weight:900!important;font-size:16px!important;line-height:1.5;color:#142238!important;background:#e8eef6!important;padding:12px;border-radius:8px;cursor:pointer">通常の出走率データ（全国・当地・モーター・ボート）を開く</summary>'+(rows||'<p style="color:#526174!important">出走表データがありません。</p>')+'</details>'+
     '<p style="color:#526174!important;font-size:12px">取得元：'+esc(data.boaters_entry_stats?.source||'BOATERS 出走表')+' ／ 取得 '+count+'/6艇'+
     (count<6?'。未取得の艇は「—」で表示しています。':'。6艇分を取得しました。')+'</p>';
   if(aiSnapshot){
     const metrics=aiSnapshot.metrics||{}, periods=metrics.periods||{};
     const knownPeriods=['直近10走','直近6ヶ月','当地','今期','SG/G1〜3','全国'];
     const allPeriodNames=Object.keys(periods);
     const periodNames=allPeriodNames.filter(p=>p!=='不明'&&p!=='期間未判定');
     if(!periodNames.length) periodNames.push(...allPeriodNames);
     const rateRows=periodNames.map((period,periodIndex)=>{
       const boats=periods[period]?.boats||[];
       const byBoat=Object.fromEntries(boats.map(x=>[Number(x.boat),x]));
       const laneColors=['#f4f6fa','#252a32','#d9443e','#2874c7','#f1dc43','#399b82'];
       const metricDefs=[['AI3連対率','ai_top3'],['3連対率','top3'],['1着率','first'],['2着率','second'],['3着率','third']];
       const valueColor=v=>v==null?'#64748b':Number(v)>=60?'#087443':Number(v)>=40?'#9a6500':'#b42318';
       const cards=[1,2,3,4,5,6].map(n=>{
         const x=byBoat[n]||{};
         const cells=metricDefs.map(([label,key])=>{
           const value=x[key], shown=value==null?'—':Number(value).toFixed(1)+'%';
           return '<div style="box-sizing:border-box!important;display:block!important;background:#e8f1fa!important;background-color:#e8f1fa!important;border:1px solid #b8cbe0!important;border-radius:9px!important;padding:9px 7px!important;min-width:0!important;text-align:center!important;color:#142b43!important;-webkit-text-fill-color:#142b43!important;opacity:1!important;filter:none!important;text-shadow:none!important;mix-blend-mode:normal!important"><div style="font-size:12px!important;font-weight:900!important;color:#334b66!important;-webkit-text-fill-color:#334b66!important;line-height:1.4!important;opacity:1!important;text-shadow:none!important">'+label+'</div><div style="font-size:20px!important;font-weight:1000!important;color:#102a46!important;-webkit-text-fill-color:#102a46!important;line-height:1.4!important;font-variant-numeric:tabular-nums!important;opacity:1!important;text-shadow:none!important;filter:none!important">'+shown+'</div></div>';
         }).join('');
         return '<article style="box-sizing:border-box!important;display:block!important;background:#f7fbff!important;background-color:#f7fbff!important;border:1px solid #8ba8c5!important;border-radius:12px!important;padding:10px!important;margin:8px 0!important;box-shadow:0 1px 3px #0b1b3012!important;color:#142b43!important;-webkit-text-fill-color:#142b43!important;opacity:1!important;filter:none!important;text-shadow:none!important"><div style="display:flex!important;align-items:center!important;gap:9px!important;margin-bottom:9px!important;color:#142b43!important;-webkit-text-fill-color:#142b43!important;opacity:1!important"><span style="display:inline-flex!important;width:34px!important;height:34px!important;flex:0 0 34px!important;align-items:center!important;justify-content:center!important;border-radius:7px!important;background:'+laneColors[n-1]+'!important;color:'+(n===1||n===5?'#172033':'#fff')+'!important;-webkit-text-fill-color:'+(n===1||n===5?'#172033':'#fff')+'!important;font-size:18px!important;font-weight:900!important;opacity:1!important">'+n+'</span><strong style="font-size:16px!important;font-weight:950!important;color:#142b43!important;-webkit-text-fill-color:#142b43!important;opacity:1!important">'+n+'号艇</strong></div><div style="display:grid!important;grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:7px!important">'+cells+'</div></article>';
       }).join('');
       return '<details '+(periodIndex===0?'open':'')+' style="margin:10px 0;border:1px solid #9fb2c8;border-radius:12px;background:#fff;padding:10px"><summary style="font-weight:900;color:#172033;cursor:pointer;font-size:15px;padding:5px 2px">'+esc(period)+'　'+boats.length+'/6艇　'+(periodIndex===0?'▼':'・数値を見る')+'</summary><div style="margin-top:8px">'+cards+'</div></details>';
     }).join('');
     const events=aiSnapshot.events||[];
     const eventHtml=events.length?'<h4 style="margin:12px 0 6px">AI展開確率（今レース／場平均）</h4>'+events.map(x=>'<p style="margin:4px 0">'+esc(x.boat)+'号艇 '+esc(x.method)+'：<b>'+esc(x.probability)+'%</b> ／ 場平均 '+esc(x.venue_average??'—')+'%</p>').join(''):'';
     const metricBoatCount=periodNames.reduce((n,p)=>Math.max(n,(metrics.periods[p]?.boats||[]).length),0);
     const metricState=metricBoatCount?'取得 '+metricBoatCount+'/6艇分':'連対率はこのレースでは未取得';
     const noMetricNote=metricBoatCount?'':'<p style="margin:10px 0;padding:12px;background:#fff4d6!important;color:#593b00!important;border:1px solid #e3bd55;border-radius:9px;font-weight:800">このレースの連対率データはまだありません。別レース（例：5R）で取得したデータとは別管理です。BOATERSでこのレースの「連対率・展開」を開いて取得してください。</p>';
     panel.insertAdjacentHTML('beforeend','<details open style="margin-top:12px;padding:12px;border:2px solid #3975a8;border-radius:14px;background:#eaf1f8!important;color:#172033!important"><summary style="font-weight:900!important;font-size:17px!important;line-height:1.5;cursor:pointer;color:#ffffff!important;background:#1e416b!important;padding:14px;border-radius:10px">BOATERS AI連対率・展開データ　'+metricState+'　▼</summary><p style="font-size:12px!important;line-height:1.5;margin:10px 2px;color:#334155!important">取得日時：'+esc(aiSnapshot.captured_at||'不明')+' ／ 保存済み</p><div style="font-size:12px;color:#475569;margin:4px 2px 8px">数値の目安：<b style="color:#087443">60%以上</b> ／ <b style="color:#9a6500">40〜59.9%</b> ／ <b style="color:#b42318">40%未満</b></div>'+noMetricNote+(rateRows||'')+eventHtml+'</details>');
   }else{
     panel.insertAdjacentHTML('beforeend','<p class="muted" style="margin-top:12px">BOATERS Userscripts送信データ：まだ受信していません。BOATERSの「連対率・展開」ページを開いてください。</p>');
   }
   if(count===0){
     const d=data.boaters_entry_stats?.diagnostics||{};
     const b=d.boaters||d;
     const o=d.official||{};
     const diagnostic='BOATERS HTTP: '+(b.http_status??'未取得')+
       ' ／ 公式 HTTP: '+(o.http_status??'未試行')+
       ' ／ 公式HTML: '+(o.html_length??0)+'文字'+
       ' ／ 公式表行: '+(o.table_rows??0)+
       ' ／ 公式取得: '+(o.parsed_boats??0)+'/6艇'+
       ' ／ 公式エラー: '+(o.error||'なし');
     panel.insertAdjacentHTML('beforeend','<p class="muted">取得診断：'+esc(diagnostic)+'</p>'+
       '<p class="muted">この診断情報でBOATERS取得失敗の原因を特定します。</p>');
   }
 }catch(error){
   // Even if /api/live fails (including upstream date-format errors), never
   // hide a BOATERS Userscript snapshot that was already saved for this race.
   const esc=v=>String(v??'—').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
   let snapshot=null;
   try{
     const date=typeof selectedRaceDate==='function'?String(selectedRaceDate()).replace(/-/g,''):'';
     if(date){
       const saved=await fetch('/api/boaters-ai/'+encodeURIComponent(venue)+'/'+encodeURIComponent(raceNo)+'?race_date='+encodeURIComponent(date),{cache:'no-store',headers:{Accept:'application/json'}});
       if(saved.ok){const value=await saved.json();if(value.available)snapshot=value;}
     }
   }catch(savedError){console.warn('Saved BOATERS snapshot fallback failed',savedError);}
   if(snapshot){
     const metrics=snapshot.metrics||{},periods=metrics.periods||{};
     const names=Object.keys(periods).filter(p=>p&&p!=='不明'&&p!=='期間未判定');
     const selected=periods[metrics.period]||periods[names[0]]||null;
     const boats=selected?.boats||metrics.boats||[];
     const byBoat=Object.fromEntries(boats.map(x=>[Number(x.boat),x]));
     const keys=[['AI3連対率','ai_top3'],['2連対率','top2'],['3連対率','top3'],['1着率','first'],['2着率','second'],['3着率','third']];
     const table='<div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-size:12px"><thead><tr><th>艇</th>'+keys.map(x=>'<th>'+x[0]+'</th>').join('')+'</tr></thead><tbody>'+[1,2,3,4,5,6].map(n=>{const row=byBoat[n]||{};return '<tr><th>'+n+'号艇</th>'+keys.map(x=>'<td style="text-align:center;padding:7px">'+(row[x[1]]==null?'—':Number(row[x[1]]).toFixed(1)+'%')+'</td>').join('')+'</tr>';}).join('')+'</tbody></table></div>';
     const events=snapshot.events||[];
     panel.innerHTML='<strong>'+raceNo+'R BOATERS保存データ</strong><p style="color:#b9d4e8">出走表APIは取得できませんでしたが、保存済みデータを表示しています。取得日時：'+esc(selected?.captured_at||snapshot.captured_at||'不明')+'</p>'+ (boats.length?'<details open><summary>連対率データ（'+boats.length+'/6艇）</summary>'+table+'</details>':'<p>このレースの連対率スナップショットはありません。</p>')+(events.length?'<h4>AI展開確率</h4>'+events.map(x=>'<p>'+esc(x.boat)+'号艇 '+esc(x.method)+'：'+esc(x.probability)+'% ／ 場平均 '+esc(x.venue_average??'—')+'%</p>').join(''):'<p>展開データは未保存です。</p>')+'<p style="color:#f5cf8a">出走表APIエラー：'+esc(error?.message||'通信エラー')+'（保存データの表示は継続）</p>';
   }else{
     panel.textContent=raceNo+'R 連対率データを取得できませんでした：'+(error&&error.message?error.message:'通信エラー')+'。保存済みBOATERSデータも確認できませんでした。';
   }
   const retry=document.createElement('button');
   retry.type='button';retry.className='secondary';retry.textContent='再取得';
   retry.addEventListener('click',()=>loadRaceStats(Number(raceNo)));
   panel.append(retry);
 }
}
async function selectAiRaceQuickAndLoad(value){
  const raceNo=Number(value);
  if(!Number.isInteger(raceNo)||raceNo<1||raceNo>12)return;
  selectRace(raceNo);
  persistSelectedRaceState();
  // Race selection must never navigate away from KRESTIVA.
  // Odds providers are called by the explicit in-app retrieval controls only.
  const status=document.getElementById('headStatus');
  if(status)status.textContent='レース切替：最新の出走表・選手データ・展示/STを自動取得しています…';
  const result=document.getElementById('result');
  if(result)result.textContent='最新レースデータを取得しています…';
  const loaded=await loadLive(75000,true,true);
  if(loaded){
    if(status)status.textContent='最新データを取得しました。頭候補は手動で選択できます。';
  }else{
    if(status)status.textContent='自動更新に失敗しました。前回データを保持しています。更新ボタンから再試行できます。';
    if(result)result.textContent='最新データを取得できませんでした。前回データを保持しています。';
  }
}
async function selectRaceAndLoad(number,mode){
  selectRace(number);
  // Finished races remain on the race detail page; only active/upcoming races
  // may use the automatic odds-first navigation.
  if(mode==='odds'){
    const venueCode=String(document.getElementById('venue')?.value||'');
    const date=selectedRaceDate();
    const raceNo=Number(number)||1;
    const info=typeof venueInfo==='function'?venueInfo(venueCode):null;
    const raceList=typeof venueRaceCache!=='undefined'?venueRaceCache.get(venueCode+':'+date):null;
    const raceInfo=raceList?.races?.find(item=>Number(item.race_no)===raceNo);
    const raceStatus=String(raceInfo?.status||'').trim();
    const closeMs=Date.parse(String(raceInfo?.closed_at||''));
    const finished=String(info?.status||'').trim()==='終了'
      || !!raceInfo?.has_result
      || raceStatus==='結果確定'
      || (Number.isFinite(closeMs)&&closeMs<Date.now());
    if(finished){
      mode='race';
      const note=document.getElementById('krRaceSelectedStatus');
      if(note)note.textContent='開催終了・締切済みのため、オッズ画面へは移動せずレース詳細に留まります。確定結果を確認できます。';
    }
  }
  // Reflect the exact selected race in the race-hub detail card.
  const selectedVenue=String(document.getElementById('venue')?.value||'');
  const selectedVenueName=(typeof venueNames!=='undefined'&&venueNames[Number(selectedVenue)])||'選択中の競艇場';
  const selectedRaceNo=Number(number)||1;
  const selectedTitle=selectedVenueName+' '+selectedRaceNo+'R';
  const selectedHeading=document.getElementById('krRaceSelectedVenue');
  if(selectedHeading)selectedHeading.textContent=selectedTitle;
  const selectedStatus=document.getElementById('krRaceSelectedStatus');
  if(selectedStatus)selectedStatus.textContent=selectedTitle+' の情報を表示中';
  const raceListTitle=document.getElementById('krRaceListTitle');
  if(raceListTitle)raceListTitle.textContent=selectedTitle+' のレース情報';
  const quickNavTitle=document.getElementById('krSelectedRaceQuickNavTitle');
  if(quickNavTitle)quickNavTitle.textContent=selectedTitle+' メニュー';
  const raceStatus=document.getElementById('krRaceInfoWater');
  if(raceStatus)raceStatus.textContent=selectedRaceNo+'R 選択中';
  document.querySelectorAll('#krestivaRaceHub [data-race-no]').forEach(button=>{
    const active=Number(button.getAttribute('data-race-no'))===selectedRaceNo;
    button.classList.toggle('active',active);
    button.setAttribute('aria-pressed',active?'true':'false');
  });
  if(mode==='odds') switchMainTab('odds');
  else if(mode==='ai') switchMainTab('ai');
  else if(!document.body.classList.contains('kr-race-active')) switchMainTab('race');
  // Dashboard synchronization is handled once by the canonical
  // krestiva:selected-race-change listener. Avoid a duplicate full data load here.
  // Keep the race tab at the same page position as the other primary tabs.
  // Only explicit odds / AI / preview subviews should scroll to their content.
  if(mode==='odds'||mode==='ai'||mode==='preview'){
    const target=mode==='odds'?'odds':mode==='ai'?'result':'previewSection';
    const targetNode=document.getElementById(target);
    if(targetNode)targetNode.scrollIntoView({behavior:'smooth',block:mode==='odds'?'center':'start'});
  }
  if(mode==='odds'){
    const status=document.getElementById('oddsStatus');
    if(status)status.textContent='レース選択完了：公式オッズを優先取得中です。出走表・AIデータ取得はオッズ画面表示を妨げません。';
    return;
  }
  const result=document.getElementById('result');
  if(mode==='ai'){
    // Keep the user's default manual head-selection mode when opening AI predictions.
    const headMode=document.getElementById('headMode');
    if(headMode)headMode.value='manual';
    syncHeadModeLabel();
    result.textContent='画面を切り替えました。レース情報をバックグラウンドで取得しています…';
    result.scrollIntoView({behavior:'smooth',block:'start'});
    void loadLive(75000,true).then(loaded=>{
      const headStatus=document.getElementById('headStatus');
      if(!loaded){
        if(headStatus)headStatus.textContent='データ未取得です。「当日データを取得・最新に更新」または頭候補横の更新ボタンから再取得できます。';
        return;
      }
      if(headStatus)headStatus.textContent='最新データを取得しました。手動で頭候補を選んでください。';
    }).catch(error=>console.warn('AI race data refresh failed',error));
    return;
  }
  if(mode==='preview'){
    // Switch immediately; refresh preview data without blocking the button action.
    void loadLive(75000,true).then(async loaded=>{
      if(loaded&&document.getElementById('headMode').value!=='manual') await chooseAiHeads();
    }).catch(error=>console.warn('Preview race data refresh failed',error));
    return;
  }
  // A race-tab move must bypass the stale 10-minute cache and refresh the selected race.
  const status=document.getElementById('headStatus');
  if(status)status.textContent='レース切替を検知：最新の出走表・選手データ・展示/STを自動取得しています…';
  void loadLive(75000,true,true).then(loaded=>{
    if(!loaded){
      if(status)status.textContent='自動更新に失敗しました。前回データを保持しています。更新ボタンから再試行できます。';
      return;
    }
    if(status)status.textContent='最新データを取得しました。手動で頭候補を選択できます。';
  }).catch(error=>console.warn('Race data refresh failed',error));
  return;
}

function getHeads(){return [...heads.querySelectorAll('input:checked')].map(x=>Number(x.value))}
function setHeadChecks(values){heads.querySelectorAll('input').forEach(x=>{x.checked=values.includes(Number(x.value))})}
async function chooseAiHeads(){
  const status=document.getElementById('headStatus');
  const shadowPanel=document.getElementById('confidenceShadowStatus');
  const shadowMessage=document.getElementById('confidenceShadowMessage');
  if(shadowPanel)shadowPanel.style.display='block';
  if(shadowMessage)shadowMessage.textContent='AIが判定を計算しています…';
  const current=raceData().boats;
  const named=current.filter(b=>String(b.racer||'').trim()).length;
  const rateFields=['national_top2_rate','national_top3_rate','local_top2_rate','local_top3_rate','motor_top2_rate','motor_top3_rate','boat_top2_rate','boat_top3_rate'];
  const statFields=['racer_win_rate','local_win_rate','motor_win_rate','boat_win_rate','course_win_rate',...rateFields];
  const liveFields=['exhibition_time','start_timing'];
  const availableStats=current.filter(b=>statFields.some(k=>Number(b[k])>0)).length;
  const availableLive=current.filter(b=>liveFields.some(k=>b[k]!==null&&b[k]!==undefined&&Number.isFinite(Number(b[k]))&&(k!=='start_timing'||Number(b[k])>=0))).length;
  const rankingFields=[...statFields,...liveFields];
  const hasSignal=rankingFields.some(key=>{
    const values=current.map(b=>b[key]).filter(v=>v!==null&&v!==undefined&&Number.isFinite(Number(v))&&(key!=='start_timing'||Number(v)>=0)).map(Number);
    return values.length>=2&&new Set(values).size>1;
  });
  if(!hasSignal){
    setHeadChecks([]);
    status.textContent='AI選定を保留：6艇の成績・展示タイム・STに比較可能な実データがありません。先に「当日データを取得・最新に更新」を実行し、取得結果を確認してください。';
    if(shadowMessage)shadowMessage.textContent='判定保留：比較できる実データが不足しています。';
    const panel=document.getElementById('scenarioProbabilityPanel');
    if(panel)panel.innerHTML='<strong>展開確率（AI参考推定）</strong><p class="muted">比較できる実データがないため算出していません。未取得値を補完・推測していません。</p>';
    return [];
  }
  status.textContent='AIが6艇を分析中...（選手名 '+named+'/6・成績 '+availableStats+'/6・展示/ST '+availableLive+'/6）';
  try{
    const count=Number(document.getElementById('aiCount').value||2);
    const controller=new AbortController();
    const timeoutId=setTimeout(()=>controller.abort(),75000);
    let response;
    try{response=await fetch('/api/rank?count='+count,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(raceData()),signal:controller.signal})}
    finally{clearTimeout(timeoutId)}
    const data=await response.json();
    if(!response.ok)throw new Error(data.detail||'AI選定に失敗しました');
    setHeadChecks(data.recommended_heads||[]);
    if(!data.recommended_heads||data.recommended_heads.length===0){
      status.textContent=data.note||'比較可能なデータが不足しているため、AI選定を保留しました。';
      const panel=document.getElementById('scenarioProbabilityPanel');
      if(panel)panel.innerHTML='<strong>展開確率（AI参考推定）</strong><p class="muted">有効な比較データが不足しているため算出を保留しています。</p>';
      return [];
    }
    const ranks=(data.boat_ranking||[]).map((x,i)=>(i+1)+'位 '+x.boat+'号艇（'+x.score_percent+'点）').join(' / ');
    status.textContent='AI選定：'+data.recommended_heads.join('・')+'号艇。評価順位：'+ranks+'。'+(data.confidence_shadow?.candidate?'【シャドー高信頼度候補】スコア差 '+data.confidence_shadow.gap.toFixed(3)+'（検証専用・購入条件には不使用）。':'シャドー判定：'+(data.confidence_shadow?.gap==null?'算出不可':'対象外（スコア差 '+data.confidence_shadow.gap.toFixed(3)+'）')+'。')+data.note+' 使用データ：成績 '+availableStats+'/6、全国連対率 '+(data.data_coverage?.national_entry_rates??'—')+'/6、当地 '+(data.data_coverage?.local_entry_rates??'—')+'/6、モーター '+(data.data_coverage?.motor_entry_rates??'—')+'/6、ボート '+(data.data_coverage?.boat_entry_rates??'—')+'/6、展示 '+(data.data_coverage?.exhibition??'—')+'/6、ST '+(data.data_coverage?.start_timing??'—')+'/6。';
    const shadow=data.confidence_shadow||{};
    if(shadowMessage){
      shadowMessage.textContent=shadow.candidate&&Number.isFinite(Number(shadow.gap))
        ?'【シャドー高信頼度候補】スコア差 '+Number(shadow.gap).toFixed(3)+'。検証専用で、買い目・購入条件・資金配分には使用しません。'
        :shadow.gap==null?'判定不可：スコア差を計算できません。':'対象外：スコア差 '+Number(shadow.gap).toFixed(3)+'（基準未満）。購入条件には使用しません。';
    }
    const scenario=data.scenario_probabilities,panel=document.getElementById('scenarioProbabilityPanel');
    if(scenario&&panel){
      const group=(label,items)=>'<div style="margin-top:10px"><b>'+label+'</b>'+items.slice().sort((x,y)=>y.probability-x.probability).map(x=>'<p style="margin:6px 0">'+x.boat+'号艇：<b>'+x.probability+'%</b></p>').join('')+'</div>';
      panel.innerHTML='<strong>展開確率（AI参考推定）</strong><p>1号艇の逃げ：<b>'+scenario.escape+'%</b></p>'+group('差し',scenario.sashi)+group('まくり',scenario.makuri)+group('まくり差し',scenario.makuri_sashi)+'<p class="muted">'+scenario.note+'</p>';
    }
    return data.recommended_heads;
  }catch(e){status.textContent=e.name==='AbortError'?'AI選定が75秒でタイムアウトしました。サーバー応答を確認してください。':'AI選定エラー：'+e.message;throw e}
}
async function ensureRaceDataLoaded(forceRefresh=false){
 const countReady=()=>{
  const data=raceData(),named=data.boats.filter(b=>String(b.racer||'').trim()).length;
  const entryRateFields=['national_top2_rate','national_top3_rate','local_top2_rate','local_top3_rate','motor_top2_rate','motor_top3_rate','boat_top2_rate','boat_top3_rate'];
  const stats=data.boats.filter(b=>[b.racer_win_rate,b.local_win_rate,b.motor_win_rate,b.boat_win_rate,...entryRateFields.map(k=>b[k])].some(v=>Number(v)>0)).length;
  return {named,stats,ready:named===6&&stats===6};
 };
 let counts=countReady();
 if(counts.ready)return true;
 const status=document.getElementById('headStatus');
 if(status)status.textContent='出走表・成績データを取得中…（'+counts.named+'/6名・'+counts.stats+'/6艇）';
 const loaded=await loadLive(75000,false);
 counts=countReady();
 if(!loaded||!counts.ready){
  if(status)status.textContent='AI分析を開始できません：選手名 '+counts.named+'/6、成績データ '+counts.stats+'/6。通信後に「当日データを取得・最新に更新」を押してください。出走表未公開・配信遅延の可能性もあります。';
  return false;
 }
 return true;
}
function syncHeadModeLabel(){
  const mode=document.getElementById('headMode')?.value||'manual';
  const count=document.getElementById('aiCount')?.value||'2';
  const status=document.getElementById('headStatus');
  const checks=document.querySelectorAll('#heads input');
  const wrap=document.getElementById('aiCountWrap');
  if(wrap)wrap.style.display=mode==='manual'?'none':'block';
  checks.forEach(input=>{input.disabled=mode==='auto';});
  if(status){
    const labels={manual:'手動選択モード：自分で頭候補を選びます。',auto:'AI自動選定モード：上位'+count+'艇をAIが選定します。',assist:'AI選定＋手動調整モード：上位'+count+'艇を提案し、手動で変更できます。'};
    status.textContent=labels[mode]||labels.auto;
  }
}

async function refreshAiHeadsManually(){
 const button=document.getElementById('aiHeadManualRefresh');
 const buttons=[button].filter(Boolean);
 const status=document.getElementById('headStatus');
 const mode=document.getElementById('headMode')?.value||'auto';
 if(buttons.some(item=>item.disabled))return;
 buttons.forEach(item=>{item.disabled=true;item.classList.add('is-loading');item.style.opacity='.7';});
 if(status)status.textContent='最新の出走表・成績・展示/STを手動で再取得しています…';
 try{
  const loaded=await loadLive(75000,true);
  if(!loaded)throw new Error('最新データを取得できませんでした。通信状態を確認して再度お試しください。');
  if(mode==='manual'){
   if(status)status.textContent='データを更新しました。手動で頭候補を選択してください。';
  }else{
   const selected=await chooseAiHeads();
   if(!Array.isArray(selected)||!selected.length)throw new Error('比較可能なデータが不足しているため、頭候補を更新できませんでした。');
   if(mode==='assist'){
    document.querySelectorAll('#heads input').forEach(input=>input.disabled=false);
   }
   if(status)status.textContent='最新データで頭候補を更新しました：'+selected.map(n=>n+'号艇').join('・')+'。必要に応じて「AI予想を作成」を押してください。';
  }
  syncAiPreviewAutoRefresh();
 }catch(error){
  if(status)status.textContent='手動更新に失敗しました：'+(error?.message||String(error))+'。時間をおいて再度お試しください。';
 }finally{
  buttons.forEach(item=>{item.disabled=false;item.classList.remove('is-loading');item.style.opacity='1';});
 }
}

async function changeHeadMode(){
  const mode=document.getElementById('headMode').value;
  const checks=heads.querySelectorAll('input');
  syncHeadModeLabel();
  checks.forEach(x=>x.disabled=mode==='auto');
  if(mode==='manual'){stopAiPreviewAutoRefresh();return}
  try{
    aiAnalysisPhase='出走表・成績データ取得';
   const ready=await ensureRaceDataLoaded(true);
    if(!ready){checks.forEach(x=>x.disabled=false);return}
    const selected=await chooseAiHeads();
    if(mode==='assist')checks.forEach(x=>x.disabled=false)
    syncAiPreviewAutoRefresh();
    if(mode==='auto'&&Array.isArray(selected)&&selected.length){
      const status=document.getElementById('headStatus');
      if(status)status.textContent+=' AI自動選定が完了したため、予想作成を自動開始します。';
      await analyze();
    }
  }catch(e){checks.forEach(x=>x.disabled=false);const status=document.getElementById('headStatus');if(status)status.textContent='AI自動選定に失敗しました：'+(e?.message||e)}
}
async function onAiCountChange(){
  const mode=document.getElementById('headMode').value;
  if(mode==='manual') return;
  const checks=heads.querySelectorAll('input');
  checks.forEach(x=>x.disabled=mode==='auto');
  try{
    const ready=await ensureRaceDataLoaded(true);
    if(!ready){checks.forEach(x=>x.disabled=false);return}
    await chooseAiHeads();
    if(mode==='assist')checks.forEach(x=>x.disabled=false)
    syncAiPreviewAutoRefresh();
  }catch(e){checks.forEach(x=>x.disabled=false)}
}

document.getElementById('aiCountWrap').style.display='block';
updateCurrentRaceBanner();
changeOddsMode();
function getOdds(){const out={};for(const line of document.getElementById('odds').value.split(/\n/)){const p=line.trim().split('=');if(p.length===2&&p[0].trim()&&Number(p[1])>=1)out[p[0].trim()]=Number(p[1]);}return out}
function raceData(){return {venue:document.getElementById('venue').value,race_no:Number(document.getElementById('race').value),race_date:selectedRaceDate(),boats:Array.from({length:6},(_,j)=>{let i=j+1;const num=id=>{const v=document.getElementById(id+i).value;return v===''?null:Number(v)};return {boat:i,racer:document.getElementById('name'+i).value,racer_number:racerNumbers[i]||null,racer_win_rate:num('r')??0,local_win_rate:num('l')??0,motor_win_rate:num('m')??0,boat_win_rate:num('b')??0,course_win_rate:num('c')??0,course_number:num('p'),exhibition_time:num('e'),start_timing:num('s'),...(boatersEntryRates[i]||{})}})}}

function renderPreview(preview,boats){
  const status=document.getElementById("previewStatus");
  const weather=document.getElementById("previewWeather");
  const start=document.getElementById("previewStart");if(!document.getElementById("krestiva-false-start-table-v1")){const stStyle=document.createElement("style");stStyle.id="krestiva-false-start-table-v1";stStyle.textContent=".preview-table .preview-st-false{display:inline-block;padding:3px 7px;border:1px solid #ef4444;border-radius:5px;background:#fee2e2;color:#b91c1c!important;font-weight:950;line-height:1.2;white-space:nowrap}";document.head.append(stStyle);}
  const note=document.getElementById("previewNote");
  if(!preview||!preview.available){
    status.textContent="直前情報はまだ公開されていないか、取得できませんでした。";
    weather.innerHTML="";start.innerHTML="";note.textContent=preview?.note||"展示終了後に再取得してください。";
    return;
  }
  const valueCount=(key)=>boats.filter(b=>b[key]!==null&&b[key]!==undefined&&b[key]!=="").length;
  const exhibitionCount=valueCount("exhibition_time");
  const stCount=valueCount("start_timing");
  const courseCount=valueCount("course_number");
  const capturedAt=new Date().toLocaleTimeString("ja-JP",{hour:"2-digit",minute:"2-digit",second:"2-digit",timeZone:"Asia/Tokyo"});
  const allReady=exhibitionCount===6&&stCount===6&&courseCount===6;
  const anyReady=exhibitionCount>0||stCount>0||courseCount>0;
  status.textContent=(allReady?"直前情報 6艇分取得済み":anyReady?"直前情報 一部取得・不足あり":"直前情報は未公開または未取得")+
    "｜展示 "+exhibitionCount+"/6｜ST "+stCount+"/6｜進入 "+courseCount+"/6｜確認 "+capturedAt;
  const metric=(label,value,unit="",icon="",extraClass="")=>'<div class="preview-metric '+extraClass+'"><small>'+label+'</small><span class="preview-weather-icon" aria-hidden="true">'+icon+'</span><strong>'+(value===null||value===undefined||value===""?"未取得":String(value)+unit)+'</strong></div>';
  const windSpeed=preview.wind_speed===null||preview.wind_speed===undefined||preview.wind_speed===""?null:Number(preview.wind_speed);
  const windLevel=windSpeed===null||!Number.isFinite(windSpeed)?"":windSpeed>=8?"wind-strong":windSpeed>=5?"wind-caution":"";
  const windIcon=windLevel==="wind-strong"?"🌬️⚠️":windLevel==="wind-caution"?"💨":"🍃";
  const directionText=String(preview.wind_direction||"").trim();
  const directionAngles={"北":0,"北北東":22.5,"北東":45,"東北東":67.5,"東":90,"東南東":112.5,"南東":135,"南南東":157.5,"南":180,"南南西":202.5,"南西":225,"西南西":247.5,"西":270,"西北西":292.5,"北西":315,"北北西":337.5};
  const directionAngle=directionAngles[directionText];
  const directionIcon=directionAngle===undefined?"🧭":'<span class="preview-wind-arrow" style="transform:rotate('+directionAngle+'deg)">↑</span>';
  const weatherText=String(preview.weather||"").trim();
  const weatherIcon=/雷|雷雨|thunder/i.test(weatherText)?"⛈️":/雪|snow/i.test(weatherText)?"❄️":/雨|rain/i.test(weatherText)?"🌧️":/晴|sun|快晴/i.test(weatherText)?"☀️":/曇|くもり|cloud/i.test(weatherText)?"☁️":"🌤️";
  if(!document.getElementById("krestiva-weather-icons-v1")){const style=document.createElement("style");style.id="krestiva-weather-icons-v1";style.textContent=".preview-weather-icon{display:block;font-size:25px;line-height:1.2;margin:3px 0 2px}.preview-wind-arrow{display:inline-block;font-size:31px;line-height:1;color:#38bdf8;transform-origin:50% 50%}.preview-metric.wind-caution{border-color:#eab308!important;background:#422f12!important}.preview-metric.wind-caution strong{color:#fde68a!important}.preview-metric.wind-strong{border-color:#ef4444!important;background:#451b25!important;box-shadow:0 0 0 1px #ef444455}.preview-metric.wind-strong strong{color:#fecaca!important}.preview-metric.wind-strong .preview-weather-icon{filter:drop-shadow(0 0 3px #ef4444)}";document.head.append(style);}
  weather.innerHTML='<div class="preview-weather">'+metric("風速",windSpeed,windSpeed===null?"":" m/s",windIcon,windLevel)+metric("風向",directionText||null,"",directionIcon)+metric("天候",weatherText||null,"",weatherIcon)+metric("気温",preview.air_temperature,"℃","🌡️")+metric("波高",preview.wave_height," cm","🌊")+metric("水温",preview.water_temperature,"℃","💧")+'</div>';
  // BOATERS-style highlight: fastest exhibition time is pink, second-fastest is yellow.
  // Rank only published numeric values; missing values never participate in ranking.
  const validExhibitionTimes=boats
    .map(b=>b.exhibition_time)
    .filter(v=>v!==null&&v!==undefined&&v!==""&&Number.isFinite(Number(v)))
    .map(Number);
  const uniqueExhibitionTimes=[...new Set(validExhibitionTimes)].sort((a,b)=>a-b);
  const fastestTime=uniqueExhibitionTimes[0];
  const secondFastestTime=uniqueExhibitionTimes[1];
  const rows=boats.map(b=>{
    const stValue=b.start_timing===null||b.start_timing===undefined?null:Number(b.start_timing);const st=stValue===null?"—":(stValue<0?'<span class="preview-st-false" style="color:#7f1d1d!important;-webkit-text-fill-color:#7f1d1d!important;opacity:1!important;background:#fee2e2!important;border:2px solid #ef4444!important;padding:3px 7px;border-radius:5px;font-weight:950!important;display:inline-block;text-shadow:none!important">F'+Math.abs(stValue).toFixed(2)+'</span>':stValue.toFixed(2));
    const hasTime=b.exhibition_time!==null&&b.exhibition_time!==undefined&&b.exhibition_time!==""&&Number.isFinite(Number(b.exhibition_time));
    const time=hasTime?Number(b.exhibition_time):null;
    const timeClass=!hasTime?"":time===fastestTime?"preview-time-best":time===secondFastestTime?"preview-time-second":"";
    const timeCell=hasTime?'<span class="preview-time-mark '+timeClass+'">'+time.toFixed(2)+'</span>':"未取得";
    return '<tr><th class="preview-lane">'+b.boat+'号艇</th><td>'+(b.course_number==null?"未取得":b.course_number+"コース")+'</td><td>'+timeCell+'</td><td>'+st+'</td><td>'+(b.weight??"—")+'</td><td>'+(b.tilt_adjustment??"—")+'</td></tr>';
  }).join("");
  const timeLegend='<div class="preview-time-legend"><span><i style="background:#f4b6a5"></i>最速</span><span><i style="background:#ffe58a"></i>2番時計</span></div>';
  start.innerHTML='<div style="overflow-x:auto"><table class="preview-table"><thead><tr><th>枠</th><th>展示進入</th><th>展示タイム</th><th>ST</th><th>体重</th><th>チルト</th></tr></thead><tbody>'+rows+'</tbody></table></div>'+timeLegend;
  // Provisional exhibition evaluation: equal weighting of exhibition-time rank and ST rank.
  // False-start ST values are treated as the lowest ST rank; incomplete six-boat data is not ranked.
  const evaluation=document.createElement("section");
  evaluation.className="preview-evaluation-card";
  evaluation.style.cssText="margin-top:14px;padding:12px;border:1px solid #dce5ef;border-radius:12px;background:#fff";
  const evaluationTitle=document.createElement("h3");
  evaluationTitle.textContent="展示評価ランキング";
  evaluationTitle.style.cssText="font-size:16px;margin:0 0 6px";
  const evaluationCaption=document.createElement("p");
  evaluationCaption.className="preview-note";
  evaluationCaption.textContent="展示タイム・STの評価はAI最終スコアの合計50％（各25％）に反映され、自動頭候補の選定と三連単生成に連動します。FはST評価を最下位扱いにします。残り50％は選手・モーター・コース等で評価します。着順を保証する予測ではありません。";
  evaluation.append(evaluationTitle,evaluationCaption);
  const completeEvaluation=boats.length===6&&boats.every(b=>
    b.exhibition_time!==null&&b.exhibition_time!==undefined&&b.exhibition_time!==""&&Number.isFinite(Number(b.exhibition_time))&&
    b.start_timing!==null&&b.start_timing!==undefined&&b.start_timing!==""&&Number.isFinite(Number(b.start_timing))
  );
  if(!completeEvaluation){
    const pending=document.createElement("p");
    pending.className="preview-note";
    pending.textContent="6艇すべての展示タイム・STがそろうとランキングを表示します。現在はデータ不足のため順位を確定しません。";
    evaluation.append(pending);
  }else{
    const rankValues=(items,key,lowerIsBetter,invalidLast=false)=>{
      const ordered=items.map(b=>({boat:b,value:Number(b[key]),invalid:invalidLast&&Number(b[key])<0}))
        .sort((a,b)=>{
          if(a.invalid!==b.invalid)return a.invalid?1:-1;
          if(a.invalid&&b.invalid)return 0;
          return lowerIsBetter?a.value-b.value:b.value-a.value;
        });
      const ranks=new Map();
      let position=1;
      for(let i=0;i<ordered.length;){
        let end=i+1;
        while(end<ordered.length&&ordered[end].invalid===ordered[i].invalid&&
          (ordered[i].invalid||ordered[end].value===ordered[i].value))end++;
        const averageRank=(position+(position+(end-i)-1))/2;
        for(let k=i;k<end;k++)ranks.set(String(ordered[k].boat.boat),averageRank);
        position+=end-i;i=end;
      }
      return ranks;
    };
    const exhibitionRanks=rankValues(boats,"exhibition_time",true,false);
    const stRanks=rankValues(boats,"start_timing",true,true);
    const scored=boats.map(b=>{
      const exRank=exhibitionRanks.get(String(b.boat));
      const stRank=stRanks.get(String(b.boat));
      const score=Number.isFinite(exRank)&&Number.isFinite(stRank)?((7-exRank)+(7-stRank))/2:null;
      return {...b,exRank,stRank,score};
    }).sort((a,b)=>b.score-a.score||a.exRank-b.exRank||a.stRank-b.stRank||Number(a.boat)-Number(b.boat));
    const rankingRows=scored.map((b,index)=>{
      const st=Number(b.start_timing);
      const stLabel=st<0?'<span class="preview-st-false" style="color:#7f1d1d!important;-webkit-text-fill-color:#7f1d1d!important;opacity:1!important;background:#fee2e2!important;border:2px solid #ef4444!important;padding:3px 7px;border-radius:5px;font-weight:950!important;display:inline-block;text-shadow:none!important">F'+Math.abs(st).toFixed(2)+'</span>':st.toFixed(2);
      const medal=index===0?"1位":index===1?"2位":index===2?"3位":(index+1)+"位";
      const isTop=index===0;
      const exhibitionClass=b.exRank===1?"preview-rank-time-best":b.exRank===2?"preview-rank-time-second":"";
      const badgeStyle=b.exRank===1?'background:#f4b6a5;color:#54251b!important;border:1px solid #d98772':b.exRank===2?'background:#ffe58a;color:#594400!important;border:1px solid #d6b94d':'background:transparent;color:inherit;border:0';
      const exhibitionLabel='<span class="preview-rank-time '+exhibitionClass+'" style="'+badgeStyle+';display:inline-block;min-width:42px;padding:3px 7px;border-radius:5px;font-weight:900;font-variant-numeric:tabular-nums">'+Number(b.exhibition_time).toFixed(2)+'</span>';
      return '<tr><th>'+medal+'</th><td><strong>'+b.boat+'号艇</strong></td><td>'+exhibitionLabel+'</td><td>'+stLabel+'</td><td><strong>'+(Number.isFinite(b.score)?b.score.toFixed(1):'—')+'</strong></td></tr>';
    }).join("");
    const table=document.createElement("div");
    table.style.cssText="overflow-x:auto";
    table.innerHTML='<table class="preview-table"><thead><tr><th>順位</th><th>艇</th><th>展示</th><th>ST</th><th>評価点</th></tr></thead><tbody>'+rankingRows+'</tbody></table>';
    evaluation.append(table);
  }
  start.append(evaluation);
  const startGraphic=document.createElement("section");
  const courseNumbers=boats.map(b=>Number(b.course_number));
  const hasVerifiedLineup=courseNumbers.length===6&&courseNumbers.every(n=>Number.isInteger(n)&&n>=1&&n<=6)&&new Set(courseNumbers).size===6;
  const sorted=boats.slice().sort((a,b)=>hasVerifiedLineup?(Number(a.course_number)-Number(b.course_number)):(Number(a.boat)-Number(b.boat)));
  startGraphic.className="start-line-visual";
  startGraphic.style.cssText="margin-top:14px;padding:12px;border:1px solid #dce5ef;border-radius:12px;background:#f8fbff";
  const startTitle=document.createElement("h3");startTitle.textContent="スタート展示・並びイメージ";startTitle.style.cssText="font-size:16px;margin:0 0 8px";
  const startCaption=document.createElement("p");startCaption.className="preview-note";startCaption.textContent=hasVerifiedLineup?"展示進入コース順に艇番を表示しています。艇の前後位置はST値から算出した参考図で、実際の艇位置を撮影・計測した映像ではありません。":"展示進入コースの情報が6艇分そろっていないため、進入順は確定できません。艇番順で表示し、位置を推測していません。";startGraphic.append(startTitle,startCaption);
  const laneBg=["#ffffff","#222","#d94b4b","#2676b8","#f0df45","#269d85"],laneFg=["#222","#fff","#fff","#fff","#222","#fff"];
  const lineupHeader=document.createElement("div");lineupHeader.style.cssText="display:grid;grid-template-columns:36px minmax(0,1fr) 42px;align-items:center;background:#fff;color:#687386;font-size:11px;font-weight:800;text-align:center;border-bottom:1px solid #dce5ef;padding:0 0 5px;margin-top:8px";
  lineupHeader.innerHTML='<span>枠</span><span>並び</span><span>ST</span>';startGraphic.append(lineupHeader);
  // Keep boat markers inside the water track so they never collide with the lane labels.
  if(!document.getElementById("boat-water-motion-style")){const motionStyle=document.createElement("style");motionStyle.id="boat-water-motion-style";motionStyle.textContent="@keyframes boat-water-flow{from{background-position:0 0,0 0,0 0}to{background-position:120px 70px,-90px 55px,0 0}}@keyframes boat-water-glint{0%,100%{opacity:.14;transform:translateX(-5%)}50%{opacity:.26;transform:translateX(5%)}}@keyframes boat-marker-float{0%,100%{translate:0 0}50%{translate:0 -1px}}.boat-water-motion{background-image:radial-gradient(ellipse 34px 9px at 20% 30%,rgba(255,255,255,.25) 0 1px,transparent 2px),radial-gradient(ellipse 48px 12px at 70% 68%,rgba(255,255,255,.20) 0 1px,transparent 2px),radial-gradient(ellipse 70px 18px at 45% 50%,rgba(22,119,181,.10) 0 1px,transparent 2px),linear-gradient(180deg,#b9e5ff 0%,#91d0f5 42%,#73bce9 72%,#a8dcfa 100%)!important;background-size:180px 76px,230px 92px,260px 110px,100% 100%!important;animation:boat-water-flow 9s linear infinite!important;isolation:isolate}.boat-water-motion:after{content:\"\";position:absolute;inset:0;z-index:0;pointer-events:none;background:linear-gradient(112deg,transparent 15%,rgba(255,255,255,.28) 48%,transparent 78%);animation:boat-water-glint 7s ease-in-out infinite}.boat-water-motion>div:not(.boat-marker){z-index:3!important}.boat-water-motion .boat-marker{z-index:2;filter:drop-shadow(0 2px 2px rgba(16,55,84,.28));animation:boat-marker-float 2.8s ease-in-out infinite;will-change:translate}@media(prefers-reduced-motion:reduce){.boat-water-motion,.boat-water-motion:after,.boat-water-motion .boat-marker{animation:none!important;will-change:auto}}";document.head.append(motionStyle);}
  const water=document.createElement("div");water.className="boat-water-motion";water.style.cssText="position:relative;overflow:hidden;border-radius:0 0 9px 9px;background:linear-gradient(180deg,#b7e4ff 0%,#8dcef5 38%,#6db8e8 70%,#a8dcfa 100%);background-size:100% 100%;padding:0;box-shadow:inset 0 1px 8px rgba(255,255,255,.45),inset 0 -5px 14px rgba(20,105,160,.12)";
  sorted.forEach((b,i)=>{
    const course=Number(b.course_number)||i+1,st=b.start_timing==null?null:Number(b.start_timing);
    const row=document.createElement("div");row.style.cssText="height:43px;display:grid;grid-template-columns:36px minmax(0,1fr) 42px;align-items:stretch;position:relative;z-index:2";
    const lane=document.createElement("span");lane.textContent=String(b.boat);lane.style.cssText="display:flex;align-items:center;justify-content:center;font-weight:900;font-size:13px;color:"+laneFg[(Number(b.boat)||1)-1]+";background:"+laneBg[(Number(b.boat)||1)-1]+";border-bottom:1px solid rgba(255,255,255,.35)";
    const track=document.createElement("div");track.style.cssText="position:relative;height:100%;background:transparent";
    const line=document.createElement("div");line.style.cssText="position:absolute;left:76%;top:0;bottom:0;width:5px;background:#ef4444;z-index:1;pointer-events:none";track.append(line);
    if(i===0){const lineLabel=document.createElement("div");lineLabel.textContent="START";lineLabel.style.cssText="position:absolute;left:calc(76% - 27px);top:3px;font-size:10px;font-weight:950;letter-spacing:.04em;color:#7f1d1d;-webkit-text-fill-color:#7f1d1d;z-index:5;background:#ffffff;padding:2px 5px;border:1px solid #b42318;border-radius:4px;box-shadow:0 1px 3px rgba(15,35,55,.28);line-height:1.2;opacity:1;text-shadow:none";track.append(lineLabel);}
    const boat=document.createElement("div");boat.className="boat-marker";/* ST is displayed on the track, so keep the marker in the same coordinate space as the start line. False-start values must be visibly beyond the line; preserve the F magnitude instead of pinning every F boat to one position. */const x=st==null?50:(st<0?Math.min(98,76+Math.abs(st)*100):Math.max(28,Math.min(76,76-(st*100))));boat.innerHTML='<svg viewBox="0 0 76 32" width="38" height="16" aria-hidden="true" style="display:block;flex:0 0 auto"><path d="M0 10 Q5 8 11 11 M1 16 Q6 14 13 16 M0 22 Q5 24 11 21" fill="none" stroke="#fff" stroke-width="1.15" stroke-linecap="round" opacity=".88"/><path d="M2 6 Q7 5 12 8 M2 26 Q7 27 12 24" fill="none" stroke="#e9f8ff" stroke-width=".8" stroke-linecap="round" opacity=".72"/><path d="M8 5 L14 5 L14 27 L8 27 Q5 16 8 5Z" fill="#697586"/><path d="M3 9 Q8 7 13 10 M2 23 Q8 25 13 22 M65 8 Q71 7 74 11 M66 24 Q72 25 75 21" fill="none" stroke="#fff" stroke-width="1.5" stroke-linecap="round" opacity=".95"/><path d="M67 5 Q72 3 75 7 M68 27 Q72 29 76 25" fill="none" stroke="#8bd3f7" stroke-width="1.4" stroke-linecap="round"/><path d="M13 3 L19 3 L19 29 L13 29Z" fill="#9aa4b2"/><path d="M17 2 Q30 1 48 4 L66 10 Q73 13 74 16 Q73 19 66 22 L48 28 Q30 31 17 30 Q12 16 17 2Z" fill="'+laneBg[(Number(b.boat)||1)-1]+'" stroke="#243247" stroke-opacity=".88" stroke-width="1.5"/><path d="M21 5 Q37 4 51 8 L65 13 Q69 15 69 16 Q69 17 65 19 L51 24 Q37 28 21 27 Q17 16 21 5Z" fill="#fff" opacity=".97"/><path d="M31 8 L48 8 Q57 10 60 16 Q57 22 48 24 L31 24 Q26 16 31 8Z" fill="#263244"/><path d="M37 10 L46 10 Q51 11 53 16 Q51 21 46 22 L37 22 Q33 16 37 10Z" fill="#aab5c3"/><circle cx="43" cy="16" r="3.2" fill="'+laneBg[(Number(b.boat)||1)-1]+'"/><path d="M4 11 L11 11 M4 21 L11 21" stroke="#fff" stroke-width="1.5" stroke-linecap="round"/><path d="M2 16 L7 13 L7 19Z" fill="#697586"/></svg>';boat.style.cssText="position:absolute;left:"+x+"%;top:13px;transform:translateX(-100%);padding:0;background:transparent;color:"+laneBg[(Number(b.boat)||1)-1]+";box-shadow:none;border:0;width:38px;height:16px";
    track.append(boat);row.append(lane,track);
    const stText=document.createElement("span");stText.textContent=st==null?"—":(st<0?"F."+Math.abs(st).toFixed(2).replace(/^0/,""):st.toFixed(2));stText.style.cssText="display:flex;align-items:center;justify-content:center;background:"+(st!==null&&st<0?"#fee2e2":"#f8fbff")+";font-size:11px;font-weight:900;color:"+(st!==null&&st<0?"#b91c1c":"#26364f")+";"+(st!==null&&st<0?"border:1px solid #ef4444;border-radius:5px;box-shadow:inset 0 0 0 1px #fecaca;":"");row.append(stText);water.append(row);
  });
  startGraphic.append(water);
  start.append(startGraphic);
  const sourceLabels={"exhibition_time":"展示タイム","start_timing":"展示ST","course_number":"進入"};
  const fieldSources=preview.field_sources||{};
  const sourceSummary=Object.entries(sourceLabels).map(([key,label])=>{
    const counts={};
    boats.forEach(b=>{const source=(fieldSources[String(b.boat)]||{})[key]||"未取得";counts[source]=(counts[source]||0)+1;});
    return label+"："+Object.entries(counts).map(([source,count])=>source+" "+count+"/6").join("・");
  });
  note.textContent=(allReady?"展示タイム・ST・進入の6艇分を確認しました。": "未取得の項目は空欄のままです。展示公開後に「当日データを取得・最新に更新」で再取得してください。")+
    " 気象・直前情報は公開元の更新遅延や欠損があり得ます。取得元："+sourceSummary.join("｜")+(preview.date?"｜公開日 "+preview.date:"");
}
let liveLoadRequestId=0;
async function loadLive(timeoutMs=75000,forceRefresh=false,silent=false,externalSignal=null){
  const requestId=++liveLoadRequestId;
  const requestedVenue=String(document.getElementById('venue')?.value||'');
  const requestedRace=String(document.getElementById('race')?.value||'');
  const requestedDate=selectedRaceDate();
  const isCurrentRequest=()=>requestId===liveLoadRequestId
    &&String(document.getElementById('venue')?.value||'')===requestedVenue
    &&String(document.getElementById('race')?.value||'')===requestedRace
    &&selectedRaceDate()===requestedDate;
  // Verification/analysis screens must never trigger race live-data traffic.
  // This guard also blocks callers outside the tab lifecycle (e.g. delayed timers).
  if(document.querySelector('[data-panel="audit"]')?.hidden===false)return false;
  const venue=requestedVenue;
  const race=requestedRace;
  const result=document.getElementById('result');
  if(!silent)result.textContent='当日データを取得中...';
  const controller=new AbortController();
  const abortFromExternal=()=>controller.abort();
  if(externalSignal){if(externalSignal.aborted)controller.abort();else externalSignal.addEventListener('abort',abortFromExternal,{once:true});}
  const timeoutId=setTimeout(()=>controller.abort(),timeoutMs);
  try{
    boatersEntryRates={};
    const response=await fetch('/api/live/'+encodeURIComponent(venue)+'/'+encodeURIComponent(race)+'?date='+encodeURIComponent(requestedDate)+'&refresh='+String(forceRefresh),{signal:controller.signal,cache:'no-store'});
    const data=await response.json();
    if(!isCurrentRequest())return false;
    if(!response.ok) throw new Error(data.detail||'取得に失敗しました');
    if(data.closed_at)renderRaceDeadline(data.closed_at);
    else if(typeof updateCurrentRaceBanner==='function')updateCurrentRaceBanner();
    const raceData=data.race;
    if(!raceData || !Array.isArray(raceData.boats) || raceData.boats.length!==6){
      throw new Error('出走表が6艇分そろっていません。日付・競艇場・レース番号を確認してください。');
    }
    // The preview endpoint can expose racer data separately from the race-entry
    // objects. Merge it before populating inputs so the AI and preview table use
    // the same source values.
    const previewRacers=data.preview?.racers||{};
    boatersEntryRates=data.boaters_entry_stats?.data||{};
    for(const b of raceData.boats){
      Object.assign(b,boatersEntryRates[b.boat]||{});
      const previewBoat=previewRacers[String(b.boat)]||previewRacers[b.boat]||{};
      b.exhibition_time=b.exhibition_time??previewBoat.exhibition_time??null;
      b.start_timing=b.start_timing??previewBoat.start_timing??null;
      b.course_number=b.course_number??previewBoat.course_number??null;
      b.weight=b.weight??previewBoat.weight??null;
      b.tilt_adjustment=b.tilt_adjustment??previewBoat.tilt_adjustment??null;
      const i=b.boat;
      document.getElementById('name'+i).value=b.racer||'';
      racerNumbers[i]=b.racer_number||null;
      document.getElementById('r'+i).value=b.racer_win_rate??0;
      document.getElementById('l'+i).value=b.local_win_rate??0;
      document.getElementById('m'+i).value=b.motor_win_rate??0;
      document.getElementById('b'+i).value=b.boat_win_rate??0;
      document.getElementById('c'+i).value=b.course_win_rate??0;
      document.getElementById('p'+i).value=b.course_number??'';
      document.getElementById('e'+i).value=b.exhibition_time??'';
      document.getElementById('s'+i).value=b.start_timing??'';
    }
    renderRacerPhotoGrid(raceData.boats||[]);
    loadMeetingResultsForCurrentRace(raceData.boats||[]).then(meetingStats=>{
      const stillSelected=String(document.getElementById('venue').value)===String(venue)
        &&Number(document.getElementById('race').value)===Number(race)
        &&selectedRaceDate()===requestedDate;
      if(stillSelected)renderRacerPhotoGrid(raceData.boats||[],meetingStats||{racers:{}});
    });
    renderPreview(data.preview||{},raceData.boats||[]);
    // The ranking already uses exhibition time and ST when present; weather and course details are shown for review.
    const namedCount=raceData.boats.filter(b=>String(b.racer||'').trim()).length;
    const entryRateFields=['national_top2_rate','national_top3_rate','local_top2_rate','local_top3_rate','motor_top2_rate','motor_top3_rate','boat_top2_rate','boat_top3_rate'];
    const statsCount=raceData.boats.filter(b=>[b.racer_win_rate,b.local_win_rate,b.motor_win_rate,b.boat_win_rate,...entryRateFields.map(k=>b[k])].some(v=>Number(v)>0)).length;
    const missing=[];
    if(namedCount!==6) missing.push('選手名 '+namedCount+'/6');
    if(statsCount!==6) missing.push('成績データ '+statsCount+'/6');
    const rateLines=raceData.boats.map(b=>{const v=boatersEntryRates[b.boat]||{};const fmt=k=>v[k]==null?'—':v[k]+'%';return b.boat+'号艇 全国 '+fmt('national_top2_rate')+'/'+fmt('national_top3_rate')+'｜当地 '+fmt('local_top2_rate')+'/'+fmt('local_top3_rate')+'｜モーター '+fmt('motor_top2_rate')+'/'+fmt('motor_top3_rate')+'｜ボート '+fmt('boat_top2_rate')+'/'+fmt('boat_top3_rate')}).join('\n');
    const rateCount=Object.keys(boatersEntryRates).length;
    if(!silent)result.textContent='取得完了：出走表6艇。選手名 '+namedCount+'/6、成績データ '+statsCount+'/6。'+(missing.length?'\n不足：'+missing.join('・')+'。データがそろうまでAI自動選定は保留します。':'\n6艇の選手名・成績を確認しました。')+'\n連対率データ：'+rateCount+'/6艇\n'+rateLines+'\n展示タイム・STは公開後に取得します。3連単オッズは別途取得してください。\n'+(data.warning||'');
  }catch(e){
    const message=e.name==='AbortError'
      ? '当日データの取得が75秒でタイムアウトしました。公開データ側の応答が遅いため、入力済みデータでAI分析を続けます。'
      : '取得できませんでした：'+e.message+'。入力済みデータでAI分析を続けます。';
    if(isCurrentRequest()){
      if(!silent)result.textContent=message;
      else{const previewStatus=document.getElementById('previewStatus');if(previewStatus)previewStatus.textContent='自動更新は取得失敗。前回データを維持：'+message;}
    }
    return false;
  }finally{
    clearTimeout(timeoutId);
  }
  return true;
}
function aiPreviewSignature(){
  return raceData().boats.map(b=>[
    b.boat,b.course_number??'',b.exhibition_time??'',b.start_timing??'',b.weight??'',b.tilt_adjustment??''
  ].join(':')).join('|');
}
function stopAiPreviewAutoRefresh(){
  if(aiPreviewRefreshTimer){clearInterval(aiPreviewRefreshTimer);aiPreviewRefreshTimer=null;}
  if(aiPreviewRefreshAbortController){aiPreviewRefreshAbortController.abort();aiPreviewRefreshAbortController=null;}
  aiPreviewRefreshBusy=false;
}
async function refreshServerPreviewMonitorStatus(){
  try{
    const response=await fetch('/api/preview-monitor/status',{cache:'no-store'});
    if(!response.ok)return;
    const data=await response.json();
    const node=document.getElementById('headStatus');
    if(!node)return;
    const when=data.last_scan_at?new Date(data.last_scan_at).toLocaleTimeString('ja-JP'):'起動待ち';
    const monitorLabel=data.running?'稼働中':(data.last_scan_completed_at?'待機中':'起動待ち');
    const summary='｜サーバー監視 '+monitorLabel+'／最終確認 '+when+
      '／監視レース '+(data.races_checked||0)+'／自動更新 '+(data.predictions_updated||0);
    if(!node.textContent.includes('サーバー監視'))node.textContent+=summary;
    else node.textContent=node.textContent.replace(/｜サーバー監視 .*?(?=$|｜)/,summary);
  }catch(_error){}
}
function syncAiPreviewAutoRefresh(){
  stopAiPreviewAutoRefresh();
  if(document.getElementById('headMode')?.value!=='auto')return;
  refreshServerPreviewMonitorStatus();
  const aiPanel=document.querySelector('[data-panel="ai"]');
  if(!aiPanel||aiPanel.hidden)return;
  aiPreviewLastSignature=aiPreviewSignature();
  const status=document.getElementById('headStatus');
  if(status)status.textContent+=' 展示・STを30秒ごとに自動確認します。';
  aiPreviewRefreshTimer=setInterval(async()=>{
    if(aiPreviewRefreshBusy||document.visibilityState==='hidden')return;
    refreshServerPreviewMonitorStatus();
    if(document.getElementById('headMode')?.value!=='auto'||document.querySelector('[data-panel="ai"]')?.hidden){
      stopAiPreviewAutoRefresh();return;
    }
    if(aiPreviewDeadlineMs&&Date.now()>=aiPreviewDeadlineMs){
      const node=document.getElementById('headStatus');
      if(node)node.textContent+=' 締切時刻を過ぎたため展示自動更新を停止しました。';
      stopAiPreviewAutoRefresh();return;
    }
    const venue=document.getElementById('venue').value;
    const race=document.getElementById('race').value;
    const date=selectedRaceDate();
    if(document.querySelector('[data-panel="ai"]')?.hidden||document.visibilityState==='hidden')return;
    aiPreviewRefreshBusy=true;
    aiPreviewRefreshAbortController=new AbortController();
    try{
      const loaded=await loadLive(30000,true,true,aiPreviewRefreshAbortController.signal);
      const stillSame=String(document.getElementById('venue').value)===String(venue)
        &&String(document.getElementById('race').value)===String(race)
        &&selectedRaceDate()===date;
      if(!loaded||!stillSame)return;
      const nextSignature=aiPreviewSignature();
      if(nextSignature===aiPreviewLastSignature)return;
      aiPreviewLastSignature=nextSignature;
      const previewStatus=document.getElementById('previewStatus');
      if(previewStatus)previewStatus.textContent+='｜展示データ更新を検知。AIを再計算中…';
      await chooseAiHeads();
      const saved=lastRideSideFundData;
      const sameSavedRace=saved&&String(saved.venue).padStart(2,'0')===String(venue).padStart(2,'0')
        &&Number(saved.race_no)===Number(race)
        &&String(saved.race_date||'').replaceAll('-','')===String(date).replaceAll('-','');
      if(sameSavedRace){
        const button=document.getElementById('createAiPredictionButton');
        if(button&&!button.disabled){
          button.disabled=true;
          try{await analyzeCore(true);}
          finally{button.disabled=false;}
        }
      }
      const node=document.getElementById('headStatus');
      if(node)node.textContent+=' 展示・STの変更を検知し、AI予想を更新しました。';
    }catch(error){
      const node=document.getElementById('headStatus');
      if(node)node.textContent='展示自動更新エラー：'+(error?.message||String(error));
    }finally{
      aiPreviewRefreshBusy=false;
      aiPreviewRefreshAbortController=null;
    }
  },30000);
}
function syncOddsAutoRefresh(){
  startOfficialOddsMonitor();
  if(oddsRefreshTimer){clearInterval(oddsRefreshTimer);oddsRefreshTimer=null}
  // Poll only the selected race while the official index says betting is open.
  if(document.getElementById('oddsMode').value==='auto'&&!isSelectedRaceDeadlineReached()){
    oddsRefreshTimer=setInterval(()=>{
      if(isSelectedRaceDeadlineReached()){
        stopRaceOddsAutoRefresh('締切時刻に到達したため、オッズの自動取得を停止しました。');
        return;
      }
      if(currentOfficialProgress==='発売中'&&!oddsFetchInProgress)refreshOfficialOddsNow();
    },60000);
  }else if(isSelectedRaceDeadlineReached()){
    stopRaceOddsAutoRefresh('締切済みのため、オッズの自動取得は停止中です。');
  }
}
function changeOddsMode(){
  const mode=document.getElementById('oddsMode').value;
  const help=document.getElementById('oddsModeHelp');
  const status=document.getElementById('oddsStatus');
  document.getElementById('oddsAutoActions').style.display=mode==='auto'?'flex':'none';
  if(mode==='manual'){
    help.textContent='手動モードです。買い目=オッズ を1行ずつ入力してください。入力した値だけで合成オッズを計算します。';
    status.textContent='手動入力モードです。自動更新は停止中です。';
  }else{
    help.textContent='通常は「公式オッズを取得」を押してください。公式PC版から取得し、失敗時は公式スマホ版へ自動切替します。Safari連携データは代替手段として別ボタンから反映できます。';
    status.textContent='開催場・レースを選択すると、公式オッズ120点を自動取得します。Safari受信済みデータは別の代替手段です。';
  }
  syncOddsAutoRefresh();
  if(mode==='auto')scheduleSelectedOfficialOddsFetch('取得モード変更');
}
function clearOdds(){
  currentOddsFresh=false;currentOddsCapturedAt=null;setOddsCapturedAt(null);
  document.getElementById('odds').value='';
  document.getElementById('oddsBoard').hidden=true;
  document.getElementById('oddsStatus').textContent='オッズ欄をクリアしました。';
}
function openBoatersAiScenarioPage(){
  const dateValue=document.getElementById('raceDate')?.value||localDateString();
  const venue=Number(document.getElementById('venue')?.value||0);
  const raceNo=Number(document.getElementById('race')?.value||0);
  const slugMap={1:'kiryu',2:'toda',3:'edogawa',4:'heiwajima',5:'tamagawa',6:'hamanako',7:'gamagori',8:'tokoname',9:'tsu',10:'mikuni',11:'biwako',12:'suminoe',13:'amagasaki',14:'naruto',15:'marugame',16:'kojima',17:'miyajima',18:'tokuyama',19:'shimonoseki',20:'wakamatsu',21:'ashiya',22:'fukuoka',23:'karatsu',24:'omura'};
  if(!/^\d{4}-\d{2}-\d{2}$/.test(dateValue)||!slugMap[venue]||raceNo<1||raceNo>12){
    alert('開催日・競艇場・レース番号を確認してください。');
    return;
  }
  const url='https://boaters-boatrace.com/race/'+slugMap[venue]+'/'+dateValue+'/'+raceNo+'R/data';
  const opened=window.open(url,'krestivaBoatersOddsTab');
  if(opened){try{opened.focus()}catch(_){}}
  else alert('BOATERS専用タブを開けませんでした。Safariのポップアップ設定を確認してください。');
}
function openOfficialOddsPage(){
  const status=document.getElementById('oddsStatus');
  try{
    const dateValue=document.getElementById('raceDate').value||localDateString();
    const today=localDateString();
    if(!/^\d{4}-\d{2}-\d{2}$/.test(dateValue) || dateValue>today){
      status.textContent='過去日または本日の日付を選択してください。未来日のオッズ画面は開けません。';
      return;
    }
    if(dateValue<today){
      status.textContent='前日のBOATERSオッズ画面を開きます。過去オッズは取得できない場合もあります。';
    }
    const venue=String(Number(document.getElementById('venue').value)).padStart(2,'0');
    const raceNo=String(Number(document.getElementById('race').value));
    if(!/^\d{2}$/.test(venue)||Number(venue)<1||Number(venue)>24||Number(raceNo)<1||Number(raceNo)>12){
      status.textContent='競艇場またはレース番号を確認してください。';
      return;
    }
    const slugMap={1:"kiryu",2:"toda",3:"edogawa",4:"heiwajima",5:"tamagawa",6:"hamanako",7:"gamagori",8:"tokoname",9:"tsu",10:"mikuni",11:"biwako",12:"suminoe",13:"amagasaki",14:"naruto",15:"marugame",16:"kojima",17:"miyajima",18:"tokuyama",19:"shimonoseki",20:"wakamatsu",21:"ashiya",22:"fukuoka",23:"karatsu",24:"omura"};
    const url='https://boaters-boatrace.com/race/'+slugMap[Number(venue)]+'/'+dateValue+'/'+raceNo+'R/odds?odds-content=3rentan';
    try{localStorage.setItem('krestivaBoatersReturnState',JSON.stringify({tab:'odds',date:dateValue,venue:Number(venue),race:Number(raceNo),openedAt:Date.now()}));}catch(_){}
    status.textContent='BOATERS専用タブを開きます。お気に入り「オッズ取込」で送信したら、KRESTIVA AIのタブに戻ってください。戻ると自動で保存オッズを確認します。';
    const opened=window.open(url,'krestivaBoatersOddsTab');
    if(opened){try{opened.focus()}catch(_){}}
    else status.textContent='BOATERS専用タブを開けませんでした。Safariのポップアップ設定を確認してください。';
  }catch(error){
    status.textContent='公式画面を開けませんでした：'+(error?.message||String(error));
  }
}
// Restore the exact race and resume saved-odds polling whenever Safari returns from BOATERS.
if(!window.__krestivaBoatersReturnHooks){
 window.__krestivaBoatersReturnHooks=true;
 let restoreBusy=false,lastRestoreAt=0;
 function restoreBoatersOddsAfterReturn(){
  if(restoreBusy||Date.now()-lastRestoreAt<1200)return;
  let state=null;
  try{state=JSON.parse(localStorage.getItem('krestivaBoatersReturnState')||'null');}catch(_){}
  const openedAt=Number(state?.openedAt||state?.savedAt||0);
  if(!state||state.tab!=='odds'||!openedAt||Date.now()-openedAt>30*60*1000)return;
  restoreBusy=true;lastRestoreAt=Date.now();
  try{
   const dateNode=document.getElementById('raceDate'),venueNode=document.getElementById('venue'),raceNode=document.getElementById('race');
   if(dateNode&&/^\\d{4}-\\d{2}-\\d{2}$/.test(String(state.date||'')))dateNode.value=state.date;
   if(venueNode&&Number(state.venue)>=1&&Number(state.venue)<=24)venueNode.value=String(state.venue);
   if(raceNode&&Number(state.race)>=1&&Number(state.race)<=12)raceNode.value=String(state.race);
   if(typeof updateVenueLabel==='function')updateVenueLabel();
   if(typeof selectRace==='function')selectRace(Number(state.race)||1);
   if(typeof updateCurrentRaceBanner==='function')updateCurrentRaceBanner();
   if(typeof persistSelectedRaceState==='function')persistSelectedRaceState();
   if(typeof switchMainTab==='function')switchMainTab('odds');
   const status=document.getElementById('oddsStatus');
   if(status)status.textContent='BOATERSから戻りました。保存済みオッズを自動確認しています…';
   window.dispatchEvent(new Event('krestiva:boaters-return'));
   try{localStorage.removeItem('krestivaBoatersReturnState');}catch(_){}
  }catch(error){
   const status=document.getElementById('oddsStatus');
   if(status)status.textContent='BOATERS復帰時の自動再開に失敗しました：'+(error?.message||String(error))+'。手動更新も利用できます。';
  }finally{restoreBusy=false;}
 }
 window.addEventListener('pageshow',restoreBoatersOddsAfterReturn);
 window.addEventListener('focus',restoreBoatersOddsAfterReturn);
 document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')restoreBoatersOddsAfterReturn();});
}
async function loadOddsMovement(){
 const button=document.getElementById('oddsMovementLoadButton');
 const status=document.getElementById('oddsMovementStatus');
 const results=document.getElementById('oddsMovementResults');
 const venue=Number(document.getElementById('venue')?.value||0);
 const race=Number(document.getElementById('race')?.value||0);
 const date=(document.getElementById('raceDate')?.value||localDateString()).replaceAll('-','');
 if(!venue||!race||date.length!==8||Array.from(date).some(ch=>ch<'0'||ch>'9')){if(status)status.textContent='日付・競艇場・レースを選択してください。';return false;}
 if(button){button.disabled=true;button.textContent='分析中…';}
 if(status)status.textContent='保存済みのオッズ履歴を読み込んでいます…';
 if(results)results.replaceChildren();
 try{
  const response=await fetch('/api/odds/history/'+venue+'/'+race+'?race_date='+encodeURIComponent(date),{cache:'no-store'});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||'履歴を取得できませんでした。');
  if(!data.snapshots||!data.snapshots.length){if(status)status.textContent='このレースの保存済みオッズ履歴はまだありません。T-10分／T-5分の取得後に表示されます。';return false;}
  if(status){status.textContent=data.snapshot_count+'回分の保存履歴を確認しました。変化率は直前の保存済みスナップショットとの比較です。';status.style.cssText='color:#e2eaf5!important;font-size:14px;font-weight:700;line-height:1.7;margin:10px 0';}
  data.snapshots.forEach((snap,index)=>{
   const card=document.createElement('div');
   card.style.cssText='background:#ffffff;color:#172033;border:1px solid #b8c7da;border-radius:12px;padding:13px;margin-top:10px;box-shadow:0 2px 7px rgba(15,35,65,.08)';
   card.style.color='#172033';
   const title=document.createElement('strong');
   const target=snap.capture_target_minutes?' ／ 締切'+snap.capture_target_minutes+'分前目標':(snap.seconds_before_deadline!=null?' ／ 締切'+Math.max(0,Math.round(snap.seconds_before_deadline/60))+'分前付近':'');
   title.textContent=(index+1)+'回目 '+String(snap.captured_at||'時刻不明')+target;title.style.cssText='display:block;color:#172033;font-size:15px;line-height:1.6;font-weight:800;overflow-wrap:anywhere';
   card.appendChild(title);
   const meta=document.createElement('p');meta.className='muted';meta.style.cssText='margin:7px 0 10px;color:#475569!important;font-size:13px;line-height:1.65;font-weight:600';
   meta.textContent='取得 '+snap.odds_count+'点 ／ 変化した買い目 '+snap.changed_tickets+'点 ／ '+String(snap.source||'取得元不明');
   card.appendChild(meta);
   const movers=[...(snap.largest_rises||[]).slice(0,3).map(x=>({...x,kind:'上昇'})),...(snap.largest_drops||[]).slice(0,3).map(x=>({...x,kind:'下落'}))];
   if(movers.length){
    const list=document.createElement('div');list.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:5px';
    movers.forEach(item=>{const tag=document.createElement('span');tag.style.cssText='font-size:12px;padding:5px 7px;border-radius:7px;background:#f1f5fb;color:#243b5b';tag.textContent=item.kind+' '+item.ticket+' '+(item.change_pct>0?'+':'')+item.change_pct+'%';list.appendChild(tag)});
    card.appendChild(list);
   }else{const none=document.createElement('small');none.className='muted';none.style.cssText='display:block;color:#475569!important;font-size:13px;font-weight:600;line-height:1.6';none.textContent=index===0?'比較元がないため変化率は未計算です。':'前回取得から変化した買い目はありません。';card.appendChild(none)}
   results.appendChild(card);
  });
  return true;
 }catch(error){if(status)status.textContent='分析に失敗しました：'+(error?.message||String(error));return false}
 finally{if(button){button.disabled=false;button.textContent='選択中レースのオッズ推移を分析';}}
}

 
async function loadOddsSourceComparison(){
 const button=document.getElementById('oddsSourceCompareButton');
 const status=document.getElementById('oddsSourceCompareStatus');
 const results=document.getElementById('oddsSourceCompareResults');
 const venue=Number(document.getElementById('venue')?.value||0);
 const race=Number(document.getElementById('race')?.value||0);
 const date=(document.getElementById('raceDate')?.value||localDateString()).replaceAll('-','');
 if(!venue||!race||date.length!==8){if(status)status.textContent='日付・競艇場・レースを選択してください。';return false;}
 if(button){button.disabled=true;button.textContent='照合中…';}
 if(status)status.textContent='DBに保存されたApifyとBOATERSの最新オッズを確認しています…';
 if(results)results.replaceChildren();
 try{
  const response=await fetch('/api/odds/source-comparison/'+venue+'/'+race+'?race_date='+encodeURIComponent(date),{cache:'no-store'});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||'取得元比較に失敗しました。');
  const comp=data.latest_odds_comparison;
  const checkpoints=data.checkpoints||{};
  const checkpointBox=document.createElement('div');
  checkpointBox.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;margin-bottom:10px';
  [
   ['前夜Apify',checkpoints.previous_night_apify],
   ['当日BOATERS',checkpoints.same_day_boaters],
   ['T-10',checkpoints.t10],
   ['T-5',checkpoints.t5]
  ].forEach(([label,item])=>{
   const card=document.createElement('div');card.style.cssText='padding:9px;background:#fff;border:1px solid #d5dfec;border-radius:9px;min-width:0';
   const small=document.createElement('small');small.textContent=label;small.style.cssText='display:block;color:#64748b';
   const strong=document.createElement('strong');strong.textContent=item?.latest?(item.latest.odds_count+' / 120点'):(Array.isArray(item)&&item.length?item.length+'件保存':'未保存');
   strong.style.cssText='display:block;margin-top:4px;color:#172b46;font-size:15px';
   const time=document.createElement('small');time.textContent=item?.latest?.captured_at||(Array.isArray(item)&&item.length?item[item.length-1].captured_at:'');
   time.style.cssText='display:block;margin-top:3px;color:#64748b;font-size:10px;overflow-wrap:anywhere';
   card.append(small,strong,time);checkpointBox.appendChild(card);
  });
  results.appendChild(checkpointBox);
  if(!comp?.available){
   if(status)status.textContent=comp?.note||'比較できる履歴がまだありません。';
   return false;
  }
  if(status)status.textContent='Apify '+comp.apify_count+'/120点 と BOATERS '+comp.boaters_count+'/120点。共通 '+comp.matched_count+'点、変動 '+comp.changed_count+'点。';
  const summary=document.createElement('div');
  summary.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px';
  [
   ['夜間Apify',comp.apify_count+' / 120点'],
   ['当日BOATERS',comp.boaters_count+' / 120点'],
   ['同一買い目',comp.matched_count+'点'],
   ['変動あり',comp.changed_count+'点']
  ].forEach(([label,value])=>{
   const card=document.createElement('div');card.style.cssText='padding:10px;background:#fff;border:1px solid #d5dfec;border-radius:9px';
   const small=document.createElement('small');small.textContent=label;small.style.color='#64748b';
   const strong=document.createElement('strong');strong.textContent=value;strong.style.cssText='display:block;margin-top:4px;color:#172b46;font-size:17px';
   card.append(small,strong);summary.appendChild(card);
  });
  results.appendChild(summary);
  const times=document.createElement('p');times.style.cssText='font-size:11px;color:#526780;line-height:1.6;overflow-wrap:anywhere';
  times.textContent='Apify: '+(comp.apify_captured_at||'時刻不明')+' ／ BOATERS: '+(comp.boaters_captured_at||'時刻不明');
  results.appendChild(times);
  const movers=[...(comp.largest_rises||[]).slice(0,5).map(x=>({...x,kind:'上昇'})),...(comp.largest_drops||[]).slice(0,5).map(x=>({...x,kind:'下落'}))];
  if(movers.length){
   const list=document.createElement('div');list.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px';
   movers.forEach(item=>{
    const card=document.createElement('div');card.style.cssText='padding:8px;background:#fff;border:1px solid #d5dfec;border-radius:8px;color:#172b46;font-size:12px';
    const head=document.createElement('strong');head.textContent=item.kind+' '+item.ticket;head.style.display='block';
    const detail=document.createElement('span');detail.textContent='Apify '+Number(item.apify_odds).toFixed(1)+' → BOATERS '+Number(item.boaters_odds).toFixed(1)+' ('+(item.change_pct>0?'+':'')+item.change_pct+'%)';
    card.append(head,detail);list.appendChild(card);
   });
   results.appendChild(list);
  }else{
   const none=document.createElement('p');none.textContent='共通する買い目にオッズ変動はありません。';none.style.color='#475569';results.appendChild(none);
  }
  return true;
 }catch(error){
  let message=error?.message||String(error);
  try{
   const parsed=JSON.parse(message);
   if(Array.isArray(parsed))message=parsed.map(item=>{
    const loc=Array.isArray(item?.loc)?item.loc.filter(x=>x!=='query'&&x!=='path'&&x!=='body').join(' → '):'';
    return (loc?loc+'：':'')+(item?.msg||JSON.stringify(item));
   }).join(' ／ ');
   else if(parsed&&typeof parsed==='object')message=parsed.detail||parsed.message||JSON.stringify(parsed);
  }catch(_){}
  if(message==='[object Object]')message='サーバーから詳細不明のエラーが返りました。Renderログを確認してください。';
  if(status)status.textContent='照合に失敗しました：'+message;
  return false;
 }
 finally{if(button){button.disabled=false;button.textContent='夜間オッズとリアルタイムオッズを照合';}}
}

function renderOddsFetchProgress(state,detail=''){
 const status=document.getElementById('oddsStatus');
 if(!status)return;
 let panel=document.getElementById('oddsFetchProgress');
 if(!panel){
  panel=document.createElement('div');panel.id='oddsFetchProgress';
  panel.style.cssText='display:none;margin:10px 0;padding:13px 14px;border:1px solid #cbd8ea;border-radius:14px;background:#f4f7fc;color:#183451;contain:layout paint';
  status.parentNode.insertBefore(panel,status);
 }
 if(state==='loading'){
  panel.style.display='block';
  if(panel.dataset.mode!=='loading'){
   panel.dataset.mode='loading';
   panel.innerHTML='<div class="odds-fetch-loading" style="display:flex;align-items:center;gap:12px;color:#183451"><div style="flex:1;min-width:0"><div class="odds-fetch-title" style="display:flex;justify-content:space-between;gap:8px;font-weight:850;font-size:14px;color:#183451"><span>3連単オッズ取得中</span><span>取得確認中</span></div><div style="height:8px;margin-top:9px;background:#dce5f1;border-radius:99px;overflow:hidden"><div class="odds-fetch-indeterminate" style="height:100%;width:35%;background:#168bce;border-radius:99px"></div></div><div class="odds-fetch-detail" data-progress-detail style="font-size:13px;margin-top:8px;color:#344b66;line-height:1.55"></div></div><div class="odds-fetch-loading-ring" aria-hidden="true" style="width:42px;height:42px;flex:0 0 42px;border-radius:50%;border:4px solid #cbd8ea;border-top-color:#168bce;display:grid;place-items:center"><span style="font-size:9px;font-weight:850;color:#183451">取得中</span></div></div>';
  }
  const detailNode=panel.querySelector('[data-progress-detail]');
  if(detailNode)detailNode.textContent=String(detail||'');
 }else{
  const ok=state==='success';
  panel.dataset.mode=state;
  panel.style.display='block';
  panel.innerHTML='<div class="'+(ok?'odds-fetch-success':'odds-fetch-failure')+'" style="display:flex;align-items:center;gap:12px;color:#183451"><div style="flex:1;min-width:0"><div class="odds-fetch-title" style="font-weight:850;font-size:15px;color:#183451">'+(ok?'取得完了':'取得失敗')+'</div><div style="height:9px;margin-top:9px;background:#dce5f1;border-radius:99px;overflow:hidden"><div class="odds-fetch-complete-bar" style="height:100%;width:'+(ok?100:0)+'%;background:'+(ok?'#169b62':'#d14a4a')+';border-radius:99px"></div></div><div class="odds-fetch-detail" data-progress-detail style="font-size:13px;margin-top:8px;color:#344b66;line-height:1.6;overflow-wrap:anywhere"></div></div><div class="odds-fetch-result-icon" aria-label="'+(ok?'取得成功':'取得失敗')+'" style="width:44px;height:44px;flex:0 0 44px;border-radius:50%;border:4px solid '+(ok?'#169b62':'#d14a4a')+';display:grid;place-items:center;font-weight:950;font-size:20px;color:'+(ok?'#08794b':'#b42318')+';background:'+(ok?'#e7f8ef':'#fff0ef')+'">'+(ok?'✓':'!')+'</div></div>';
  const detailNode=panel.querySelector('[data-progress-detail]');
  if(detailNode)detailNode.textContent=String(detail||'');
 }
}
if(!document.getElementById('oddsFetchProgressAnimations')){
 const style=document.createElement('style');style.id='oddsFetchProgressAnimations';
 style.textContent='@keyframes oddsFetchSpin{to{transform:rotate(360deg)}}@keyframes oddsFetchIndeterminate{0%{transform:translate3d(-100%,0,0)}100%{transform:translate3d(300%,0,0)}}@keyframes oddsFetchSuccessPop{0%{opacity:.35;transform:scale(.72)}65%{opacity:1;transform:scale(1.13)}100%{opacity:1;transform:scale(1)}}@keyframes oddsFetchSuccessPulse{0%,100%{box-shadow:0 0 0 0 rgba(22,155,98,0)}50%{box-shadow:0 0 0 7px rgba(22,155,98,.16)}}@keyframes oddsFetchBarFill{0%{width:0}100%{width:100%}}@keyframes oddsFetchPanelIn{0%{opacity:.55;transform:translateY(5px)}100%{opacity:1;transform:translateY(0)}}#oddsFetchProgress,#oddsFetchProgress *{color:#183451;-webkit-text-fill-color:currentColor}.odds-fetch-title{color:#183451!important;-webkit-text-fill-color:#183451!important}.odds-fetch-detail{color:#344b66!important;-webkit-text-fill-color:#344b66!important}.odds-fetch-loading-ring{animation:oddsFetchSpin .9s linear infinite}.odds-fetch-loading-ring span{animation:oddsFetchSpin .9s linear infinite reverse}.odds-fetch-indeterminate{animation:oddsFetchIndeterminate 1.35s cubic-bezier(.4,0,.2,1) infinite alternate;will-change:transform}.odds-fetch-success{animation:oddsFetchPanelIn .24s ease-out both}.odds-fetch-success .odds-fetch-result-icon{animation:oddsFetchSuccessPop .58s cubic-bezier(.2,.8,.2,1) both,oddsFetchSuccessPulse 1.8s ease-in-out 3 .58s,oddsFetchSuccessGlow 2.4s ease-in-out 3.2s infinite}.odds-fetch-success .odds-fetch-complete-bar{animation:oddsFetchBarFill .7s cubic-bezier(.2,.8,.2,1) both}@keyframes oddsFetchSuccessGlow{0%,100%{box-shadow:0 0 0 0 rgba(22,155,98,0);filter:brightness(1)}50%{box-shadow:0 0 0 6px rgba(22,155,98,.13);filter:brightness(1.08)}}@media(prefers-reduced-motion:reduce){.odds-fetch-indeterminate{animation-duration:2.6s!important}.odds-fetch-loading-ring{animation-duration:1.8s!important}.odds-fetch-loading-ring span{animation-duration:1.8s!important}.odds-fetch-success{animation-duration:.35s!important}.odds-fetch-success .odds-fetch-complete-bar{animation-duration:.9s!important}.odds-fetch-success .odds-fetch-result-icon{animation:oddsFetchSuccessGlow 3s ease-in-out 2!important}}';
 document.head.appendChild(style);
}
let officialOddsMonitorTimer=null;
let officialOddsMonitorKey='';
let officialOddsMonitorPrevious=null;
let officialOddsMonitorBusy=false;
let officialOddsMonitorLastRequestKey='';
let officialOddsMonitorLastRequestAt=0;
// Keep the comparison baseline in memory as well as Safari storage. iOS Safari
// may deny or partition localStorage in some browsing contexts.
const officialOddsMovementPreviousByKey=Object.create(null);
function officialOddsMonitorTime(value){
 if(!value)return '未確認';
 const d=new Date(value);
 return Number.isNaN(d.getTime())?String(value):d.toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
}
function startOfficialOddsMonitor(){
 const state=document.getElementById('officialOddsMonitorState');
 const changes=document.getElementById('officialOddsMonitorChanges');
 if(state)state.textContent='公式サイト取得結果の比較待機中（発売中は約60秒ごとに自動取得）';
 if(changes&&!changes.dataset.initialized){
  changes.dataset.initialized='1';
  changes.textContent='公式サイト由来のオッズだけを比較します。BOATERS受信データは比較対象外です。初回取得後、次の取得から上昇・下降を表示します。';
 }
}
function updateOfficialOddsMovement(entries,requestKey,fetchedAt,scratchedBoats=[]){
 const state=document.getElementById('officialOddsMonitorState');
 const changesNode=document.getElementById('officialOddsMonitorChanges');
 if(!changesNode)return;
 const current=Object.fromEntries(entries);
 const storageKey='krestivaOfficialOddsBaseline:'+requestKey;
 let previous=officialOddsMovementPreviousByKey[requestKey]||null;
 if(!previous){
  try{
   const raw=localStorage.getItem(storageKey);
   const parsed=raw?JSON.parse(raw):null;
   if(parsed&&parsed.odds&&typeof parsed.odds==='object')previous=parsed;
  }catch(_){}
 }
 const timestamp=officialOddsMonitorTime(fetchedAt);
 if(!previous){
  changesNode.textContent='比較基準を保存しました。次回の公式取得から、買い目ごとの上昇・下降・変化なしを表示します。';
 }else{
  const increased=[],decreased=[];
  let unchanged=0,added=0;
  for(const [ticket,value] of Object.entries(current)){
   const before=Number(previous.odds[ticket]);
   const after=Number(value);
   if(!Number.isFinite(before)||before<=0){added++;continue;}
   if(after>before)increased.push({ticket,before,after,delta:after-before});
   else if(after<before)decreased.push({ticket,before,after,delta:after-before});
   else unchanged++;
  }
  const changed=[...increased.map(x=>({...x,direction:'上昇'})),...decreased.map(x=>({...x,direction:'下降'}))]
   .sort((a,b)=>Math.abs(b.delta)-Math.abs(a.delta));
  const summary=document.createElement('div');
  summary.style.fontWeight='800';
  summary.textContent='前回公式取得 '+officialOddsMonitorTime(previous.fetchedAt)+' 比較：上昇 '+increased.length+'点／下降 '+decreased.length+'点／変化なし '+unchanged+'点'+(added?'／新規 '+added+'点':'');
  changesNode.replaceChildren(summary);
  if(changed.length){
   const filters=document.createElement('div');
   filters.style.cssText='display:flex;gap:7px;flex-wrap:wrap;margin:10px 0 7px';
   const list=document.createElement('div');
   list.style.marginTop='4px';
   const filterModes=[
    {key:'all',label:'すべて '+changed.length+'点'},
    {key:'up',label:'↑ 上昇 '+increased.length+'点'},
    {key:'down',label:'↓ 下降 '+decreased.length+'点'}
   ];
   const renderFiltered=(mode)=>{
    list.replaceChildren();
    const selected=mode==='up'?changed.filter(x=>x.delta>0):mode==='down'?changed.filter(x=>x.delta<0):changed;
    filters.querySelectorAll('button').forEach(button=>{
     const active=button.dataset.filter===mode;
     button.setAttribute('aria-pressed',String(active));
     button.style.background=active?'#1b8065':'#10283d';
     button.style.borderColor=active?'#54d6a7':'#31516b';
     button.style.color=active?'#ffffff':'#d8e8f7';
    });
    selected.slice(0,15).forEach(item=>{
     const row=document.createElement('div');
     const isUp=item.delta>0;
     row.style.cssText='padding:7px 2px;border-top:1px solid #31516b;display:flex;flex-wrap:wrap;gap:4px 9px;align-items:center';
     const ticket=document.createElement('strong');
     ticket.textContent=item.ticket;
     ticket.style.cssText='min-width:48px;color:#f1f7ff';
     const values=document.createElement('span');
     values.textContent=item.before.toFixed(1)+'倍 → '+item.after.toFixed(1)+'倍';
     const movement=document.createElement('strong');
     movement.textContent=(isUp?'↑ 上昇 ':'↓ 下降 ')+(item.delta>0?'+':'')+item.delta.toFixed(1)+'倍';
     movement.style.color=isUp?'#6ee7b7':'#fca5a5';
     row.append(ticket,values,movement);
     list.appendChild(row);
    });
    if(selected.length>15){
     const more=document.createElement('div');
     more.style.cssText='padding-top:6px;color:#b8c9d9';
     more.textContent='ほか '+(selected.length-15)+'点';
     list.appendChild(more);
    }
    if(!selected.length){
     const none=document.createElement('div');
     none.style.padding='7px 0';
     none.textContent='この区分の変動はありません。';
     list.appendChild(none);
    }
   };
   filterModes.forEach(item=>{
    const button=document.createElement('button');
    button.type='button';
    button.dataset.filter=item.key;
    button.textContent=item.label;
    button.style.cssText='border:1px solid #31516b;border-radius:18px;padding:7px 11px;font-size:13px;font-weight:800;min-height:36px';
    button.addEventListener('click',()=>renderFiltered(item.key));
    filters.appendChild(button);
   });
   changesNode.append(filters,list);
   renderFiltered('all');
  }else{
   const none=document.createElement('div');
   none.style.marginTop='5px';
   none.textContent='前回取得から倍率の変動はありません。';
   changesNode.appendChild(none);
  }
 }
 const nextBaseline={fetchedAt,odds:current};
 officialOddsMovementPreviousByKey[requestKey]=nextBaseline;
 try{localStorage.setItem(storageKey,JSON.stringify(nextBaseline));}catch(_){}
 if(state)state.textContent='公式サイト取得：成功｜最終取得 '+timestamp+'｜比較対象 '+Object.keys(current).length+'/'+expectedTrifectaCount(scratchedBoats)+'点｜次回の自動確認は発売中に約60秒後';
}
async function refreshOfficialOddsMonitor(){
 if(officialOddsMonitorBusy||oddsFetchInProgress)return;
 const panel=document.querySelector('[data-panel="odds"]');
 if(document.visibilityState!=='visible'||!panel||panel.hidden)return;
 const date=(document.getElementById('raceDate')?.value||localDateString()).replaceAll('-','');
 const venue=Number(document.getElementById('venue')?.value||0);
 const race=Number(document.getElementById('race')?.value||0);
 const state=document.getElementById('officialOddsMonitorState');
 const changesNode=document.getElementById('officialOddsMonitorChanges');
 if(!state||!changesNode||!venue||!race)return;
 const key=[date,venue,race].join('|');
 if(officialOddsMonitorKey!==key){officialOddsMonitorKey=key;officialOddsMonitorPrevious=null;changesNode.textContent='レース変更：前回比較データをリセットしました。'}
 const now=Date.now();
 if(officialOddsMonitorLastRequestKey===key&&now-officialOddsMonitorLastRequestAt<5000)return;
 officialOddsMonitorLastRequestKey=key;
 officialOddsMonitorLastRequestAt=now;
 officialOddsMonitorBusy=true;
 try{
  const response=await fetch('/api/odds/background-watch/'+venue+'/'+race,{cache:'no-store'});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
  const lastAttempt=officialOddsMonitorTime(data.last_attempt);
  const lastSuccess=officialOddsMonitorTime(data.last_success||data.fetched_at);
  const error=data.update_error||data.last_error||'';
  const source=String(data.source||data.update_source||'');
  const official=source.startsWith('BOAT RACE公式サイト');
  const watchLabel=data.watching?'登録済み':'未登録';
  const workerNote=data.watching?'サーバー監視登録済み':'監視登録待ち（公式取得後に登録）';
  if(!data.available||!official){
   state.textContent='画面監視：稼働中（60秒ごとに確認）｜対象 '+(venueNames[venue]||'場名不明')+' '+race+'R｜サーバー監視：'+watchLabel+'｜公式サイトの新しい自動取得結果待ち｜最終試行 '+lastAttempt+(error?'｜失敗 '+error:'');
   if(!officialOddsMonitorPrevious)changesNode.textContent='公式サイト由来の新しいスナップショットが届くと、変動した買い目だけ表示します。BOATERS受信データは比較対象にしません。';
   return;
  }
  const odds=data.all_odds&&typeof data.all_odds==='object'?data.all_odds:(data.odds&&typeof data.odds==='object'?data.odds:{});
  const valid={};
  for(const [ticket,value] of Object.entries(odds)){
   if(/^([1-6])-([1-6])-([1-6])$/.test(ticket)&&new Set(ticket.split('-')).size===3&&Number.isFinite(Number(value))&&Number(value)>0)valid[ticket]=Number(value);
  }
  const scratchedBoats=Array.isArray(data.scratched_boats)?data.scratched_boats:[];
  const expectedCount=expectedTrifectaCount(scratchedBoats);
  const scratches=scratchedBoats.join('・');
  const age=data.age_seconds==null?'不明':Math.floor(Number(data.age_seconds))+'秒前';
  state.textContent='画面監視：稼働中（60秒ごと）｜対象 '+(venueNames[venue]||'場名不明')+' '+race+'R｜サーバー監視：'+watchLabel+'｜公式取得：'+Object.keys(valid).length+'/'+expectedCount+'点｜最終成功 '+lastSuccess+'｜最終試行 '+lastAttempt+'｜データ '+age+(scratches?'｜欠場 '+scratches+'号艇':'')+(error?'｜直近エラー '+error:'');
  if(officialOddsMonitorPrevious){
   const prev=officialOddsMonitorPrevious.odds;
   const changed=Object.keys(valid).filter(ticket=>prev[ticket]!=null&&prev[ticket]!==valid[ticket]).map(ticket=>({ticket,from:prev[ticket],to:valid[ticket],delta:valid[ticket]-prev[ticket]}));
   const added=Object.keys(valid).filter(ticket=>prev[ticket]==null);
   if(changed.length){
    changesNode.innerHTML='<strong>前回から変動 '+changed.length+'点</strong><div style="margin-top:5px">'+changed.slice(0,12).map(x=>'<div style="padding:4px 0;border-top:1px solid #31516b"><b>'+x.ticket+'</b>　'+x.from.toFixed(1)+'倍 → <b>'+x.to.toFixed(1)+'倍</b> <span style="color:'+(x.delta<0?'#6ee7b7':'#fbbf24')+'">'+(x.delta>0?'上昇':'下降')+'</span></div>').join('')+'</div>'+(changed.length>12?'<small>ほか '+(changed.length-12)+'点</small>':'');
   }else if(added.length){
    changesNode.textContent='新規取得 '+added.length+'点。既存買い目の倍率変動はありません。';
   }else{
    changesNode.textContent='前回確認からオッズ変動なし。';
   }
  }else{
   changesNode.textContent='比較基準を保存しました。次回の公式取得結果から変動を表示します。';
  }
  officialOddsMonitorPrevious={odds:valid,at:data.fetched_at||data.race_odds_at||null};
 }catch(error){
  state.textContent='画面監視：確認エラー（次回30秒後に再試行）｜'+(error?.message||String(error));
 }finally{officialOddsMonitorBusy=false;}
}
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')refreshOfficialOddsMonitor().catch(()=>{});});
async function loadOdds(skipHeadSelection=false){
  if(oddsFetchInProgress) return false;
  const oddsRequestRaceKey=currentOddsRaceKey();
  const oddsRequestRaceLabel=currentOddsRaceLabel();
  const isOddsRequestCurrent=()=>currentOddsRaceKey()===oddsRequestRaceKey;
  const status=document.getElementById('oddsStatus');
  let oddsStage='初期化';
  oddsFetchInProgress=true;
  renderOddsFetchProgress('loading','Safari連携の保存データを確認しています。');
  try{
    oddsStage='取得状態の初期化';
  currentOddsFresh=false;currentOddsCapturedAt=null;setOddsCapturedAt(null,'取得中');
  // Full-market odds contain all 120 combinations, so odds retrieval must not
  // depend on AI head selection. Keep chosen heads when present; otherwise use all six.
  oddsStage='頭候補の読み取り';
  aiAnalysisPhase='頭候補・オッズ確認';
  let selected=getHeads();
  if(!selected.length)selected=[1,2,3,4,5,6];
  oddsStage='レース情報の読み取り';
  const watchVenue=Number(document.getElementById('venue').value);
  const watchRace=Number(document.getElementById('race').value);
  const watchDate=(document.getElementById('raceDate').value||localDateString()).replaceAll('-','');
  // Show progress immediately; a stalled monitor-registration request must not block odds retrieval.
  status.textContent='サーバーから3連単オッズを自動取得中...';
  // Monitoring is best-effort; register it without delaying the primary odds request.
  fetch('/api/odds/background-watch',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({date:watchDate,venue:watchVenue,race_no:watchRace,heads:selected})
  }).catch(()=>{});
  const params=new URLSearchParams();
  selected.forEach(h=>params.append('heads',String(h)));
  params.set('race_date',watchDate);
  const isHistoricalOdds=watchDate<localDateString().replaceAll('-','');
    oddsStage='Safari保存済みオッズの確認';
    renderOddsFetchProgress('loading','保存済みの120点データを照合中…');
    const venue=encodeURIComponent(document.getElementById('venue').value);
    const raceNo=encodeURIComponent(document.getElementById('race').value);
    let data=null;
    let serverError='サーバー自動取得で有効な3連単オッズを確認できませんでした。';
    // Prefer a complete, fresh snapshot already imported from the user's real
    // Safari/BOATERS session. This avoids waiting through cloud-hosted upstream
    // requests (BOATERS 403, official-site blocks and mirror timeouts).
    const bridgeResponse=await fetch('/api/odds/safari-import/'+venue+'/'+raceNo+'?'+params.toString(),{cache:'no-store'});
    const bridgeData=await bridgeResponse.json();
    if(!isOddsRequestCurrent())return false;
    const historicalSnapshot=isHistoricalOdds && bridgeData.historical===true && bridgeData.freshness==='historical';
    const closingOdds=bridgeData.odds_phase==='closing' || bridgeData.freshness==='closing';
    const bridgeAllOdds=bridgeData.all_odds&&typeof bridgeData.all_odds==='object'?bridgeData.all_odds:{};
    const bridgeCount=Object.keys(bridgeAllOdds).filter(ticket=>/^([1-6])-([1-6])-([1-6])$/.test(ticket)&&new Set(ticket.split('-')).size===3&&Number.isFinite(Number(bridgeAllOdds[ticket]))&&Number(bridgeAllOdds[ticket])>=1).length;
    const bridgeScratches=Array.isArray(bridgeData.scratched_boats)?bridgeData.scratched_boats.map(Number).filter(n=>Number.isInteger(n)&&n>=1&&n<=6):[];
    let bridgeExpectedCount=0;
    for(let a=1;a<=6;a++)for(let b=1;b<=6;b++)for(let c=1;c<=6;c++){
      if(a!==b&&a!==c&&b!==c&&!bridgeScratches.includes(a)&&!bridgeScratches.includes(b)&&!bridgeScratches.includes(c))bridgeExpectedCount++;
    }
    const bridgeUsable=bridgeResponse.ok&&bridgeData.available&&bridgeCount===bridgeExpectedCount&&
      (historicalSnapshot||closingOdds||(bridgeData.freshness==='fresh'&&Number(bridgeData.age_seconds)<=180));
    if(bridgeUsable){
      data=bridgeData;
      currentOddsFresh=!historicalSnapshot&&!closingOdds;
      currentOddsCapturedAt=bridgeData.captured_at||bridgeData.fetched_at||null;
      setOddsCapturedAt(currentOddsCapturedAt,historicalSnapshot?'過去データ・分析専用':(closingOdds?'締切時オッズ':'取得確認時刻'));
    }else{
      serverError=bridgeData.warning||'Safari連携に新しい有効オッズがありません。';
    }
    // Keep the Safari return path fast: cloud providers are checked independently
    // by the background worker and must not delay this user-facing response.
    if(!data){
      // A stale Safari snapshot must not block a fresh official-site result.
      // Fall back to the server's independently validated official odds endpoint.
      try{
        oddsStage='公式サイトの最新オッズを確認';
        renderOddsFetchProgress('loading','Safari保存データが古いため、公式サイトから最新オッズを確認しています。');
        const officialResponse=await fetch('/api/odds/official/'+venue+'/'+raceNo,{cache:'no-store'});
        const officialData=await officialResponse.json();
        if(!isOddsRequestCurrent())return false;
        const officialOdds=officialData.all_odds&&typeof officialData.all_odds==='object'?officialData.all_odds:(officialData.odds&&typeof officialData.odds==='object'?officialData.odds:{});
        const officialScratches=Array.isArray(officialData.scratched_boats)?officialData.scratched_boats.map(Number).filter(n=>Number.isInteger(n)&&n>=1&&n<=6):[];
        const officialExpected=expectedTrifectaCount(officialScratches);
        const officialCount=Object.keys(officialOdds).filter(ticket=>/^([1-6])-([1-6])-([1-6])$/.test(ticket)&&new Set(ticket.split('-')).size===3&&Number.isFinite(Number(officialOdds[ticket]))&&Number(officialOdds[ticket])>0).length;
        if(officialResponse.ok&&officialData.available&&officialData.official_only&&String(officialData.source||'').startsWith('BOAT RACE公式サイト')&&officialCount===officialExpected){
          data={...officialData,all_odds:officialOdds,odds:officialOdds,priced_ticket_count:officialCount,candidate_count:officialExpected,missing_odds_count:0,freshness:'fresh',age_seconds:0,source:'公式サイト（サーバー直接取得）',race_odds_time_kind:'captured'};
          currentOddsFresh=true;
          currentOddsCapturedAt=officialData.fetched_at||new Date().toISOString();
          setOddsCapturedAt(currentOddsCapturedAt,'公式サイト取得確認時刻');
        }else{
          serverError=officialData.detail||officialData.warning||'公式サイトの最新オッズも有効点数を確認できませんでした。';
        }
      }catch(officialFallbackError){
        serverError=officialFallbackError?.message||String(officialFallbackError);
      }
    }
    if(!data){
      throw new Error('最新オッズ未確認：'+serverError+'。Safari保存データが古い場合はBOATERSで「オッズ取込」を実行してください。');
    }
    // Safari import already returns the effective snapshot, including a
    // separately preserved closing snapshot. Avoid a duplicate GET on this fast path.
    if(!isHistoricalOdds&&!String(data.source||'').includes('Safari')){
      try{
        const phaseResponse=await fetch('/api/odds/safari-import/'+venue+'/'+raceNo+'?'+params.toString(),{cache:'no-store'});
        const phaseData=await phaseResponse.json();
        if(!isOddsRequestCurrent())return false;
        const phaseOdds=phaseData.all_odds||phaseData.odds||{};
        const phaseCount=Object.keys(phaseOdds).length;
        const phaseExpected=expectedTrifectaCount(phaseData.scratched_boats);
        if(phaseResponse.ok&&phaseData.available&&(phaseData.odds_phase==='closing'||phaseData.freshness==='closing')&&phaseCount===phaseExpected){
          data=phaseData;
          currentOddsFresh=false;
          currentOddsCapturedAt=phaseData.captured_at||phaseData.fetched_at||null;
          setOddsCapturedAt(currentOddsCapturedAt,'締切時オッズ');
        }
      }catch(_closingSnapshotError){}
    }
    // Render all 120 combinations separately from the selected RIDE SIDE tickets.
    if(!isOddsRequestCurrent())return false;
    renderOddsBoard(data.all_odds||data.odds||{},data);
    const lines=Object.entries(data.odds||{}).map(([ticket,odd])=>ticket+'='+odd);
    if(!lines.length&&Object.keys(data.all_odds||{}).length) lines.push(...Object.entries(data.all_odds).map(([ticket,odd])=>ticket+'='+odd));
    if(!lines.length) throw new Error('欠場艇を除いた対象買い目のオッズが取得できませんでした');
    document.getElementById('odds').value=lines.join('\n');
    // Keep the complete 120-combination market in the board; data.odds may
    // contain only the currently selected candidate subset.
    renderOddsBoard(data.all_odds||data.odds||{},data);
    const usableTotal=Object.keys(data.all_odds||data.odds||{}).length;
    const scratchLabel=Array.isArray(data.scratched_boats)&&data.scratched_boats.length?'／欠場艇 '+data.scratched_boats.join('・')+'号艇':'／欠場艇なし';
    const expectedTotal=expectedTrifectaCount(data.scratched_boats);
    const totalLine='有効オッズ取得：'+usableTotal+'/'+expectedTotal+'点'+scratchLabel+'。';
    // Show the validated odds result immediately; monitoring/status calls below are non-critical.
    renderOddsFetchProgress('success',oddsRequestRaceLabel+'｜有効オッズ '+usableTotal+' / '+expectedTotal+'点を確認しました。');
    startOfficialOddsMonitor();
    const immediateMonitorState=document.getElementById('officialOddsMonitorState');
    if(immediateMonitorState)immediateMonitorState.textContent='画面監視：稼働中（60秒ごと）｜対象 '+(venueNames[watchVenue]||'場名不明')+' '+watchRace+'R｜取得完了・監視状態を確認中です。';
    const ageLabel=data.age_seconds!=null&&Number.isFinite(Number(data.age_seconds))?'／BOATERS更新から '+Math.floor(Number(data.age_seconds)/60)+'分'+(Number(data.age_seconds)%60)+'秒':'';
    const freshnessLabel=data.freshness==='stale_or_unknown'?'【古い可能性あり・投票判断に使わないでください】':'';
    const sourceTime=data.race_odds_at?((data.race_odds_time_kind==='provider'?'BOATERS配信元更新 ':'BOATERS画面取得確認 ')+data.race_odds_at+'／KRESTIVA受信 '+(data.fetched_at||'不明')):'BOATERS更新時刻未確認／KRESTIVA受信 '+(data.fetched_at||'不明');
    let backgroundNote='';
    const safariImported=String(data.source||'').includes('Safari');
    if(safariImported){
      // The validated Safari snapshot is already visible. Never wait for optional monitor APIs.
      backgroundNote='【Safari連携：受信データを表示中（'+usableTotal+'/'+expectedTotal+'通り'+scratchLabel+'）】【サーバー監視：バックグラウンド登録】';
    }
    const monitorState=document.getElementById('officialOddsMonitorState');
    if(monitorState)monitorState.textContent='画面監視：稼働中（60秒ごと）｜対象 '+(venueNames[venue]||'場名不明')+' '+raceNo+'R｜公式オッズ取得を確認しました。';
    status.textContent=totalLine+' KRESTIVA AI対象：'+data.priced_ticket_count+'/'+data.candidate_count+'点。'+sourceTime+'／'+data.source+ageLabel+freshnessLabel+'。対象未取得 '+data.missing_odds_count+'点。'+backgroundNote+' '+data.warning;
    // Optional monitoring is deliberately detached from the user-facing odds result.
    // A slow status endpoint must not make a successful 120-point retrieval feel slow.
    (async()=>{
      if(!safariImported){
        try{
          const monitorResponse=await fetch('/api/odds/background-watch/'+venue+'/'+raceNo,{cache:'no-store'});
          if(monitorResponse.ok){
            const monitor=await monitorResponse.json();
            if(!isOddsRequestCurrent())return;
            const fullOdds=monitor.odds&&typeof monitor.odds==='object'?monitor.odds:{};
            const fullOddsCount=Object.keys(fullOdds).filter(ticket=>/^([1-6])-([1-6])-([1-6])$/.test(ticket)&&Number.isFinite(Number(fullOdds[ticket]))&&Number(fullOdds[ticket])>0).length;
            const fullOddsFresh=monitor.freshness==='fresh'&&Number(monitor.age_seconds)<=180&&fullOddsCount===120;
            if(fullOddsFresh&&data.odds_phase!=='closing'){
              renderOddsBoard(fullOdds);
              const boardInfo=document.getElementById('oddsBoardInfo');
              if(boardInfo)boardInfo.textContent=currentOddsRaceLabel()+'｜BOATERS最新120点';
            }
            const attempt=monitor.last_attempt?'／自動更新最終試行 '+monitor.last_attempt:'／自動更新試行時刻なし';
            const success=monitor.last_success?'／自動更新最終成功 '+monitor.last_success:'／サーバー側の新規更新成功なし';
            const error=monitor.update_error||monitor.last_error;
            backgroundNote='【サーバー監視：'+(monitor.watching?'登録済み':'未登録')+attempt+success+(error?'／失敗理由 '+error:'')+'】';
          }
        }catch(_monitorError){backgroundNote='【サーバー監視状態を取得できません】';}
      }
      try{
        const workerResponse=await fetch('/api/odds/worker-status',{cache:'no-store'});
        if(workerResponse.ok){
          const worker=await workerResponse.json();
          if(!isOddsRequestCurrent())return;
          const workerLabel=worker.running?'稼働中':'停止中';
          const workerCounts='試行 '+Number(worker.attempted||0)+'／保存 '+Number(worker.saved||0)+'／失敗 '+Number(worker.failed||0);
          const workerError=worker.last_error?'／直近失敗 '+worker.last_error:'';
          backgroundNote+='【締切前自動取得ワーカー：'+workerLabel+'／'+workerCounts+workerError+'】';
        }
      }catch(_workerStatusError){backgroundNote+='【締切前自動取得ワーカー状態：未確認】';}
      if(isOddsRequestCurrent())status.textContent=totalLine+' KRESTIVA AI対象：'+data.priced_ticket_count+'/'+data.candidate_count+'点。'+sourceTime+'／'+data.source+ageLabel+freshnessLabel+'。対象未取得 '+data.missing_odds_count+'点。'+backgroundNote+' '+data.warning;
    })().catch(()=>{});
    // Display the complete 120-combination market, not only the AI candidate subset.
    renderOddsBoard(data.all_odds||data.odds||{});
    return true;
  }catch(e){
    if(!isOddsRequestCurrent())return false;
    currentOddsFresh=false;currentOddsCapturedAt=null;setOddsCapturedAt(null,'取得失敗');
    const oddsInput=document.getElementById('odds');
    if(oddsInput)oddsInput.value='';
    renderOddsFetchProgress('error',oddsRequestRaceLabel+'｜オッズデータを確認できませんでした。再取得してください。');
    if(status)status.textContent='最新オッズ未確認（'+oddsStage+'）：'+(e?.message||String(e))+'。古いオッズは消去しました。資金配分には使用できません。';
    return false;
  }finally{
    oddsFetchInProgress=false;
    if(document.visibilityState==='visible')setTimeout(()=>refreshOfficialOddsMonitor().catch(()=>{}),0);
  }
}


/* Race detail subpanels: explicit loaders used by the integrated mobile tabs. */
async function loadSelectedRaceOdds(force=false){
 const status=document.getElementById('krRaceOddsStatus');
 const target=document.getElementById('krRaceOddsContent');
 const board=document.getElementById('oddsBoard');
 const venue=Number(document.getElementById('venue')?.value||0);
 const race=Number(document.getElementById('race')?.value||0);
 const requestRaceKey=currentOddsRaceKey();
 if(!target||!status)return false;
 if(venue<1||venue>24||race<1||race>12){status.textContent='開催場・レース番号を選択してください。';return false;}
 status.textContent='選択中レースのオッズを確認しています…';
 target.textContent='オッズを取得中…';
 try{
  const ok=await loadOdds(true);
  if(currentOddsRaceKey()!==requestRaceKey)return false;
  if(board&&board.innerHTML.trim()){
   target.innerHTML=board.innerHTML;
   target.querySelectorAll('button').forEach(button=>button.remove());
  }else target.textContent='';
  if(ok){
   status.textContent=document.getElementById('oddsStatus')?.textContent||'オッズを表示しました。';
   if(!target.textContent.trim()&&!target.querySelector('*'))target.textContent='有効なオッズ表示がありません。';
   return true;
  }
  status.textContent=document.getElementById('oddsStatus')?.textContent||'最新オッズを取得できませんでした。';
  return false;
 }catch(error){
  status.textContent='オッズ取得失敗：'+(error?.message||String(error));
  return false;
 }
}
window.loadSelectedRaceOdds=loadSelectedRaceOdds;

async function loadSelectedRaceResult(force=false){
 const status=document.getElementById('krRaceResultStatus');
 const target=document.getElementById('krRaceResultContent');
 const date=String(document.getElementById('raceDate')?.value||localDateString()).replace(/-/g,'');
 const venue=Number(document.getElementById('venue')?.value||0);
 const race=Number(document.getElementById('race')?.value||0);
 if(!target||!status)return false;
 if(!/^\d{8}$/.test(date)||venue<1||venue>24||race<1||race>12){status.textContent='開催日・競艇場・レース番号を確認してください。';return false;}
 status.textContent='確定結果を取得しています…';
 target.textContent='結果を確認中…';
 try{
  const response=await fetch('/api/result/'+date+'/'+venue+'/'+race,{cache:'no-store',headers:{'Accept':'application/json'}});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
  target.replaceChildren();
  const order=Array.isArray(data.finish_order)?data.finish_order:[];
  const payouts=data.payouts&&typeof data.payouts==='object'?data.payouts:{};
  const trifecta=Array.isArray(payouts.trifecta)?payouts.trifecta:[];
  const heading=document.createElement('p');
  heading.textContent=order.length?'着順：'+order.join(' - '):'着順データは未掲載です。';
  target.appendChild(heading);
  if(trifecta.length){
   const title=document.createElement('h3');title.textContent='3連単 払戻';target.appendChild(title);
   trifecta.forEach(item=>{
    const row=document.createElement('p');
    if(item&&typeof item==='object'){
     const combination=item.combination||item.ticket||item.result||[item.first,item.second,item.third].filter(v=>v!=null).join('-');
     const payout=item.payout??item.amount??item.return??'—';
     row.textContent=String(combination||'組合せ不明')+'　'+String(payout)+(String(payout).includes('円')?'':'円')+(item.popularity?'（'+item.popularity+'番人気）':'');
    }else row.textContent=String(item);
    target.appendChild(row);
   });
   status.textContent=(data.source||'結果データ')+'から取得しました。'+(data.warning||'');
  }else{
   const note=document.createElement('p');
   note.textContent=data.warning||data.note||'確定結果はまだ公開されていません。';
   target.appendChild(note);
   status.textContent='結果データを確認しました。確定結果が未公開、または取得元にありません。';
  }
  if(data.received_at){const time=document.createElement('small');time.textContent='取得時刻：'+data.received_at;target.appendChild(time);}
  return true;
 }catch(error){
  status.textContent='結果取得失敗：'+(error?.message||String(error));
  target.textContent=status.textContent;
  return false;
 }
}
window.loadSelectedRaceResult=loadSelectedRaceResult;

async function refreshOddsFromAiQuickNav(){
 const button=document.getElementById('aiQuickRefreshOddsButton');
 if(button?.disabled)return false;
 if(button){button.disabled=true;button.textContent='オッズ確認中…';}
 try{
  const ok=await refreshOfficialOddsNow();
  if(button)button.textContent=ok?'最新オッズ反映済み ✓':'オッズ未取得・再確認';
  return ok;
 }catch(error){
  if(button)button.textContent='オッズ未取得・再確認';
  return false;
 }finally{
  if(button)button.disabled=false;
 }
}

async function refreshApifyOddsNow(){
  const button=document.getElementById('applyApifyOddsButton');
  const status=document.getElementById('oddsStatus');
  const tokenInput=document.getElementById('historicalApifyToken');
  const token=String(tokenInput?.value||'').trim();
  const date=String(document.getElementById('raceDate')?.value||localDateString()).replace(/-/g,'');
  const venue=Number(document.getElementById('venue')?.value||0);
  const race=Number(document.getElementById('race')?.value||0);
  const today=localDateString().replace(/-/g,'');
  if(oddsFetchInProgress){
    if(status)status.textContent='オッズ確認中です。完了してからもう一度押してください。';
    return false;
  }
  if(date!==today){
    if(status)status.textContent='選択中の日付は過去日です。過去オッズは検証表示専用のため、ライブオッズ・資金配分には反映できません。今日の日付を選んでください。';
    return false;
  }
  if(!token){
    if(status)status.textContent='Apify取込用トークンを「過去オッズ取得テスト（Apify）」欄に入力してから押してください。';
    document.getElementById('historicalApifyToken')?.focus();
    return false;
  }
  if(!Number.isInteger(venue)||venue<1||venue>24||!Number.isInteger(race)||race<1||race>12){
    if(status)status.textContent='開催場・レースを確認してください。';
    return false;
  }
  if(button){button.disabled=true;button.textContent='Apifyから再取得中…';}
  if(status)status.textContent='Apifyから選択中レースの最新3連単オッズ120点を取得し直しています…';
  try{
    const response=await fetch('/api/odds/apify-import',{method:'POST',cache:'no-store',
      headers:{'Content-Type':'application/json','x-apify-import-token':token},
      body:JSON.stringify({date,venue,race_no:race})});
    const data=await response.json();
    if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
    if(data.preview_only===true){
      throw new Error('過去日のオッズは検証専用です。投票用オッズには反映できません。');
    }
    if(data.accepted!==true||data.date!==date||Number(data.priced_ticket_count)!==120){
      throw new Error('Apifyの最新120点を確認できませんでした（受信 '+String(data.priced_ticket_count??0)+' 点）。');
    }
    if(status)status.textContent='Apifyで120点を取得・保存しました。画面への反映を確認しています…';
    let loaded=false;
    for(let attempt=1;attempt<=5;attempt++){
      loaded=await loadOdds(true);
      if(loaded)break;
      if(attempt<5)await new Promise(resolve=>setTimeout(resolve,700));
    }
    if(!loaded)throw new Error('Apifyの120点は保存されましたが、画面反映を確認できませんでした。少し待って再度押してください。');
    if(status)status.textContent='Apifyの最新120点を取得し直し、オッズ一覧へ反映しました。取得時刻と点数を確認してください。';
    return true;
  }catch(error){
    if(status)status.textContent='Apify再取得・反映に失敗しました：'+(error?.message||String(error))+'。古いオッズは資金配分に使用しないでください。';
    return false;
  }finally{
    if(button){button.disabled=false;button.textContent='Apify取得オッズを再反映';}
  }
}

async function refreshOddsNow(){
  const button=document.getElementById('checkLatestOddsButton');
  const status=document.getElementById('oddsStatus');
  if(oddsFetchInProgress)return false;
  if(button){button.disabled=true;button.textContent='確認中…';}
  if(status)status.textContent='最新オッズを確認中です。欠場艇を除いた全組合せと取得時刻を検証しています…';
  try{
    const ok=await loadOdds(true);
    if(ok&&status){
      const time=currentOddsCapturedAt?formatOddsTimestamp(currentOddsCapturedAt):'時刻不明';
      status.textContent+=' 最新確認操作：'+time;
    }
    return ok;
  }catch(error){
    if(status)status.textContent='最新オッズの確認に失敗しました：'+(error?.message||String(error))+'。資金配分には使用しないでください。';
    return false;
  }finally{
    if(button){button.disabled=false;button.textContent='受信した最新120点を反映';}
  }
}

async function refreshOfficialOddsNow(){
 const button=document.getElementById('officialOddsFetchButton');
 const status=document.getElementById('oddsStatus');
 const date=(document.getElementById('raceDate')?.value||localDateString()).replace(/-/g,'');
 const today=localDateString().replace(/-/g,'');
 const venue=Number(document.getElementById('venue')?.value||0);
 const race=Number(document.getElementById('race')?.value||0);
 const requestKey=date+'-'+venue+'-'+race;
 const stillSelected=()=>requestKey===currentOddsRaceKey();
 if(oddsFetchInProgress){
  if(officialOddsRequestKey!==requestKey)officialOddsAbortController?.abort();
  if(status)status.textContent='選択中レースの取得処理を切り替えています…';
  return false;
 }
 if(date!==today){if(status)status.textContent='公式ライブオッズは本日分のみ取得できます。過去分は検証専用です。';return false;}
 if(!Number.isInteger(venue)||venue<1||venue>24||!Number.isInteger(race)||race<1||race>12){if(status)status.textContent='開催場・レースを選択してください。';return false;}
 const requestStartedAt=performance.now();
 const controller=new AbortController();
 officialOddsAbortController=controller;
 officialOddsRequestKey=requestKey;
 oddsFetchInProgress=true;
 if(button){button.disabled=true;button.textContent='公式サイトから取得中…';}
 if(status)status.textContent='公式オッズ取得中：'+String(venue).padStart(2,'0')+'｜'+(venueNames[venue]||'')+' '+race+'R';
 try{
  const response=await fetch('/api/odds/official/'+encodeURIComponent(venue)+'/'+encodeURIComponent(race),{cache:'no-store',signal:controller.signal,headers:{'Accept':'application/json'}});
  const data=await response.json().catch(()=>({}));
  if(!stillSelected())return false;
  if(!response.ok||data.available!==true||data.official_only!==true)throw new Error(data.detail||'公式オッズを取得できませんでした。');
  const odds=data.all_odds||data.odds||{};
  const entries=Object.entries(odds).filter(([ticket,value])=>/^([1-6])-([1-6])-([1-6])$/.test(ticket)&&new Set(ticket.split('-')).size===3&&Number.isFinite(Number(value))&&Number(value)>=1);
  const scratchedBoats=Array.isArray(data.scratched_boats)?data.scratched_boats.map(Number).filter(n=>Number.isInteger(n)&&n>=1&&n<=6):[];
  const expectedCount=expectedTrifectaCount(scratchedBoats);
  if(entries.length!==expectedCount)throw new Error('公式オッズの有効点数が一致しません（'+entries.length+'/'+expectedCount+'点・欠場 '+(scratchedBoats.join(',')||'なし')+'）。');
  if(!stillSelected())return false;
  updateOfficialOddsMovement(entries,requestKey,data.fetched_at||new Date().toISOString(),scratchedBoats);
  currentOddsFresh=data.odds_status!=='closing';
  currentOddsCapturedAt=data.fetched_at||null;
  setOddsCapturedAt(currentOddsCapturedAt,data.odds_status==='closing'?'締切時オッズ':'公式サイト取得時刻');
  renderOddsBoard(Object.fromEntries(entries),data);
  const lines=entries.map(([ticket,value])=>ticket+'='+value);
  const input=document.getElementById('odds');if(input)input.value=lines.join('\n');
  const elapsedSeconds=((performance.now()-requestStartedAt)/1000).toFixed(1);
  if(status)status.textContent='✓ '+(venueNames[venue]||'場名不明')+' '+race+'R 公式オッズ取得成功：'+entries.length+'/'+expectedCount+'点｜所要 '+elapsedSeconds+'秒'+(scratchedBoats.length?'（欠場 '+scratchedBoats.join(',')+'号艇を除外）':'')+'｜取得元 '+data.source+'｜取得 '+(data.fetched_at||'時刻不明')+(Number.isFinite(Number(data.official_http_seconds))?'｜通信 '+Number(data.official_http_seconds).toFixed(2)+'秒':'')+(Number.isFinite(Number(data.official_parse_seconds))?'｜解析 '+Number(data.official_parse_seconds).toFixed(2)+'秒':'')+(data.race_odds_at?'｜公式更新 '+data.race_odds_at:'')+(data.official_pc_error?'｜PC版失敗後、スマホ版で取得':'');
  return true;
 }catch(error){
  if(!stillSelected()||error?.name==='AbortError')return false;
  if(status)status.textContent='公式オッズ取得失敗：'+(error?.message||String(error))+'。選択中の場・レースは保持しています。BOATERS受信データとは別扱いです。';
  return false;
 }finally{
  if(officialOddsAbortController===controller){
   officialOddsAbortController=null;
   officialOddsRequestKey='';
   oddsFetchInProgress=false;
   if(button){button.disabled=false;button.textContent='公式オッズを取得（PC→スマホ）';}
  }
 }
}

function scheduleSelectedOfficialOddsFetch(reason='選択変更'){
 if(document.getElementById('oddsMode')?.value!=='auto')return;
  const date=(document.getElementById('raceDate')?.value||localDateString()).replaceAll('-','');
  if(date!==localDateString().replaceAll('-',''))return;
  const venue=Number(document.getElementById('venue')?.value||0);
  const race=Number(document.getElementById('race')?.value||0);
  if(!Number.isInteger(venue)||venue<1||venue>24||!Number.isInteger(race)||race<1||race>12)return;
 if(selectedOfficialOddsTimer)clearTimeout(selectedOfficialOddsTimer);
 const nextKey=currentOddsRaceKey();
 if(oddsFetchInProgress&&officialOddsRequestKey!==nextKey)officialOddsAbortController?.abort();
 const status=document.getElementById('oddsStatus');
 if(status)status.textContent='選択中レースを同期中：'+currentOddsRaceLabel()+'｜公式オッズを自動取得します…';
 selectedOfficialOddsTimer=setTimeout(()=>{
  selectedOfficialOddsTimer=null;
   if(nextKey!==currentOddsRaceKey())return;
  if(oddsFetchInProgress){scheduleSelectedOfficialOddsFetch(reason);return;}
  refreshOfficialOddsNow();
 },700);
}

function currentOddsRaceKey(){
 const date=(document.getElementById('raceDate')?.value||localDateString()).replaceAll('-','');
 const venue=Number(document.getElementById('venue')?.value||0);
 const race=Number(document.getElementById('race')?.value||1);
 return date+'-'+venue+'-'+race;
}
function currentOddsRaceLabel(){
 const date=(document.getElementById('raceDate')?.value||localDateString()).replaceAll('-','');
 const venue=Number(document.getElementById('venue')?.value||0);
 const race=Number(document.getElementById('race')?.value||1);
 const dateText=date.length===8?date.slice(0,4)+'/'+date.slice(4,6)+'/'+date.slice(6,8):date;
 return dateText+'｜'+(venueNames[venue]||('場コード'+venue))+' '+race+'R';
}
function readOddsMemos(){
 const all={};
 try{Object.assign(all,JSON.parse(localStorage.getItem('krestivaOddsMemos')||'{}')||{})}catch(_){}
 // Race-scoped compact records take precedence over the legacy all-races blob.
 try{
  for(let i=0;i<localStorage.length;i++){
   const key=localStorage.key(i);
   if(!key||!key.startsWith('krestivaOddsMemoRace:'))continue;
   const raceKey=key.slice('krestivaOddsMemoRace:'.length);
   try{all[raceKey]=JSON.parse(localStorage.getItem(key)||'[]')}catch(_){}
  }
 }catch(_){}
 try{
  for(let i=0;i<sessionStorage.length;i++){
   const key=sessionStorage.key(i);
   if(!key||!key.startsWith('krestivaOddsMemoRace:'))continue;
   const raceKey=key.slice('krestivaOddsMemoRace:'.length);
   // Newest session fallback must override an older localStorage copy.
   try{all[raceKey]=JSON.parse(sessionStorage.getItem(key)||'[]')}catch(_){}
  }
 }catch(_){}
 return all;
}
function writeOddsMemoRace(raceKey,rows){
 const compact=dedupeOddsMemoRows(rows).map(item=>({
  ticket:ticketText(item),odds:Number.isFinite(Number(item?.odds))&&Number(item.odds)>0?Number(item.odds):null,
  amount:Math.max(0,Number(item?.amount)||0),source:String(item?.source||'買い目メモ'),
  oddsCapturedAt:item?.oddsCapturedAt||null
 }));
 const storageKey='krestivaOddsMemoRace:'+raceKey;
 const payload=JSON.stringify(compact);
 try{
  localStorage.setItem(storageKey,payload);
  return {ok:true,temporary:false,count:compact.length};
 }catch(localError){
  try{
   sessionStorage.setItem(storageKey,payload);
   return {ok:true,temporary:true,count:compact.length,warning:'端末の保存容量が不足したため、このタブを開いている間だけ一時保存しました。'};
  }catch(sessionError){
   throw new Error('端末の保存容量不足で保存できません（localStorage: '+(localError?.name||'error')+' / sessionStorage: '+(sessionError?.name||'error')+'）。Safariのサイトデータ容量を確認してください。');
  }
 }
}
async function persistOddsMemoRaceToServer(raceKey,rows,combinedOdds=null){
 const parts=String(raceKey||'').split('-');
 if(parts.length!==3)throw new Error('保存対象のレースキーが正しくありません。');
 const [date,venue,race]=parts;
 const tickets=dedupeOddsMemoRows(rows).map(item=>({
  ticket:normalizeTicketKey(ticketText(item)),
  amount:Math.max(0,Number(item?.amount)||0),
  odds:Number.isFinite(Number(item?.odds))&&Number(item.odds)>0?Number(item.odds):null,
  source:String(item?.source||'買い目メモ'),
  oddsCapturedAt:item?.oddsCapturedAt||null
 }));
 const response=await fetch('/api/funds/memo/'+encodeURIComponent(date)+'/'+encodeURIComponent(venue)+'/'+encodeURIComponent(race),{
  method:'PUT',headers:{'Content-Type':'application/json'},cache:'no-store',
  body:JSON.stringify({tickets,combinedOdds})
 });
 const data=await response.json().catch(()=>({}));
 if(!response.ok||data.saved!==true)throw new Error(data.detail||'サーバーへの買い目メモ保存に失敗しました。');
 if(!Array.isArray(data.tickets)||data.tickets.length!==tickets.length)throw new Error('サーバー保存後の点数確認に失敗しました。');
 return data;
}
async function migrateSessionOddsMemosToServer(){
 const keys=[];
 try{
  for(let i=0;i<sessionStorage.length;i++){
   const key=sessionStorage.key(i);
   if(key&&key.startsWith('krestivaOddsMemoRace:'))keys.push(key);
  }
 }catch(_){return {migrated:0,failed:0};}
 let migrated=0,failed=0;
 for(const storageKey of keys){
  const raceKey=storageKey.slice('krestivaOddsMemoRace:'.length);
  try{
   const rows=JSON.parse(sessionStorage.getItem(storageKey)||'[]');
   if(!Array.isArray(rows)||!rows.length)continue;
   await persistOddsMemoRaceToServer(raceKey,rows,memoCombinedOdds(rows));
   migrated++;
  }catch(error){
   failed++;
   console.warn('KRESTIVA_SESSION_MEMO_MIGRATION_FAILED',raceKey,error?.message||error);
  }
 }
 const status=document.getElementById('oddsMemoUpdated')||document.getElementById('oddsStatus');
 if(status&&(migrated||failed))status.textContent='一時保存メモのサーバー移行：成功 '+migrated+'件／失敗 '+failed+'件';
 return {migrated,failed};
}
// Recover Safari session-only memo rows to the persistent database after a page reload.
setTimeout(()=>migrateSessionOddsMemosToServer().catch(error=>console.warn('KRESTIVA_SESSION_MEMO_MIGRATION_FAILED',error)),1200);
async function loadOddsMemoRaceFromServer(date,venue,race){
 const dateKey=String(date||'').replaceAll('-','');
 const response=await fetch('/api/funds/memo/'+encodeURIComponent(dateKey)+'/'+encodeURIComponent(venue)+'/'+encodeURIComponent(race),{cache:'no-store'});
 const data=await response.json().catch(()=>({}));
 if(!response.ok)throw new Error(data.detail||'サーバーから買い目メモを読み込めませんでした。');
 return data.found?data:null;
}
async function persistFundAllocationAfterDistribution(){
 try{
  const saved=await persistCurrentFundMemoToServer();
  const status=document.getElementById('fundStakeSignal');
  if(status&&saved)status.textContent='資金配分メモをサーバーに保存しました（公式購入記録には未登録）。実際に購入した場合は「購入記録を保存」してください。';
  return saved;
 }catch(error){
  const status=document.getElementById('fundStakeSignal');
  if(status)status.textContent='資金配分の自動保存に失敗しました：'+(error?.message||String(error));
  console.error('KRESTIVA_FUND_ALLOCATION_SAVE_FAILED',error);
  return false;
 }
}
async function persistCurrentFundMemoToServer(){
 const date=document.getElementById('fundDate')?.value||'';
 const venue=Number(document.getElementById('fundVenue')?.value||0);
 const race=Number(document.getElementById('fundRace')?.value||0);
 if(!date||venue<1||venue>24||race<1||race>12)return false;
 const rows=fundRows().filter(row=>/^([1-6])-([1-6])-([1-6])$/.test(row.ticket));
 const combined=Number(document.getElementById('fundOdds')?.value||0)||null;
 const raceKey=date.replaceAll('-','')+'-'+venue+'-'+race;
 writeOddsMemoRace(raceKey,rows);
 await persistOddsMemoRaceToServer(raceKey,rows,combined);
 return true;
}

function dedupeOddsMemoRows(rows){
 const unique=new Map();
 (Array.isArray(rows)?rows:[]).forEach(item=>{
  const ticket=String(ticketText(item)||'').replace(/\s/g,'').replace(/[‐‑‒–—−]/g,'-');
  if(!/^([1-6])-([1-6])-([1-6])$/.test(ticket))return;
  const oddsRaw=item&&typeof item==='object'?(item.odds??item.odd??item.price):null;
  const odds=Number(oddsRaw),amount=Number(item?.amount??item?.stake??0),previous=unique.get(ticket);
  const normalized={...(item&&typeof item==='object'?item:{}),ticket,odds:Number.isFinite(odds)&&odds>0?odds:(previous?.odds??null),amount:Math.max(Number(previous?.amount)||0,Number.isFinite(amount)&&amount>0?amount:0),oddsCapturedAt:(item&&item.oddsCapturedAt)||(previous&&previous.oddsCapturedAt)||(typeof currentOddsFresh!=='undefined'&&currentOddsFresh&&typeof currentOddsCapturedAt!=='undefined'?currentOddsCapturedAt:null)};
  unique.set(ticket,{...previous,...normalized});
 });
 return [...unique.values()];
}
function writeOddsMemos(data){try{const normalized={...(data||{})};Object.keys(normalized).forEach(key=>{if(Array.isArray(normalized[key]))normalized[key]=dedupeOddsMemoRows(normalized[key])});localStorage.setItem('krestivaOddsMemos',JSON.stringify(normalized))}catch(_){document.getElementById('oddsStatus').textContent+='（買い目メモを端末に保存できませんでした）'}}
function addStakeTicketsToOddsMemo(items){
 const status=document.getElementById('oddsMemoUpdated')||document.getElementById('oddsStatus');
 const say=message=>{if(status)status.textContent=message;};
 try{
  const source=Array.isArray(items)?items:[];
  const incoming=source.map(item=>{
   const ticket=String(item?.ticket||'').normalize('NFKC').replace(/\s/g,'').replace(/[‐‑‒–—−]/g,'-');
   const amount=Math.round(Number(item?.stake_yen)||0);
   const odds=Number(item?.odds);
   if(!/^([1-6])-([1-6])-([1-6])$/.test(ticket)||new Set(ticket.split('-')).size!==3) return null;
   if(!Number.isFinite(amount)||amount<100||amount%100!==0) return null;
   return {ticket,amount,odds:Number.isFinite(odds)&&odds>0?odds:null,source:'stake-top6'};
  }).filter(Boolean);
  if(!incoming.length||incoming.length!==source.length){
   say('厚張りトップ6を追加できません：買い目または金額を確認してください。');
   return false;
  }
  const total=incoming.reduce((sum,item)=>sum+item.amount,0);
  if(!window.confirm('厚張り対象 '+incoming.length+'点を買い目メモに追加します。\n合計 '+total.toLocaleString('ja-JP')+'円\n'+incoming.map(item=>item.ticket+' '+item.amount.toLocaleString('ja-JP')+'円').join('\n')+'\n\n既存メモは残し、同じ買い目は重複登録しません。よろしいですか？')){
   say('厚張りトップ6の追加をキャンセルしました。');
   return false;
  }
  const before=currentOddsMemo();
  const merged=new Map(before.map(row=>[String(row.ticket),{...row}]));
  let added=0,already=0;
  incoming.forEach(item=>{
   const previous=merged.get(item.ticket);
   if(previous){
    already++;
    merged.set(item.ticket,{...previous,odds:item.odds??previous.odds??null,amount:Math.max(Number(previous.amount)||0,item.amount)});
   }else{
    added++;
    merged.set(item.ticket,item);
   }
  });
  saveCurrentOddsMemo([...merged.values()]);
  const after=currentOddsMemo();
  const afterSet=new Set(after.map(row=>String(row.ticket)));
  const missing=incoming.filter(item=>!afterSet.has(item.ticket));
  if(missing.length){
   say('保存確認エラー：'+missing.map(item=>item.ticket).join('／')+' がメモに見つかりません。');
   return false;
  }
  const panel=document.getElementById('oddsMemoPanel');
  if(panel)panel.classList.add('open');
  renderOddsMemo();
  say('厚張りトップ6を買い目メモへ追加：新規 '+added+'点／既存 '+already+'点（重複追加なし）／合計 '+after.length+'点。資金配分は内容を確認してから反映してください。');
  return true;
 }catch(error){
  say('厚張りトップ6の追加エラー：'+(error?.message||String(error)));
  return false;
 }
}
window.addStakeTicketsToOddsMemo=addStakeTicketsToOddsMemo;

function currentOddsMemo(){
 const all=readOddsMemos(),raw=Array.isArray(all[currentOddsRaceKey()])?all[currentOddsRaceKey()]:[];
 const unique=new Map();
 raw.forEach(item=>{
  const ticket=String(ticketText(item)||'').replace(/\s/g,'').replace(/[‐‑‒–—−]/g,'-');
  if(!/^([1-6])-([1-6])-([1-6])$/.test(ticket))return;
  const oddsRaw=typeof item==='object'?(item.odds??item.odd??item.price):null;
  const odds=Number(oddsRaw),amount=Number(item?.amount??item?.stake??0);
  const normalized={ ...(item&&typeof item==='object'?item:{}),ticket,odds:Number.isFinite(odds)&&odds>0?odds:null,amount:Number.isFinite(amount)&&amount>0?amount:0 };
  const previous=unique.get(ticket);
  if(!previous){unique.set(ticket,normalized);return}
  unique.set(ticket,{...previous,...normalized,
   odds:normalized.odds??previous.odds??null,
   amount:Math.max(Number(previous.amount)||0,Number(normalized.amount)||0),
   source:normalized.source||previous.source
  });
 });
 return [...unique.values()];
}
function saveCurrentOddsMemo(rows){
 const unique=new Map();
 (Array.isArray(rows)?rows:[]).forEach(item=>{
  const ticket=String(ticketText(item)||'').replace(/\s/g,'').replace(/[‐‑‒–—−]/g,'-');
  if(!/^([1-6])-([1-6])-([1-6])$/.test(ticket))return;
  const previous=unique.get(ticket),odds=Number(item?.odds??item?.odd??item?.price),amount=Number(item?.amount??item?.stake??0);
  const boardRow=Array.isArray(oddsBoardRows)?oddsBoardRows.find(x=>x.ticket===ticket):null;
  const boardOdd=Number(boardRow?.odds);
  const verifiedFresh=typeof currentOddsFresh!=='undefined'&&currentOddsFresh===true&&typeof currentOddsCapturedAt!=='undefined'&&!!currentOddsCapturedAt&&Number.isFinite(boardOdd)&&boardOdd>0&&Number.isFinite(odds)&&odds>0&&Math.abs(boardOdd-odds)<0.000001;
  const normalized={...(item&&typeof item==='object'?item:{}),ticket,odds:Number.isFinite(odds)&&odds>0?odds:(previous?.odds??null),amount:Math.max(Number(previous?.amount)||0,Number.isFinite(amount)&&amount>0?amount:0),oddsCapturedAt:verifiedFresh?currentOddsCapturedAt:(item?.oddsCapturedAt||previous?.oddsCapturedAt||null)};
  unique.set(ticket,{...previous,...normalized});
 });
 const raceKey=currentOddsRaceKey();
 const saved=writeOddsMemoRace(raceKey,[...unique.values()]);
 persistOddsMemoRaceToServer(raceKey,[...unique.values()],memoCombinedOdds([...unique.values()]))
  .then(()=>{const status=document.getElementById('oddsMemoUpdated')||document.getElementById('oddsStatus');if(status)status.textContent='端末・サーバー保存確認済み：'+unique.size+'点';})
  .catch(error=>{const status=document.getElementById('oddsMemoUpdated')||document.getElementById('oddsStatus');if(status)status.textContent='端末保存済み／サーバー同期待ち：'+(error?.message||String(error));});
 const check=readOddsMemos();
 const verified=Array.isArray(check[raceKey])?dedupeOddsMemoRows(check[raceKey]):[];
 if(verified.length!==unique.size){
  throw new Error('保存後の読み戻し点数が一致しません（保存 '+unique.size+'点／確認 '+verified.length+'点）');
 }
 if(saved.warning){
  const status=document.getElementById('oddsMemoUpdated')||document.getElementById('oddsStatus');
  if(status)status.textContent=saved.warning;
 }
 renderOddsMemo();
}
async function loadScheduledApifyAuditStatus(){
 const status=document.getElementById('apifyAuditStatus');
 const summary=document.getElementById('apifyAuditSummary');
 const rowsNode=document.getElementById('apifyAuditRows');
 if(!status)return;
 // This panel describes the currently selected main race. Never display a
 // hard-coded one-off schedule (Karatsu 1R on 2026-12-14) for another race.
 const date=String(typeof selectedRaceDate==='function'?selectedRaceDate():'').replace(/-/g,'');
 const venue=Number(document.getElementById('venue')?.value||0);
 const raceNo=Number(document.getElementById('race')?.value||0);
 if(!/^\\d{8}$/.test(date)||!Number.isInteger(venue)||venue<1||venue>24||!Number.isInteger(raceNo)||raceNo<1||raceNo>12){
  status.textContent='メイン画面で対象レースを選択してください。';
  return;
 }
 try{
  const params=new URLSearchParams({date,venue:String(venue),race_no:String(raceNo)});
  const response=await fetch('/api/odds/apify-audit/scheduled?'+params.toString(),{cache:'no-store'});
  if(!response.ok)throw new Error('自動取得状況を確認できません');
  const data=await response.json();
  // The API may return the legacy one-time schedule when this race has no
  // saved row. Reject that fallback unless its identity exactly matches.
  if(String(data.date||'')!==date||Number(data.venue)!==venue||Number(data.race_no)!==raceNo){
   status.textContent='このレースの自動取得記録はありません。必要なら上の日付・開催場・Rを指定して手動取得してください。';
   return;
  }
  const result=data.result||{};
  const venueName=(typeof venueNames!=='undefined'&&venueNames[venue])||('場'+String(venue).padStart(2,'0'));
  const raceLabel=venueName+' '+raceNo+'R';
  if(data.state==='waiting'||data.state==='scheduled'){
   const today=typeof localDateString==='function'?localDateString().replace(/-/g,''):'';
   status.textContent=date<today?'過去の予定時刻を過ぎています。取得記録はありません。手動取得を利用してください。':raceLabel+' のサーバー自動取得を待機中です。';
   return;
  }
  if(data.state==='running'){
   status.textContent='サーバーが'+raceLabel+'のApify 120点を取得中です…';
   return;
  }
  if(data.state==='completed'||data.state==='incomplete'){
   status.textContent='自動取得 '+(data.executed_at||'')+' ／ Apify '+Number(result.priced_ticket_count||0)+'/120点'
    +(result.prediction_found?' ／ AI買い目 '+Number(result.matched_count||0)+'/'+Number(result.ai_ticket_count||0)+'点照合':' ／ 保存済みAI予想なし');
   if(summary)summary.hidden=false;
   const set=(id,value)=>{const node=document.getElementById(id);if(node)node.textContent=value;};
   const fmt=v=>Number.isFinite(Number(v))?Number(v).toFixed(1)+'倍':'—';
   set('apifyAuditMatched',Number(result.matched_count||0)+'/'+Number(result.ai_ticket_count||0)+'点');
   set('apifyAuditRange',result.summary?.min_odds==null?'—':fmt(result.summary.min_odds)+' / '+fmt(result.summary.max_odds));
   set('apifyAuditAverage',result.summary?.average_odds==null?'—':fmt(result.summary.average_odds));
   set('apifyAuditWinner',result.winning_ticket?(result.winning_ticket+'｜'+fmt(result.winning_ticket_odds)):'未確定');
   if(rowsNode){
    rowsNode.replaceChildren();
    (result.rows||[]).forEach(item=>{
     const row=document.createElement('div');
     row.style.cssText='display:flex;justify-content:space-between;gap:8px;padding:7px 9px;border-bottom:1px solid #dbe3ef;color:#172033;background:#fff';
     const ticket=document.createElement('span');ticket.textContent=item.ticket;
     const odd=document.createElement('strong');odd.textContent=item.available?fmt(item.odds):'未取得';
     row.append(ticket,odd);rowsNode.append(row);
    });
   }
   return;
  }
  if(data.state==='failed'){
   status.textContent='自動取得失敗：'+(data.error||result.error||'詳細はサーバーログを確認してください');
   return;
  }
  status.textContent='このレースの自動取得記録はありません。';
 }catch(error){
  status.textContent='自動取得状況を読み込めません：'+(error?.message||String(error));
 }
}

async function fetchApifyAutoPreview(date,venue,race){
 const key=String(date)+'-'+String(venue)+'-'+String(race);
 window.__apifyAutoPreviewPromises=window.__apifyAutoPreviewPromises||{};
 if(window.__apifyAutoPreviewPromises[key])return window.__apifyAutoPreviewPromises[key];
 const request=fetch('/api/odds/apify-auto-preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({date,venue,race_no:race}),cache:'no-store'})
  .then(async response=>{const data=await response.json();if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));return data;})
  .catch(error=>{delete window.__apifyAutoPreviewPromises[key];throw error;});
 window.__apifyAutoPreviewPromises[key]=request;
 return request;
}
async function runApifyAiAudit(){
 const button=document.getElementById('apifyAuditRunButton');
 const status=document.getElementById('apifyAuditStatus');
 const summary=document.getElementById('apifyAuditSummary');
 const rowsNode=document.getElementById('apifyAuditRows');
 const date=String(document.getElementById('apifyAuditDate')?.value||'').replaceAll('-','');
 const venue=Number(document.getElementById('apifyAuditVenue')?.value||0);
 const race=Number(document.getElementById('apifyAuditRace')?.value||0);
 const venueName=document.getElementById('apifyAuditVenue')?.selectedOptions?.[0]?.textContent||('場'+String(venue).padStart(2,'0'));
 if(!/^\d{8}$/.test(date)||!Number.isInteger(venue)||venue<1||venue>24||!Number.isInteger(race)||race<1||race>12){if(status)status.textContent='日付・開催場・Rを選択してください（Rは1〜12の整数）。Apifyはまだ起動していません。';return false;}
 if(button){button.disabled=true;button.textContent='Apify取得中…';}
 const progress=document.getElementById('apifyAuditProgress');
 const oddsProgressText=document.getElementById('apifyAuditOddsProgressText');
 const oddsProgressBar=document.getElementById('apifyAuditOddsProgressBar');
 const matchProgressText=document.getElementById('apifyAuditMatchProgressText');
 const matchProgressBar=document.getElementById('apifyAuditMatchProgressBar');
 if(progress)progress.hidden=false;
 if(oddsProgressText)oddsProgressText.textContent='0%（0/120点・応答待ち）';
 if(oddsProgressBar)oddsProgressBar.style.width='0%';
 if(matchProgressText)matchProgressText.textContent='照合結果待ち';
 if(matchProgressBar)matchProgressBar.style.width='0%';
 if(summary)summary.hidden=true;
 if(rowsNode)rowsNode.replaceChildren();
 if(status)status.textContent=venueName+' '+race+'R のApifyオッズ120点を取得しています。数分かかる場合があります…';
 try{
  const data=await fetchApifyAutoPreview(date,venue,race);
  const receivedCount=Number(data.priced_ticket_count||0);
  const receivedPercent=Math.min(100,Math.round(receivedCount/120*100));
  if(oddsProgressText)oddsProgressText.textContent=receivedPercent+'%（'+receivedCount+'/120点）';
  if(oddsProgressBar){oddsProgressBar.style.width=receivedPercent+'%';oddsProgressBar.style.background=receivedCount===120?'#16a36a':'#dc4545';}
  if(Number(data.priced_ticket_count)!==120)throw new Error('120点が揃っていません（'+Number(data.priced_ticket_count||0)+'/120）。照合結果は使用しないでください。');
  if(!data.prediction_found){
   if(status)status.textContent='Apify 120/120点取得済み。ただし、このレースの保存済みAI予想がありません。オッズは保存していません。';
   return false;
  }
  const fmt=value=>Number.isFinite(Number(value))?Number(value).toFixed(1)+'倍':'—';
  const matched=Number(data.matched_count||0),total=Number(data.ai_ticket_count||0),stats=data.summary||{};
  const winningTicket=String(data.winning_ticket||'');
  const winningRow=(Array.isArray(data.rows)?data.rows:[]).find(item=>String(item.ticket||'')===winningTicket&&item.available);
  const unitStake=100;
  const virtualStake=total*unitStake;
  const virtualPayout=winningRow?Math.round(Number(winningRow.odds)*unitStake):0;
  const virtualHit=Boolean(winningRow);
  const virtualRecovery=virtualStake>0?virtualPayout/virtualStake*100:0;
  const isTragami=virtualHit&&virtualPayout<virtualStake;
  const matchPercent=total>0?Math.min(100,Math.round(matched/total*100)):0;
  if(matchProgressText)matchProgressText.textContent=total>0?matchPercent+'%（'+matched+'/'+total+'点）':'対象買い目なし';
  if(matchProgressBar){matchProgressBar.style.width=matchPercent+'%';matchProgressBar.style.background=total>0&&matched===total?'#16a36a':'#d99a24';}
  if(summary)summary.hidden=false;
  const set=(id,value)=>{const node=document.getElementById(id);if(node)node.textContent=value;};
  set('apifyAuditMatched',matched+'/'+total+'点');
  set('apifyAuditRange',stats.min_odds==null?'—':fmt(stats.min_odds)+' / '+fmt(stats.max_odds));
  set('apifyAuditAverage',stats.average_odds==null?'—':fmt(stats.average_odds));
  set('apifyAuditWinner',data.winning_ticket?(data.winning_ticket+'｜'+fmt(data.winning_ticket_odds)):'未確定');
  set('apifyAuditTragami',data.winning_ticket?(virtualHit?(isTragami?'トリガミ':'プラス収支'):'不的中'):'結果未確定');
  set('apifyAuditSimulation','購入 '+virtualStake.toLocaleString('ja-JP')+'円 ／ 払戻 '+virtualPayout.toLocaleString('ja-JP')+'円 ／ 回収率 '+virtualRecovery.toFixed(1)+'%');
  (Array.isArray(data.rows)?data.rows:[]).forEach(item=>{
   const row=document.createElement('div');
   row.style.cssText='display:flex;justify-content:space-between;gap:10px;padding:9px 10px;margin-top:5px;background:#fff;border:1px solid #dbe3ef;border-radius:8px;color:#172033;font-size:13px';
   const ticket=document.createElement('strong');ticket.textContent=String(item.ticket||'');
   const odd=document.createElement('span');odd.style.fontWeight='800';odd.textContent=item.available?fmt(item.odds):'未取得';
   row.append(ticket,odd);rowsNode?.append(row);
  });
  if(status)status.textContent=venueName+' '+race+'R｜照合完了｜Apify '+data.priced_ticket_count+'/120点｜AI買い目 '+matched+'/'+total+'点にオッズあり｜平均 '+fmt(stats.average_odds)+'。'+(data.missing_count?'未取得 '+data.missing_count+'点。':'')+'通常オッズ・資金配分への保存なし。';
  return true;
 }catch(error){
  if(status)status.textContent='照合できませんでした：'+(error?.message||String(error))+'。通常オッズ・資金配分には反映していません。';
  if(oddsProgressText)oddsProgressText.textContent='取得・照合失敗';
  if(oddsProgressBar){oddsProgressBar.style.width='100%';oddsProgressBar.style.background='#dc4545';}
  if(matchProgressText)matchProgressText.textContent='照合失敗';
  if(matchProgressBar){matchProgressBar.style.width='100%';matchProgressBar.style.background='#dc4545';}
  return false;
 }finally{
  if(button){button.disabled=false;button.textContent='Apify取得・AI買い目と照合';}
 }
}
let virtualRaceTimer=null,virtualRaceBoats=[];
const virtualRaceColors=["#fff","#263445","#e84a4a","#2878d0","#e8c547","#269b67"];
function resetVirtualRace(){if(virtualRaceTimer){clearInterval(virtualRaceTimer);virtualRaceTimer=null;}const root=document.getElementById("virtualRaceLanes");if(!root)return;virtualRaceBoats=Array.from({length:6},(_,i)=>({lane:i,p:0,s:.0032+Math.random()*.0017,done:false}));root.innerHTML=virtualRaceBoats.map((b,i)=>'<div style="height:42px;position:relative;background:repeating-linear-gradient(90deg,#fff 0 28px,#d9eff7 28px 56px);border:1px solid #83afc4;border-radius:8px;overflow:hidden"><b style="position:absolute;left:6px;top:10px;color:#172b40">'+(i+1)+'</b><span id="virtualBoat'+(i+1)+'" style="position:absolute;left:5%;top:4px;font-size:28px;transition:left .09s linear">🚤</span></div>').join("");document.getElementById("virtualRaceStatus").textContent="出走準備完了！スタートボタンを押そう。";document.getElementById("virtualRaceResults").innerHTML="";const btn=document.getElementById("virtualRaceStart");btn.disabled=false;btn.textContent="🏁 レーススタート！";}
function startVirtualRace(){if(virtualRaceTimer)return;if(!virtualRaceBoats.length)resetVirtualRace();const btn=document.getElementById("virtualRaceStart");btn.disabled=true;btn.textContent="🏁 レース中…";const status=document.getElementById("virtualRaceStatus");status.textContent="🚦 スタート！6艇が一斉に飛び出した！";const mode=document.getElementById("virtualRaceMode").value;const bias=virtualRaceBoats.map((b,i)=>mode==="inside"?(i===0?.0015:0):mode==="chaos"?(Math.random()-.25)*.0012:0);let ticks=0;virtualRaceTimer=setInterval(()=>{ticks++;virtualRaceBoats.forEach((b,i)=>{if(b.done)return;b.p=Math.min(1,b.p+Math.max(.001,b.s+(Math.random()-.42)*.0018+(Math.random()<.035?Math.random()*.002:0)+bias[i]));if(b.p>=1)b.done=true;const n=document.getElementById("virtualBoat"+(i+1));if(n)n.style.left=(5+b.p*78)+"%";});if(ticks===12)status.textContent="🌊 第1ターンマーク！各艇が競り合う！";if(ticks===28)status.textContent="🔥 バックストレッチ！先頭争い！";if(virtualRaceBoats.every(b=>b.done)||ticks>240){clearInterval(virtualRaceTimer);virtualRaceTimer=null;const rank=[...virtualRaceBoats].sort((a,b)=>b.p-a.p);document.getElementById("virtualRaceResults").innerHTML="<div style='padding:12px;background:#fff;color:#172b40;border-radius:12px'><strong>🏆 ゴール結果</strong>"+rank.map((b,i)=>"<p style='padding:9px;background:"+(i===0?"#fff1c2":"#f1f6fd")+";border-radius:8px;font-weight:900'>"+(i+1)+"着　"+(b.lane+1)+"号艇</p>").join("")+"</div>";status.textContent="🏁 ゴール！1着は "+(rank[0].lane+1)+"号艇！";btn.disabled=false;btn.textContent="🔄 もう一度レース！";}},85);}
let mainDiceBoxValues=[],mainDiceTickets=[],mainDiceRolling=false,mainDiceRollTimer=null;
function syncDiceRaceSelector(){
 const date=document.getElementById('diceRaceDate'),venue=document.getElementById('diceVenueSelect'),race=document.getElementById('diceRaceSelect');
 const mainDate=document.getElementById('raceDate'),mainVenue=document.getElementById('venue'),mainRace=document.getElementById('race');
 if(!date||!venue||!race||!mainDate||!mainVenue||!mainRace)return;
 date.value=mainDate.value||localDateString();
 if(!venue.options.length)venue.innerHTML=Object.entries(venueNames).sort((a,b)=>Number(a[0])-Number(b[0])).map(([code,name])=>'<option value="'+code+'">'+String(code).padStart(2,'0')+'｜'+name+'</option>').join('');
 venue.value=mainVenue.value;
 race.value=mainRace.value;
 const label=document.getElementById('diceRaceTargetLabel');
 if(label)label.textContent='保存先：'+date.value.replaceAll('-','/')+'｜'+(venueNames[Number(venue.value)]||'競艇場未選択')+' '+race.value+'R';
}
function bindDiceRaceSelector(){
 const date=document.getElementById('diceRaceDate'),venue=document.getElementById('diceVenueSelect'),race=document.getElementById('diceRaceSelect');
 if(date&&date.dataset.bound!=='1'){date.dataset.bound='1';date.addEventListener('change',()=>{const main=document.getElementById('raceDate');if(main){main.value=date.value;onRaceDateChange();}syncDiceRaceSelector();});}
 if(venue&&venue.dataset.bound!=='1'){venue.dataset.bound='1';venue.addEventListener('change',()=>{const main=document.getElementById('venue');if(main){main.value=venue.value;updateVenueLabel();selectRace(Number(document.getElementById('race')?.value||1));}syncDiceRaceSelector();});}
 if(race&&race.dataset.bound!=='1'){race.dataset.bound='1';race.addEventListener('change',()=>{selectRace(Number(race.value));syncDiceRaceSelector();});}
 syncDiceRaceSelector();
}
function getMainDiceAnimation(){const select=document.getElementById('diceAnimationSelectMain');return select?.value||'spin';}
function bindMainDiceAnimation(){
 const select=document.getElementById('diceAnimationSelectMain');if(!select||select.dataset.bound==='1')return;
 select.dataset.bound='1';
 try{const saved=localStorage.getItem('krestiva_dice_animation_v1');if(['spin','bounce','roulette','flash','shake','slot','ripple','pop'].includes(saved))select.value=saved;}catch(_){}
 select.addEventListener('change',()=>{try{localStorage.setItem('krestiva_dice_animation_v1',select.value);}catch(_){}});
}
function renderMainDiceBoxes(){
 const host=document.getElementById('diceBoxGridMain');if(!host)return;
 const count=Number(document.getElementById('diceBoatCountMain')?.value||3),mode=document.getElementById('diceRollModeMain')?.value||'all',effect=getMainDiceAnimation();
 const title=document.getElementById('diceCurrentBoxTitleMain');if(title)title.textContent=count+'艇BOX';
 host.innerHTML=Array.from({length:count},(_,i)=>'<div class="kr-dice-face'+(mainDiceRolling?' kr-dice-anim-'+effect:'')+'" style="width:64px;height:70px;display:grid;place-items:center;border-radius:14px;background:#fff;color:#19385e;font-size:36px;font-weight:900;box-shadow:0 4px 0 #b4c2d4;animation-delay:'+(i*65)+'ms">'+(mainDiceBoxValues[i]||'？')+'</div>').join('');
 const result=document.getElementById('diceCurrentBoxResultMain');if(result)result.textContent=mainDiceRolling?'🎲 サイコロを振っています…':mainDiceBoxValues.length?mainDiceBoxValues.join('・')+'号艇':'まだサイコロを振っていません';
 const btn=document.getElementById('rollDiceBoxesMain');if(btn){btn.disabled=mainDiceTickets.length>0||mainDiceRolling;btn.textContent=mainDiceTickets.length?'🎉 BOX完成！':mainDiceRolling?'🎲 抽選中…':mode==='single'?'🎲 '+(mainDiceBoxValues.length+1)+'個目を振る！':'🎲 サイコロを振る！';}
}
function finishMainDiceBox(){const count=Number(document.getElementById('diceBoatCountMain')?.value||3);mainDiceTickets=krestivaPermutationsBoats(mainDiceBoxValues).map(p=>({ticket:p.join('-'),box:1}));window.krestivaDiceTickets=mainDiceTickets.map(x=>x.ticket);const summary=document.getElementById('diceBoxSummaryMain');if(summary)summary.textContent='🎉 '+count+'艇BOX完成！ '+mainDiceTickets.length+'通り';const list=document.getElementById('diceBoxTicketsMain');if(list){list.innerHTML='<div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px">'+mainDiceTickets.map(x=>'<div style="padding:13px;background:#fff;color:#172b40;border:1px solid #8da3bd;border-radius:11px;font-weight:900;font-size:18px">'+x.ticket+'</div>').join('')+'</div>';}const memo=document.getElementById('diceAddMemoMain');if(memo)memo.disabled=false;renderMainDiceBoxes();}
function resetMainDiceBoxes(){if(mainDiceRollTimer){clearTimeout(mainDiceRollTimer);mainDiceRollTimer=null;}mainDiceBoxValues=[];mainDiceTickets=[];window.krestivaDiceTickets=[];mainDiceRolling=false;const summary=document.getElementById('diceBoxSummaryMain');if(summary)summary.textContent='サイコロを振って艇を選ぼう。';const list=document.getElementById('diceBoxTicketsMain');if(list)list.innerHTML='';const memo=document.getElementById('diceAddMemoMain');if(memo)memo.disabled=true;renderMainDiceBoxes();}
function rollMainDiceBoxes(){
 if(mainDiceTickets.length||mainDiceRolling)return;
 const count=Number(document.getElementById('diceBoatCountMain')?.value||3),mode=document.getElementById('diceRollModeMain')?.value||'all';
 let finalValues;
 if(mode==='single'){let boat;do{boat=1+Math.floor(Math.random()*6);}while(mainDiceBoxValues.includes(boat));finalValues=[...mainDiceBoxValues,boat];}
 else{finalValues=krestivaShuffleBoats(count);}
 mainDiceRolling=true;
 const summary=document.getElementById('diceBoxSummaryMain');if(summary)summary.textContent='🎲 サイコロを振っています…';
 const memo=document.getElementById('diceAddMemoMain');if(memo)memo.disabled=true;
 mainDiceBoxValues=Array.from({length:count},()=>1+Math.floor(Math.random()*6));
 renderMainDiceBoxes();
 mainDiceRollTimer=setTimeout(()=>{
  mainDiceRollTimer=null;mainDiceBoxValues=finalValues;mainDiceRolling=false;
  if(mainDiceBoxValues.length>=count)finishMainDiceBox();
  else{if(summary)summary.textContent='🎲 '+mainDiceBoxValues.length+'個目確定！次は'+(mainDiceBoxValues.length+1)+'個目を振ろう。';renderMainDiceBoxes();}
 },1120);
}
window.rollMainDiceBoxes=rollMainDiceBoxes;window.krestivaDiceRoll=rollMainDiceBoxes;window.krestivaDiceReset=resetMainDiceBoxes;
function initMainDiceButton(){mainDiceRolling=false;bindDiceRaceSelector();bindMainDiceAnimation();renderMainDiceBoxes();}
if(document.readyState==='loading'){document.addEventListener('DOMContentLoaded',initMainDiceButton,{once:true});}else{initMainDiceButton();}
function addMainDiceBoxesToMemo(){
 // Require an explicit, valid target so tickets can never fall back to another race.
 const diceDate=document.getElementById('diceRaceDate')?.value||'';
 const diceVenue=document.getElementById('diceVenueSelect')?.value||'';
 const diceRace=document.getElementById('diceRaceSelect')?.value||'';
 const status=document.getElementById('diceBoxSummaryMain');
 const say=message=>{if(status)status.textContent=message;};
 const validDate=/^\d{4}-\d{2}-\d{2}$/.test(diceDate)&&!Number.isNaN(Date.parse(diceDate+'T00:00:00'));
 const validVenue=Object.prototype.hasOwnProperty.call(venueNames,Number(diceVenue));
 const validRace=/^(?:[1-9]|1[0-2])$/.test(String(diceRace));
 if(!validDate||!validVenue||!validRace){
  say('追加できません：開催日・競艇場・レース番号を確認してください。');
  return false;
 }
 const mainDate=document.getElementById('raceDate'),mainVenue=document.getElementById('venue'),mainRace=document.getElementById('race');
 if(!mainDate||!mainVenue||!mainRace){
  say('追加できません：保存先レースを読み込めません。');
  return false;
 }
 mainDate.value=diceDate;
 mainVenue.value=String(Number(diceVenue));
 mainRace.value=String(Number(diceRace));
 const targetLabel=document.getElementById('diceRaceTargetLabel');
 if(targetLabel)targetLabel.textContent='保存先：'+diceDate.replaceAll('-','/')+'｜'+(venueNames[Number(diceVenue)]||'競艇場未選択')+' '+Number(diceRace)+'R';
 try{
  const source=Array.isArray(window.krestivaDiceTickets)&&window.krestivaDiceTickets.length
   ?window.krestivaDiceTickets
   :(Array.isArray(mainDiceTickets)?mainDiceTickets:[]);
  const tickets=[...new Set(source.map(item=>{
   const value=typeof item==='string'?item:(item?.ticket??item?.combination??item?.bet??'');
   return String(value).normalize('NFKC').replace(/\s+/g,'').replace(/[‐‑‒–—−]/g,'-');
  }).filter(ticket=>/^([1-6])-([1-6])-([1-6])$/.test(ticket)))];
  if(!tickets.length){say('追加できません：サイコロの買い目が0点です。BOXを完成させてください。');return false;}
  const before=currentOddsMemo();
  const beforeSet=new Set(before.map(row=>String(row.ticket)));
  const merged=[...before,...tickets.filter(ticket=>!beforeSet.has(ticket)).map(ticket=>({ticket,odds:null,amount:0,source:'dice-box'}))];
  saveCurrentOddsMemo(merged);
  const after=currentOddsMemo();
  const savedSet=new Set(after.map(row=>String(row.ticket)));
  const missing=tickets.filter(ticket=>!savedSet.has(ticket));
  const panel=document.getElementById('oddsMemoPanel');
  if(panel)panel.classList.add('open');
  renderOddsMemo();
  const visible=panel?.querySelectorAll('#oddsMemoItems .odds-memo-table-row').length??0;
  if(missing.length){
   say('保存失敗：'+missing.length+'点が保存先で確認できません。対象レース '+currentOddsRaceKey());
   return false;
  }
  say('買い目メモへ追加完了：'+tickets.length+'点／このレース合計 '+after.length+'点／表示 '+visible+'点');
  return true;
 }catch(error){
  say('追加エラー：'+String(error?.message||error));
  return false;
 }
}
window.addMainDiceBoxesToMemo=addMainDiceBoxesToMemo;
window.krestivaAddDiceTicketsToMemo=addMainDiceBoxesToMemo;
function showDiceBoxTickets(){
 let all=[];diceBoxValues.forEach((g,i)=>{[[g[0],g[1],g[2]],[g[0],g[2],g[1]],[g[1],g[0],g[2]],[g[1],g[2],g[0]],[g[2],g[0],g[1]],[g[2],g[1],g[0]]].forEach(p=>all.push({ticket:p.join("-"),box:i+1}));});
 let unique=Array.from(new Map(all.map(x=>[x.ticket,x])).values());let a=document.getElementById("diceBoxSummary");if(a)a.textContent="🎉 4 BOX完成！ "+unique.length+"通り（重複 "+(all.length-unique.length)+"通りを整理）｜各100円なら "+(unique.length*100).toLocaleString("ja-JP")+"円";
 let b=document.getElementById("diceBoxTickets");if(b)b.innerHTML='<div style="padding:12px;background:#fff;border:1px solid #d7e1ef;border-radius:12px;color:#26364c"><strong>三連単買い目（遊び用）</strong><div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;margin-top:8px">'+unique.map(x=>'<div style="padding:8px;border-radius:8px;background:#f0f5fc;font-weight:800">'+x.ticket+' <small style="color:#64748b">BOX'+x.box+'</small></div>').join('')+'</div></div>';
}
document.addEventListener("DOMContentLoaded",renderDiceBoxes);
function renderOddsBoard(odds,metadata){
 const root=document.getElementById('oddsBoard');if(!root)return;
 const meta=metadata&&typeof metadata==='object'?metadata:{};
 const liveMap=meta.live_all_odds&&typeof meta.live_all_odds==='object'?meta.live_all_odds:{};
 const closingMap=meta.closing_all_odds&&typeof meta.closing_all_odds==='object'?meta.closing_all_odds:{};
 const hasComparison=Object.keys(liveMap).length>0&&Object.keys(closingMap).length>0;
 oddsBoardRows=Object.entries(odds||{}).map(([ticket,value])=>({ticket:String(ticket),odds:Number(value),previousOdds:hasComparison&&Number.isFinite(Number(liveMap[ticket]))?Number(liveMap[ticket]):null}))
  .filter(x=>/^([1-6])-([1-6])-([1-6])$/.test(x.ticket)&&Number.isFinite(x.odds)&&x.odds>0);
 root.hidden=!oddsBoardRows.length;
 const info=document.getElementById('oddsBoardInfo');
 if(info){
  const isClosing=meta.odds_phase==='closing'||meta.freshness==='closing'||!!meta.closing_fetched_at;
  const capturedAt=meta.captured_at||meta.fetched_at||meta.closing_fetched_at||null;
  const capturedLabel=capturedAt?new Date(capturedAt).toLocaleString('ja-JP',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'}):'取得時刻不明';
  const providerAt=meta.race_odds_at?('｜配信元更新 '+meta.race_odds_at):'';
  let compareLabel='';
  if(hasComparison){
   const common=Object.keys(liveMap).filter(ticket=>Number.isFinite(Number(liveMap[ticket]))&&Number.isFinite(Number(closingMap[ticket])));
   const changed=common.filter(ticket=>Number(liveMap[ticket])!==Number(closingMap[ticket])).length;
   const firstAt=meta.live_fetched_at?new Date(meta.live_fetched_at).toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit'}):'1回目';
   const finalAt=meta.closing_fetched_at?new Date(meta.closing_fetched_at).toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit'}):'5分後';
   compareLabel='｜速報 '+firstAt+' → 最終 '+finalAt+'｜変動 '+changed+'/'+common.length+'点';
  }
  info.textContent=currentOddsRaceLabel()+'｜'+(isClosing?'締切最終オッズ':'締切速報オッズ')+'｜取得 '+capturedLabel+providerAt+compareLabel;
 }
 const count=document.getElementById('oddsBoardCount');if(count)count.textContent=oddsBoardRows.length+'点';
 renderOddsBoardRows();
 if(typeof window.setOddsSort==='function')window.setOddsSort(oddsBoardSort);
}
function renderOddsBoardRows(){
 const rows=oddsBoardRows.slice();
 rows.sort((a,b)=>a.ticket.localeCompare(b.ticket));
 const host=document.getElementById('oddsBoardRows');if(!host)return;
 let memo=new Set();
 try{memo=new Set((currentOddsMemo()||[]).map(x=>x.ticket));}catch(error){console.warn('ODDS_BOARD_MEMO_READ_FAILED',error);}
 host.innerHTML=rows.map((x,i)=>'<div class="odds-board-row"><span class="odds-rank">'+(i+1)+'</span><span class="odds-ticket">'+escHtml(x.ticket)+(x.previousOdds!==null?'<small style="display:block;font-size:10px;color:#8ea6c5;font-weight:500">速報 '+x.previousOdds.toFixed(1)+'倍 → 最終 '+x.odds.toFixed(1)+'倍</small>':'')+'</span><span class="odds-value">'+x.odds.toFixed(1)+'倍</span><button type="button" class="odds-add '+(memo.has(x.ticket)?'added':'')+'" aria-label="'+(memo.has(x.ticket)?'買い目メモから削除 ':'買い目メモに追加 ')+x.ticket+'" onclick="addOddsTicketToMemo(\''+x.ticket+'\','+x.odds+')">'+(memo.has(x.ticket)?'追加済':'＋追加')+'</button></div>').join('');
}
function setOddsSort(mode){
 oddsBoardSort=['normal','popular','high'].includes(mode)?mode:'normal';
 window.oddsBoardSort=oddsBoardSort; 
 document.querySelectorAll('[data-odds-sort]').forEach(b=>b.classList.toggle('active',b.dataset.oddsSort===oddsBoardSort));
 const rows=oddsBoardRows.slice();
 if(oddsBoardSort==='popular')rows.sort((a,b)=>a.odds-b.odds||a.ticket.localeCompare(b.ticket));
 else if(oddsBoardSort==='high')rows.sort((a,b)=>b.odds-a.odds||a.ticket.localeCompare(b.ticket));
 else rows.sort((a,b)=>a.ticket.localeCompare(b.ticket));
  const host=document.getElementById('oddsBoardRows');if(!host)return;
  // Render odds independently from memo storage; Safari storage errors must not blank the board.
  let memo=new Set();
  try{memo=new Set((currentOddsMemo()||[]).map(x=>x.ticket));}catch(error){console.warn('ODDS_BOARD_MEMO_READ_FAILED',error);}
 host.innerHTML=rows.map((x,i)=>'<div class="odds-board-row"><span class="odds-rank">'+(i+1)+'</span><span class="odds-ticket">'+escHtml(x.ticket)+(x.previousOdds!==null?'<small style="display:block;font-size:10px;color:#8ea6c5;font-weight:500">速報 '+x.previousOdds.toFixed(1)+'倍 → 最終 '+x.odds.toFixed(1)+'倍</small>':'')+'</span><span class="odds-value">'+x.odds.toFixed(1)+'倍</span><button type="button" class="odds-add '+(memo.has(x.ticket)?'added':'')+'" aria-label="'+(memo.has(x.ticket)?'買い目メモから削除 ':'買い目メモに追加 ')+x.ticket+'" onclick="addOddsTicketToMemo(\''+x.ticket+'\','+x.odds+')">'+(memo.has(x.ticket)?'追加済':'＋追加')+'</button></div>').join('');
}
window.setOddsSort=setOddsSort;
// Delegate sort taps so the controls remain functional after dynamic odds refreshes.
if(!window.__KRESTIVA_ODDS_SORT_DELEGATE__){
 window.__KRESTIVA_ODDS_SORT_DELEGATE__=true;
 document.addEventListener('click',event=>{
  const button=event.target?.closest?.('[data-odds-sort]');
  if(!button)return;
  event.preventDefault();
  event.stopPropagation();
  window.setOddsSort(button.dataset.oddsSort);
 },true);
}
function updateRideSideSelectionUI(){
 const action=document.querySelector('.ai-memo-action');
 const button=document.getElementById('ridesideSelectedMemoButton');
 const count=selectedRideSideTickets.size;
 if(action)action.classList.toggle('has-selection',count>0);
 if(button){button.textContent='選択 '+count+'点｜メモへ追加';button.disabled=count===0;button.setAttribute('aria-label','選択した'+count+'点を買い目メモへ追加');}
 const help=document.getElementById('ridesideSelectionHelp');
 if(help)help.textContent=count+'点選択中。画面下の青いボタンから追加できます。';
}
function normalizeTicketKey(value){
 return String(value??'').replace(/\s+/g,'').replace(/[‐‑‒–—−]/g,'-');
}
function addSelectedRideSideTicketsToMemo(){
 const tickets=[...selectedRideSideTickets].map(normalizeTicketKey).filter(ticket=>/^([1-6])-([1-6])-([1-6])$/.test(ticket));
 if(!tickets.length){alert('先に買い目をタップして選択してください。');return;}
 try{
  const all=readOddsMemos();
  const key=currentOddsRaceKey();
  const existing=Array.isArray(all[key])?all[key]:[];
  const byTicket=new Map(existing.map(row=>[normalizeTicketKey(ticketText(row)),row]));
  let added=0;
  tickets.forEach(ticket=>{
   const previous=byTicket.get(ticket);
   if(!previous)added++;
   byTicket.set(ticket,{...(previous||{}),ticket,odds:previous?.odds??null,amount:Number(previous?.amount)||0,source:previous?.source||'RIDE SIDE選択'});
  });
  saveCurrentOddsMemo([...byTicket.values()]);
  renderOddsMemo();
  document.getElementById('oddsMemoPanel')?.classList.add('open');
  const status=document.getElementById('oddsMemoUpdated');
  if(status)status.textContent='選択した '+tickets.length+' 点を保存しました（新規 '+added+' 点）。';
  selectedRideSideTickets.clear();
  updateRideSideSelectionUI();
 }catch(error){
  const message='買い目メモへの保存に失敗しました：'+(error?.message||String(error));
  const status=document.getElementById('oddsMemoUpdated')||document.getElementById('oddsStatus');
  if(status)status.textContent=message;else alert(message);
 }
}
function openAiMemoShortcut(){
 const selected=typeof selectedRideSideTickets!=="undefined"?[...selectedRideSideTickets]:[];
 if(selected.length&&lastRideSideFundData){addAiPredictionToMemo(lastRideSideFundData,selected);return;}
 const panel=document.getElementById("oddsMemoPanel");
 if(!panel){alert("買い目メモを開けませんでした。ページを再読み込みしてください。");return;}
 panel.classList.add("open");
 renderOddsMemo();
 const rows=currentOddsMemo();
 const status=document.getElementById("oddsMemoUpdated");
 if(status&&!rows.length)status.textContent="AI予想結果で買い目を選択し「選択した買い目をメモへ追加」を押してください。";
}
function verifiedMemoOddsTimestamp(ticket,odds){
 const boardRow=Array.isArray(oddsBoardRows)?oddsBoardRows.find(row=>row.ticket===ticket):null;
 const boardOdds=Number(boardRow?.odds),memoOdds=Number(odds);
 if(typeof currentOddsFresh==='undefined'||currentOddsFresh!==true||!currentOddsCapturedAt||!Number.isFinite(Date.parse(currentOddsCapturedAt)))return null;
 if(!Number.isFinite(boardOdds)||boardOdds<=0||!Number.isFinite(memoOdds)||memoOdds<=0||Math.abs(boardOdds-memoOdds)>=0.000001)return null;
 return currentOddsCapturedAt;
}
function addAiPredictionToMemo(data,selectedTickets=null){
 const statusNode=()=>document.getElementById('oddsMemoUpdated')||document.getElementById('oddsStatus');
 const setStatus=message=>{const node=statusNode();if(node)node.textContent=message;};
 const normalizeDate=value=>{
  const raw=String(value||'').trim().replaceAll('/','-');
  if(/^\d{8}$/.test(raw))return raw;
  if(/^\d{4}-\d{2}-\d{2}$/.test(raw))return raw.replaceAll('-','');
  return '';
 };
 // Some AI result render paths persist the race context in the page controls,
 // while the result payload itself may omit race_date/date. Prefer explicit
 // payload values, then fall back to the currently selected race controls.
 const aiDate=normalizeDate(data?.race_date||data?.date||document.getElementById('raceDate')?.value||selectedRaceDate?.()||localDateString());
 const aiVenue=Number(data?.venue??document.getElementById('venue')?.value);
 const aiRace=Number(data?.race_no??data?.race??document.getElementById('race')?.value);
 if(!aiDate||!Number.isInteger(aiVenue)||aiVenue<1||aiVenue>24||!Number.isInteger(aiRace)||aiRace<1||aiRace>12){
  setStatus('保存中止：AI予想の日付・競艇場・レース番号を確認できません。AI予想を作り直してください。');
  alert('AI予想のレース情報が不足しているため、メモへ保存できません。');
  return false;
 }
 const memoKey=aiDate+'-'+aiVenue+'-'+aiRace;
 // Keep the memo screen's active race key aligned with the AI result being saved.
 const dateInput=document.getElementById('raceDate');
 const venueInput=document.getElementById('venue');
 const raceInput=document.getElementById('race');
 if(dateInput)dateInput.value=aiDate.slice(0,4)+'-'+aiDate.slice(4,6)+'-'+aiDate.slice(6,8);
 if(venueInput)venueInput.value=String(aiVenue);
 if(raceInput)raceInput.value=String(aiRace);
 const unified=data?.unified_ticket_ranking||{};
 const allRows=[
  ...normalizeTicketRows(data?.priced_candidates),
  ...normalizeTicketRows(data?.rideside_candidates),
  ...(Array.isArray(unified.top_six)?unified.top_six:[]),
  ...(Array.isArray(unified.a_rank)?unified.a_rank:[]),
  ...(Array.isArray(unified.cover)?unified.cover:[])
 ];
 const byTicket=new Map();
 allRows.forEach(item=>{
  const ticket=normalizeTicketKey(ticketText(item));
  if(/^([1-6])-([1-6])-([1-6])$/.test(ticket)&&!byTicket.has(ticket))byTicket.set(ticket,item);
 });
 const wanted=Array.isArray(selectedTickets)
  ?[...new Set(selectedTickets.map(normalizeTicketKey).filter(ticket=>/^([1-6])-([1-6])-([1-6])$/.test(ticket)))]
  :[...byTicket.keys()];
 const sourceRows=wanted.map(ticket=>byTicket.get(ticket)||{ticket});
 const validRows=sourceRows.map(item=>({item,ticket:normalizeTicketKey(ticketText(item))}))
  .filter(entry=>/^([1-6])-([1-6])-([1-6])$/.test(entry.ticket));
 if(!validRows.length){
  setStatus('追加できません：保存対象の三連単買い目が0点です。');
  alert('追加できる三連単の買い目がありません。');
  return false;
 }
 try{
  const all=readOddsMemos();
  const existing=Array.isArray(all[memoKey])?all[memoKey]:[];
  const merged=new Map(dedupeOddsMemoRows(existing).map(item=>[normalizeTicketKey(item.ticket),item]));
  validRows.forEach(({item,ticket})=>{
   const raw=item&&typeof item==='object'?(item.odds??item.odd??item.price):null;
   const odds=raw==null?null:Number(raw);
   const old=merged.get(ticket);
   const memoOdds=Number.isFinite(odds)&&odds>0?odds:(old?.odds??null);
   const capturedAt=verifiedMemoOddsTimestamp(ticket,memoOdds);
   merged.set(ticket,{
    ...(old||{}),...(item&&typeof item==='object'?item:{}),ticket,
    odds:memoOdds,amount:Number(old?.amount)||0,
    oddsCapturedAt:capturedAt||old?.oddsCapturedAt||null,source:'AI予想'
   });
  });
  const next=dedupeOddsMemoRows([...merged.values()]);
  const storageResult=writeOddsMemoRace(memoKey,next);
  const storedAll=readOddsMemos();
  const saved=Array.isArray(storedAll[memoKey])?dedupeOddsMemoRows(storedAll[memoKey]):[];
  const savedTickets=new Set(saved.map(item=>normalizeTicketKey(item.ticket)));
  const missing=wanted.filter(ticket=>!savedTickets.has(ticket));
  if(missing.length){
   setStatus('保存確認エラー：'+missing.length+'点を保存先から読み戻せません。Safariのサイトデータ・空き容量を確認してください。');
   alert('買い目メモへの保存を確認できませんでした。画面を更新せず、状態を確認してください。');
   return false;
  }
  renderOddsMemo();
  document.getElementById('oddsMemoPanel')?.classList.add('open');
  setOddsSort(oddsBoardSort);
  const button=document.getElementById('ridesideSelectedMemoButton');
  if(button)button.textContent='メモへ追加済み（'+wanted.length+'点）';
  selectedRideSideTickets.clear();
  updateRideSideSelectionUI();
  const localMessage=(storageResult.warning?'端末一時保存：':'端末保存：')+saved.length+'点。サーバー保存を確認中…';
  setStatus(localMessage);
  persistOddsMemoRaceToServer(memoKey,next,null).then(()=>{
   setStatus('保存確認済み：'+saved.length+'点（今回 '+wanted.length+'点追加）｜サーバーにも恒久保存済み｜'+aiDate+' '+(venueNames[String(aiVenue)]||venueNames[aiVenue]||'競艇場')+' '+aiRace+'R');
  }).catch(error=>{
   setStatus('端末には保存済みですが、サーバー保存に失敗：'+(error?.message||String(error))+'。ページを閉じずに再試行してください。');
  });
  return true;
 }catch(error){
  const message='メモ保存エラー：'+(error?.message||String(error));
  setStatus(message);
  alert(message);
  return false;
 }
}
function addUnifiedGroupToMemo(groupKey){
 const d=lastRideSideFundData||{},groups=d.unified_ticket_ranking||{};
 const rows=Array.isArray(groups[groupKey])?groups[groupKey]:[];
 if(!rows.length){alert('この区分に追加できる買い目がありません。');return}
 const merged=new Map(currentOddsMemo().map(item=>[item.ticket,item]));
 rows.forEach(item=>{
  const ticket=String(item.ticket||'').replace(/\s/g,'');
  if(!/^([1-6])-([1-6])-([1-6])$/.test(ticket))return;
  const odd=Number(item.odds),old=merged.get(ticket);
  const memoOdds=Number.isFinite(odd)&&odd>0?odd:(old?.odds??null);const capturedAt=verifiedMemoOddsTimestamp(ticket,memoOdds);merged.set(ticket,{...old,ticket,odds:memoOdds,oddsCapturedAt:capturedAt||old?.oddsCapturedAt||null,source:'KRESTIVA AI '+groupKey});
 });
 saveCurrentOddsMemo([...merged.values()]);renderOddsMemo();
 document.getElementById('oddsMemoPanel')?.classList.add('open');
 alert(rows.length+'点を買い目メモへ追加しました。金額は買い目メモ側で配分できます。');
}
function addOddsTicketToMemo(ticket,odds){
 const rows=currentOddsMemo();
 const existing=rows.some(x=>x.ticket===ticket);
 // The odds-board button is a toggle: tapping an already-added ticket
 // removes it from the memo and returns the button to the add state.
 const next=existing
   ? rows.filter(x=>x.ticket!==ticket)
   : [...rows,{ticket,odds:Number(odds),oddsCapturedAt:verifiedMemoOddsTimestamp(ticket,Number(odds))}];
 saveCurrentOddsMemo(next);
 setOddsSort(oddsBoardSort);
}
function removeOddsTicketFromMemo(ticket){
 saveCurrentOddsMemo(currentOddsMemo().filter(x=>x.ticket!==ticket));setOddsSort(oddsBoardSort);
}
function clearOddsMemo(){
 if(!currentOddsMemo().length)return;
 if(!confirm('このレースの買い目メモをすべて削除しますか？'))return;
 saveCurrentOddsMemo([]);setOddsSort(oddsBoardSort);
}

function openTorigamiTicketInFunds(ticket){
 switchMainTab('funds');
 setTimeout(()=>{
  const rows=[...document.querySelectorAll('#fundRows .fund-row')];
  const target=rows.find(row=>row.querySelector('.fund-ticket')?.value.trim()===ticket);
  if(target){target.scrollIntoView({behavior:'smooth',block:'center'});target.style.outline='3px solid #f0c96b';setTimeout(()=>target.style.outline='',2200);}
  else{const status=document.getElementById('fundStakeSignal');if(status)status.textContent=ticket+' は現在の資金配分欄にありません。買い目メモから確認してください。';}
 },180);
}
async function openPurchasePrecheck(){
 let rows=Array.isArray(currentOddsMemo())?currentOddsMemo():[];
 if(rows.length){await refreshOddsMemo(false);rows=Array.isArray(currentOddsMemo())?currentOddsMemo():[];}
 const total=memoTotalStake(rows);
 const combined=memoCombinedOdds(rows);
 const missing=rows.filter(row=>!(Number(row&&row.odds)>0&&Number.isFinite(Number(row&&row.odds)))).length;
 const malformed=rows.filter(row=>!/^([1-6])-([1-6])-([1-6])$/.test(String(row&&row.ticket||'').replace(/\s/g,'').replace(/[‐‑‒–—−]/g,'-'))).length;
 const dailyLimit=Number(readKrestivaSettings().dailyBudget)||50000;
 const rowTimes=rows.map(row=>row.oddsCapturedAt?Date.parse(row.oddsCapturedAt):NaN).filter(Number.isFinite);
 const oldestAt=rowTimes.length?Math.min(...rowTimes):NaN;
 const ageMinutes=Number.isFinite(oldestAt)?Math.max(0,(Date.now()-oldestAt)/60000):null;
 const freshnessKnown=Number.isFinite(ageMinutes);
 const stale=freshnessKnown?ageMinutes>3:true;
 const staleLabel=freshnessKnown?Math.floor(ageMinutes)+'分前':'買い目メモに取得時刻がありません';
 const losingRows=rows.filter(row=>Number(row&&row.odds)>0&&Number(row&&row.amount)>0&&Number(row.odds)*Number(row.amount)<total);
 const issues=[];
 if(!rows.length)issues.push('買い目メモが空です。先にAI予想またはオッズ画面から買い目を追加してください。');
 if(missing)issues.push('オッズ未確認：'+missing+'点。最新オッズを確認してください。');
 if(malformed)issues.push('買い目形式を確認できない行：'+malformed+'点。');
 if(total>dailyLimit)issues.push('設定した1日予算上限（'+dailyLimit.toLocaleString('ja-JP')+'円）を超えています。');
 if(rows.length&&total===0)issues.push('購入金額が0円です。配分を設定してください。');
 if(rows.length&&stale)issues.push('オッズの鮮度を確認できません（'+staleLabel+'）。締切前に最新オッズを再取得してください。');
 if(losingRows.length)issues.push('全買い目の購入合計を下回る払戻見込みの買い目が'+losingRows.length+'点あります。トリガミ候補を確認してください。');
 const content=document.getElementById('purchasePrecheckContent');
 if(content){
  const item=(label,value)=>'<div style="display:flex;justify-content:space-between;gap:12px;border-bottom:1px solid #34506e;padding:6px 0"><span>'+label+'</span><strong>'+value+'</strong></div>';
  const warnings=losingRows.length?`<div style="margin-top:10px;padding:10px;border-radius:10px;background:#4a2b2b;color:#ffd9d9"><strong>トリガミ候補</strong><ul style="margin:6px 0 0;padding-left:20px">${losingRows.map(row=>`<li style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin:8px 0"><span>${String(row.ticket)}：払戻 ${Math.round(Number(row.amount)*Number(row.odds)).toLocaleString('ja-JP')}円（合計 ${total.toLocaleString('ja-JP')}円）</span><button type="button" style="font-size:12px!important;line-height:1.2!important;padding:6px 10px!important;min-height:30px!important;border-radius:8px!important;white-space:nowrap" onclick="openTorigamiTicketInFunds('${String(row.ticket)}')">資金配分で確認</button></li>`).join('')}</ul></div>`:'';
  const freshness='<div style="margin-top:10px;padding:10px;border-radius:10px;background:'+(stale?'#4a2b2b':'#173d38')+';color:'+(stale?'#ffd9d9':'#d5fff0')+'"><strong>オッズ鮮度：</strong>'+(stale?'要確認 — '+staleLabel:(freshnessKnown?staleLabel+'前に取得':'最新取得を確認済み'))+'<p style="margin:5px 0 0">締切直前にオッズが変動する場合があります。購入直前に再確認してください。</p></div>';
  content.innerHTML=item('対象レース',String(currentOddsRaceLabel()||'未選択'))+item('買い目',rows.length+'点')+item('購入合計',total.toLocaleString('ja-JP')+'円')+item('合成オッズ',combined?combined.toFixed(2)+'倍':'算出不可')+item('オッズ未確認',missing+'点')+freshness+warnings+'<div style="margin-top:12px;padding:10px;border-radius:10px;background:'+(issues.length?'#4a2b2b':'#173d38')+';color:'+(issues.length?'#ffd9d9':'#d5fff0')+'"><strong>'+(issues.length?'確認が必要です':'入力内容の基本チェックOK')+'</strong>'+(issues.length?'<ul style="margin:6px 0 0;padding-left:20px">'+issues.map(x=>'<li>'+x+'</li>').join('')+'</ul>':'<p style="margin:6px 0 0">入力内容の基本チェックです。的中や利益を保証するものではありません。</p>')+'</div>';
 }
 const dialog=document.getElementById('purchasePrecheckDialog');
 if(dialog&&dialog.showModal)dialog.showModal();else alert(issues.length?issues.join('\n'):'入力内容の基本チェックOK。オッズと購入額を最終確認してください。');
}
function memoTotalStake(rows=currentOddsMemo()){return rows.reduce((sum,row)=>sum+Math.max(0,Number(row.amount)||0),0)}
function memoCombinedOdds(rows=currentOddsMemo()){
 if(!rows.length||rows.some(row=>!(Number(row.odds)>0&&Number.isFinite(Number(row.odds)))))return null;
 const sum=rows.reduce((total,row)=>total+1/Number(row.odds),0);
 return sum>0?1/sum:null;
}
function setOddsMemoBudget(value){
 const input=document.getElementById('oddsMemoBudget');if(input)input.value=String(Math.max(0,Math.round(Number(value)||0)));
}
let oddsMemoRefreshInProgress=false;
async function refreshOddsMemo(auto=false){
 const panel=document.getElementById('oddsMemoPanel');
 const button=document.getElementById('memoRefreshButton');
 const status=document.getElementById('oddsMemoUpdated');
 if(auto&&(!panel?.classList.contains('open')||oddsMemoRefreshInProgress))return false;
 if(oddsMemoRefreshInProgress)return false;
 oddsMemoRefreshInProgress=true;
 if(button&&!auto){button.disabled=true;button.textContent='…'}
 if(status)status.textContent=auto?'オッズ自動更新中…':'オッズ更新中…';
 const raceKey=currentOddsRaceKey();
 try{
   // If the normal odds-tab refresh is already running, wait briefly rather
   // than failing immediately. The memo must only apply odds for its own race.
   let waited=0;
   while(oddsFetchInProgress&&waited<12000){
     await new Promise(resolve=>setTimeout(resolve,300));
     waited+=300;
   }
   if(oddsFetchInProgress)throw new Error('別のオッズ取得が続いています。少し待って再度更新してください。');
   const ok=await loadOdds(true);
   if(!ok)throw new Error('最新オッズを確認できませんでした。BOATERS連携の受信状況を確認してください。');
   if(!currentOddsFresh||!currentOddsCapturedAt||!Number.isFinite(Date.parse(currentOddsCapturedAt)))throw new Error('最新オッズの取得時刻を確認できません。');
   if(currentOddsRaceKey()!==raceKey)throw new Error('レースが切り替わったため、別レースのオッズ反映を中止しました。');
   const latest=Object.fromEntries(oddsBoardRows.map(x=>[x.ticket,Number(x.odds)]));
   const rows=currentOddsMemo();
   let updatedCount=0;
   rows.forEach(row=>{
     const value=Number(latest[row.ticket]);
     if(Number.isFinite(value)&&value>0){row.odds=value;row.oddsCapturedAt=currentOddsCapturedAt;updatedCount++;}
   });
   saveCurrentOddsMemo(rows);
   const time=new Date().toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
   if(status)status.textContent=(auto?'自動更新 ':'更新完了 ')+time+'｜'+updatedCount+'/'+rows.length+'点を反映';
   return true;
 }catch(error){
   if(status)status.textContent=(auto?'自動更新待ち：':'更新失敗：')+(error?.message||'再試行してください');
   return false;
 }finally{
   oddsMemoRefreshInProgress=false;
   if(button&&!auto){button.disabled=false;button.textContent='↻'}
 }
}
// Keep the memo's displayed odds in sync while the memo is open.
// The same 15-second cadence is used by the dedicated odds tab.
if(!window.__krestivaMemoOddsTimer){
 window.__krestivaMemoOddsTimer=setInterval(()=>{
   const panel=document.getElementById('oddsMemoPanel');
   if(panel?.classList.contains('open'))refreshOddsMemo(true);
 },15000);
}

// iOS Safari can restore a stale memo DOM from the back-forward cache.
// Rebuild the list from localStorage whenever the page is restored or returns to foreground.
if(!window.__krestivaMemoRestoreHooks){
 window.__krestivaMemoRestoreHooks=true;
 window.addEventListener('pageshow',()=>setTimeout(()=>{try{renderOddsMemo();}catch(error){const status=document.getElementById('oddsMemoUpdated');if(status)status.textContent='買い目メモの再表示に失敗しました：'+(error?.message||String(error));}},0));
 document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')setTimeout(()=>{try{renderOddsMemo();}catch(_){}},0);});
 window.addEventListener('focus',()=>setTimeout(()=>{try{renderOddsMemo();}catch(_){}},0));
}

function openOddsMemoAllocation(){
 if(!currentOddsMemo().length){alert('先に買い目を追加してください。');return}
 const current=document.getElementById('oddsMemoBudget')?.value||'0';
 const input=document.getElementById('oddsMemoAllocationBudget');
 if(input)input.value=current;
 const modal=document.getElementById('oddsMemoAllocationModal');if(modal)modal.hidden=false;
}
function closeOddsMemoAllocation(){const modal=document.getElementById('oddsMemoAllocationModal');if(modal)modal.hidden=true}
function applyOddsMemoAllocation(){
 const rows=currentOddsMemo();if(!rows.length){closeOddsMemoAllocation();return}
 const modalBudget=document.getElementById('oddsMemoAllocationBudget');
 const requested=Math.max(0,Math.round(Number(modalBudget?.value)||0));
 if(requested<=0){alert('金額を入力してください。');return}
 const panelBudget=document.getElementById('oddsMemoBudget');
 const mode=document.querySelector('input[name="oddsMemoAllocation"]:checked')?.value||'equal';
 const unit=100,count=rows.length;
 if(mode==='each'){
  const perTicket=Math.max(unit,Math.ceil(requested/unit)*unit);
  rows.forEach(row=>row.amount=perTicket);
 }else{
  // Every selected ticket receives at least 100 yen. If needed, total stake
  // may exceed the entered budget; the remainder is rounded up to 100-yen units.
  const totalUnits=Math.max(count,Math.ceil(requested/unit));
  const weights=rows.map(row=>mode==='payout'&&Number(row.odds)>0&&Number.isFinite(Number(row.odds))?1/Number(row.odds):1);
  const weightSum=weights.reduce((a,b)=>a+b,0);
  const extraUnits=totalUnits-count;
  const exactExtra=weights.map(w=>extraUnits*w/weightSum);
  const extra=exactExtra.map(n=>Math.floor(n));
  let remaining=extraUnits-extra.reduce((a,b)=>a+b,0);
  const order=exactExtra.map((n,i)=>({i,f:n-Math.floor(n)})).sort((a,b)=>b.f-a.f);
  for(let i=0;i<remaining;i++)extra[order[i%order.length].i]++;
  rows.forEach((row,i)=>row.amount=(1+extra[i])*unit);
 }
 const actual=memoTotalStake(rows);
 if(panelBudget)panelBudget.value=String(actual);
 if(modalBudget)modalBudget.value=String(actual);
 saveCurrentOddsMemo(rows);closeOddsMemoAllocation();
}
function changeOddsMemoAmount(ticket,value){
 const rows=currentOddsMemo();const row=rows.find(x=>x.ticket===ticket);if(!row)return;
 row.amount=Math.max(0,Math.round(Number(value)||0));saveCurrentOddsMemo(rows);
}
function sortOddsMemo(mode){
 oddsMemoSort=mode==='odds'?'odds':'ticket';
 document.getElementById('memoSortTicket')?.classList.toggle('active',oddsMemoSort==='ticket');
 document.getElementById('memoSortOdds')?.classList.toggle('active',oddsMemoSort==='odds');
 renderOddsMemo();
}
function renderOddsMemo(){
 const rows=currentOddsMemo();
 const memoRoot=document.getElementById('oddsMemoPanel');
 let panel=memoRoot?.querySelector('#oddsMemoItems');
 const content=memoRoot?.querySelector('.odds-memo-content');
 if(!panel&&content){
  panel=document.createElement('div');panel.id='oddsMemoItems';
  const foot=content.querySelector('.odds-memo-foot');
  if(foot)content.insertBefore(panel,foot);else content.appendChild(panel);
 }
 const count=memoRoot?.querySelector('#oddsMemoCount')||document.getElementById('oddsMemoCount');
 const total=memoRoot?.querySelector('#oddsMemoTotal')||document.getElementById('oddsMemoTotal');
 const label=memoRoot?.querySelector('#oddsMemoRace')||document.getElementById('oddsMemoRace');
 const budgetInput=memoRoot?.querySelector('#oddsMemoBudget')||document.getElementById('oddsMemoBudget');
 const stake=memoTotalStake(rows),combined=memoCombinedOdds(rows);
 const sorted=rows.slice().sort((a,b)=>oddsMemoSort==='odds'?(Number(a?.odds)||Infinity)-(Number(b?.odds)||Infinity):String(a?.ticket||'').localeCompare(String(b?.ticket||'')));
 const laneBg=['#f1f1f1','#222','#c9433e','#3477c8','#f7e34c','#439f88'];
 const laneFg=['#222','#fff','#fff','#fff','#222','#fff'];
 let html='';
 if(!sorted.length){
  html='<div class="odds-memo-empty">このレースの買い目はまだありません。AI予想またはサイコロから追加してください。</div>';
 }else{
  html=sorted.map((x,index)=>{
   try{
    const ticket=String(x?.ticket??ticketText(x)??'').replace(/\s/g,'').replace(/[‐‑‒–—−]/g,'-');
    const parts=ticket.split('-');
    if(!/^([1-6])-([1-6])-([1-6])$/.test(ticket))return '<div class="odds-memo-table-row"><div class="odds-memo-ticket">'+escHtml(ticket||('データ '+(index+1)))+'</div><div class="odds-memo-odd">—</div><div class="odds-memo-amount">—</div><div class="odds-memo-payout">組番を確認してください</div><button type="button" class="odds-memo-remove" onclick="removeOddsTicketFromMemo(\''+ticket+'\')">削除</button></div>';
    const amount=Math.max(0,Number(x?.amount)||0),odd=Number(x?.odds),payout=Number.isFinite(odd)&&odd>0?Math.round(amount*odd):null,profit=payout==null?null:payout-stake;
    const lanes=parts.map(n=>'<span class="odds-memo-lane" style="background:'+laneBg[Number(n)-1]+';color:'+laneFg[Number(n)-1]+'">'+n+'</span>').join(' − ');
    return '<article class="odds-memo-table-row odds-memo-card"><div class="odds-memo-ticket">'+lanes+'</div><div class="odds-memo-card-cell"><span class="odds-memo-cell-label">オッズ</span><strong class="odds-memo-odd">'+(Number.isFinite(odd)&&odd>0?odd.toFixed(1)+'倍':'—')+'</strong></div><div class="odds-memo-card-cell odds-memo-amount"><span class="odds-memo-cell-label">購入金額</span><input type="number" min="0" step="100" value="'+amount+'" aria-label="'+escHtml(ticket)+'の購入金額" onchange="changeOddsMemoAmount(\''+ticket+'\',this.value)"></div><div class="odds-memo-card-cell odds-memo-card-payout"><span class="odds-memo-cell-label">想定払戻・収支</span><strong class="odds-memo-payout">'+(payout==null?'—':payout.toLocaleString()+'円')+(profit==null?'':'<span class="odds-memo-profit '+(profit<0?'negative':'')+'">'+(profit>0?'+':'')+profit.toLocaleString()+'円</span>')+'</strong></div><button type="button" class="odds-memo-remove" aria-label="'+escHtml(ticket)+'を削除" onclick="removeOddsTicketFromMemo(\''+ticket+'\')">削除 ×</button></article>';
   }catch(error){return '<div class="odds-memo-table-row"><strong>表示エラー '+(index+1)+'</strong><span>'+escHtml(error?.message||String(error))+'</span></div>'}
  }).join('');
 }
 if(panel){
  panel.innerHTML=html;
  panel.dataset.savedCount=String(rows.length);
  panel.dataset.renderedCount=String(panel.querySelectorAll('.odds-memo-card').length);
 }
 if(count)count.textContent=String(rows.length);
 if(total)total.textContent=rows.length+'点｜合計 '+stake.toLocaleString()+'円';
 if(label)label.textContent=currentOddsRaceLabel();
 if(budgetInput&&document.activeElement!==budgetInput)budgetInput.value=String(stake);
 const combinedNode=document.getElementById('oddsMemoCombined');if(combinedNode)combinedNode.textContent=combined?combined.toFixed(2)+'倍':'—';
 const updated=document.getElementById('oddsMemoUpdated');
 if(updated)updated.textContent=panel?'表示 '+(panel.dataset.renderedCount||'0')+' / 保存 '+rows.length+' 点｜合計 '+stake.toLocaleString()+'円':'一覧欄を作成できません';
 if(panel&&rows.length&&Number(panel.dataset.renderedCount)!==rows.length){
  panel.innerHTML='<div class="odds-memo-empty" style="color:#b42318">買い目の表示に失敗しました。再読み込みしてください。（保存 '+rows.length+'点 / 表示 '+panel.querySelectorAll('.odds-memo-card').length+'点）</div>';
 }
}

function toggleOddsMemoHelp(button){
 const body=document.getElementById('oddsMemoHelpBody');
 if(!body)return;
 const expanded=button.getAttribute('aria-expanded')==='true';
 button.setAttribute('aria-expanded',String(!expanded));
 body.hidden=expanded;
}
function toggleOddsMemo(){
 const panel=document.getElementById('oddsMemoPanel');
 if(!panel)return;
 const opening=!panel.classList.contains('open');
 panel.classList.toggle('open',opening);
 if(!opening)document.querySelector('.odds-memo-fab')?.classList.remove('revealed');
 renderOddsMemo();
}
function openOddsMemoFromEdge(){
 const fab=document.querySelector('.odds-memo-fab');
 const panel=document.getElementById('oddsMemoPanel');
 if(!panel)return;
 const opening=!panel.classList.contains('open');
 panel.classList.toggle('open',opening);
 fab?.classList.remove('revealed');
 if(opening)renderOddsMemo();
}
(function initMemoEdgeSwipe(){
 const fab=document.querySelector('.odds-memo-fab');
 if(!fab||fab.dataset.edgeSwipeReady)return;
 fab.dataset.edgeSwipeReady='1';
 let startX=0,startY=0;
 fab.addEventListener('touchstart',event=>{
  const touch=event.touches&&event.touches[0];if(!touch)return;
  startX=touch.clientX;startY=touch.clientY;
 },{passive:true});
 fab.addEventListener('touchend',event=>{
  const touch=event.changedTouches&&event.changedTouches[0];if(!touch)return;
  const dx=touch.clientX-startX,dy=touch.clientY-startY;
  if(dx < -28 && Math.abs(dx)>Math.abs(dy)*1.25){
   event.preventDefault();
   fab.classList.add('revealed');
  }else if(dx > 28 && Math.abs(dx)>Math.abs(dy)*1.25){
   fab.classList.remove('revealed');
  }
 },{passive:false});
})();
function escHtml(value){return String(value??'').replace(/[&<>"]/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[ch]));}
function normalizeTicketRows(value){
 if(Array.isArray(value)) return value;
 if(value && typeof value==='object') return Object.entries(value).map(([ticket,odds])=>(
  odds && typeof odds==='object' ? {ticket,...odds} : {ticket,odds}
 ));
 return [];
}
function ticketText(item){
 return typeof item==='string'?item:String(item?.ticket??item?.combination??item?.bet??'');
}

async function openRacerProfile(racerNumber,racerName){
 if(!racerNumber){alert('選手登録番号が取得できません。');return;}
 const venue=Number(document.getElementById('venue')?.value||1),date=selectedRaceDate();
 const boats=raceData()?.boats||[];
 const racer=boats.find(item=>Number(item.racer_number)===Number(racerNumber))||{};
 let modal=document.getElementById('racerProfileModal');
 if(!modal){modal=document.createElement('div');modal.id='racerProfileModal';modal.className='racer-profile-modal';modal.innerHTML='<section class="racer-profile-panel" role="dialog" aria-modal="true"><div class="racer-profile-head"><div><h2 id="racerProfileTitle" style="margin:0;font-size:21px"></h2><small id="racerProfileSub" class="muted"></small></div><button type="button" class="racer-profile-close" onclick="closeRacerProfile()">閉じる</button></div><div id="racerProfileBody"></div></section>';modal.addEventListener('click',event=>{if(event.target===modal)closeRacerProfile();});document.body.appendChild(modal);}
 modal.style.display='flex';document.getElementById('racerProfileTitle').textContent=racerName+' 選手';document.getElementById('racerProfileSub').textContent='登録番号 '+racerNumber;
 const body=document.getElementById('racerProfileBody'),pct=v=>v==null||v===''?'—':Number(v).toFixed(1)+'%';
 const stat=(label,value)=>'<div class="racer-profile-stat"><small>'+label+'</small><strong>'+value+'</strong></div>';
 const grade=String(racer.racer_grade||racer.grade||racer.classification||'').toUpperCase();
 const gradeLabel=/^(A1|A2|B1|B2)$/.test(grade)?grade:'級別確認中';
 body.innerHTML='<div id="racerOfficialMeta"></div><div class="racer-profile-grid">'+stat('全国勝率',pct(racer.racer_win_rate))+stat('当地勝率',pct(racer.local_win_rate))+stat('全国2連率',pct(racer.national_top2_rate))+stat('全国3連率',pct(racer.national_top3_rate))+stat('当地2連率',pct(racer.local_top2_rate))+stat('当地3連率',pct(racer.local_top3_rate))+stat('モーター2連率',pct(racer.motor_top2_rate??racer.motor_win_rate))+stat('ボート2連率',pct(racer.boat_top2_rate??racer.boat_win_rate))+'</div><p class="racer-profile-note" id="racerProfileStatus">公式プロフィール成績を確認しています…</p><div id="racerProfileHistory"></div><a class="racer-profile-source" href="https://www.boatrace.jp/owpc/pc/data/racersearch/season?toban='+encodeURIComponent(racerNumber)+'" target="_blank" rel="noopener">公式選手プロフィール・期別成績 ↗</a><a class="racer-profile-source" href="https://www.boatrace.jp/owpc/pc/data/racersearch/course?toban='+encodeURIComponent(racerNumber)+'" target="_blank" rel="noopener">公式コース別成績 ↗</a>';
 try{
  const officialResponse=await fetch('/api/racer/'+encodeURIComponent(racerNumber)+'/profile',{cache:'no-store'});
  if(officialResponse.ok){
   const official=await officialResponse.json(),season=official.season||{};
   const meta=document.getElementById('racerOfficialMeta');
   const fields=[['級別',official.grade],['登録期',official.期],['支部',official.branch],['出身地',official.hometown],['生年月日',official.birth_date],['身長',official.height_cm?official.height_cm+'cm':null],['体重',official.weight_kg?official.weight_kg+'kg':null],['血液型',official.blood_type],['期別集計期間',season.period],['期別勝率',season.win_rate],['期別2連対率',season.top2_rate?season.top2_rate+'%':null],['期別3連対率',season.top3_rate?season.top3_rate+'%':null],['出走回数',season.starts?season.starts+'回':null],['優出／優勝',season.podiums!=null?season.podiums+'回／'+(season.wins??'—')+'回':null],['平均ST',season.average_st],['能力指数',season.ability]];
   meta.innerHTML='<div class="racer-profile-grade">'+(official.grade||'級別未取得')+'</div><div class="racer-profile-grid">'+fields.filter(([k,v])=>v!=null&&v!=='').map(([k,v])=>stat(k,String(v))).join('')+'</div>';
   const cleanRate=value=>{const raw=String(value??'').trim().replace(/%+$/,'');return raw?raw+'%':'—';};
   const courseRows=Object.entries(official.course||{}).map(([lane,v])=>'<div class="racer-profile-stat"><small>'+lane+'コース</small><strong>3連対 '+cleanRate(v.top3_rate)+'</strong><small>進入 '+cleanRate(v.entry_rate)+' ／ 平均ST '+(v.average_st||'—')+' ／ ST順 '+(v.start_order||'—')+'</small></div>').join('');
   if(courseRows)meta.insertAdjacentHTML('beforeend','<h3>コース別成績（公式）</h3><div class="racer-profile-grid">'+courseRows+'</div>');
   document.getElementById('racerProfileStatus').textContent='BOAT RACE公式プロフィール・コース別成績を取得しました。';
  }
 }catch(officialError){document.getElementById('racerProfileStatus').textContent='公式プロフィールの取得に失敗しました。公式ページへのリンクから確認できます。';}
 try{
  const response=await fetch('/api/racer/'+encodeURIComponent(racerNumber)+'/statistics?venue='+encodeURIComponent(venue)+'&date='+encodeURIComponent(date),{cache:'no-store'});
  const data=await response.json();if(!response.ok)throw new Error(data.detail||'過去成績は現在取得できません。');
  const block=(label,obj)=>'<div class="racer-profile-stat"><small>'+label+'（'+(obj?.starts??0)+'走）</small><strong>1着 '+pct(obj?.win_rate)+'</strong><small>2連 '+pct(obj?.top2_rate)+' ／ 3連 '+pct(obj?.top3_rate)+'</small></div>';
  const recent=(data.recent10_results||[]).slice(0,10).map(row=>'<div class="racer-profile-history">'+String(row.date||'').slice(0,10)+'｜'+String(row.venue||'場—')+'｜'+String(row.lane||'—')+'号艇｜'+String(row.place||'—')+'着</div>').join('')||'<p class="racer-profile-note">直近成績データはありません。</p>';
  document.getElementById('racerProfileHistory').innerHTML='<h3>直近6か月・コース別成績</h3><div class="racer-profile-grid">'+block('全国',data.recent6m)+block('当地',data.local_6m)+Object.entries(data.lane_6m||{}).map(([lane,v])=>block(lane+'コース',v)).join('')+'</div><h3>直近10走</h3>'+recent;
  document.getElementById('racerProfileStatus').textContent='集計元：'+String(data.source||'保存済み競走成績')+'。'+String(data.note||'');
 }catch(error){document.getElementById('racerProfileStatus').textContent='過去成績は現在取得できません。基本情報・今節データを表示しています。'+String(error.message||'');}
}
function closeRacerProfile(){const modal=document.getElementById('racerProfileModal');if(modal)modal.style.display='none';}
function renderRacerPhotoGrid(boats,meetingStats=null){
 const root=document.getElementById('racerPhotoGrid');
 if(!root)return;
 const laneColors=['#f2f2f2','#252525','#d93434','#2476d2','#f3d72e','#079b80'];
 const laneText=['#222','#fff','#fff','#fff','#222','#fff'];
 const esc=value=>String(value??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
 const fmt=(value,digits=2)=>value===null||value===undefined||value===''?'—':Number.isFinite(Number(value))?Number(value).toFixed(digits):'—';
 if(!Array.isArray(boats)||!boats.length){root.innerHTML='<p class="muted">出走選手データがありません。</p>';return;}
 const sorted=[...boats].sort((a,b)=>Number(a.boat)-Number(b.boat));
 const fastest=[...new Set(sorted.map(b=>b.exhibition_time).filter(v=>v!=null&&Number.isFinite(Number(v))).map(Number))].sort((a,b)=>a-b);
 const bestTime=fastest[0],secondTime=fastest[1];
 const rows=sorted.map(b=>{
   const lane=Math.max(1,Math.min(6,Number(b.boat)||1));
   const number=String(b.racer_number||'').replace(/\D/g,'');
   const name=esc(b.racer||'選手名未取得');
   const gradeRaw=String(b.racer_grade??b.grade??b.classification??'').trim().toUpperCase();
   const grade=/^(A1|A2|B1|B2)$/.test(gradeRaw)?gradeRaw:'級別未取得';
   const photo=number.length===4?'https://www.boatrace.jp/racerphoto/'+encodeURIComponent(number)+'.jpg':'';
   const portrait=photo
    ?'<img class="racer-compare-photo" src="'+photo+'" alt="'+name+' 選手写真" loading="lazy" referrerpolicy="no-referrer" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><span class="racer-compare-photo racer-compare-photo-fallback" hidden>'+lane+'</span>'
    :'<span class="racer-compare-photo racer-compare-photo-fallback">'+lane+'</span>';
   const time=b.exhibition_time==null?null:Number(b.exhibition_time);
   const timeClass=time===null?'':time===bestTime?'entry-best':time===secondTime?'entry-second':'';
   const st=b.start_timing==null?'—':Number(b.start_timing)<0?'F'+Math.abs(Number(b.start_timing)).toFixed(2):fmt(b.start_timing,2);
   const meetingRows=meetingStats?.racers?.[number]||[];
   const meetingHtml=meetingRows.length?meetingRows.map(item=>{
    const rawDate=String(item.date||'').replace(/[^0-9]/g,'');
    const date=rawDate.length===8?rawDate.slice(4,6)+'/'+rawDate.slice(6,8):String(item.date||'').slice(5).replace('-','/');
    const finish=String(item.finish||'—');
    const finishLabel=/^[1-6]$/.test(finish)?finish+'着':finish;
    const course=Number(item.course);
    const courseLabel=Number.isInteger(course)&&course>=1&&course<=6?course+'号艇':'艇番—';
    const rawSt=String(item.start_timing||'').trim();
    const stLabel=!rawSt?'ST —':('ST '+(rawSt.startsWith('F')?rawSt:(rawSt.startsWith('.')?'0'+rawSt:rawSt)));
    return esc(date+' '+(item.race_no?Number(item.race_no)+'R':'—R')+'｜'+courseLabel+'→'+finishLabel+'｜'+stLabel);
   }).join('<br>'):(meetingStats?.refreshing?'直近7日分の公式Kデータを補完中…':(meetingStats?.checked?'直近7日分を確認しましたが該当記録なし（公開データ未取得の可能性あり）':'公式K未取得'));
   return '<article class="racer-compare-card">'+
    '<div class="racer-compare-lane"><span style="background:'+laneColors[lane-1]+';color:'+laneText[lane-1]+'">'+lane+'</span></div>'+
    '<div class="racer-compare-content"><div class="racer-compare-main">'+
     '<div class="racer-compare-person">'+portrait+'<div class="racer-compare-name"><button type="button" class="racer-profile-link" onclick="openRacerProfile('+Number(number||0)+',\''+name.replace(/'/g,"&#39;")+'\')">'+name+'</button><small>登録 '+(number||'—')+'</small><small class="racer-grade-badge"'+(grade==='級別未取得'?' hidden':'')+'>'+grade+'</small></div></div>'+
     '<div class="racer-compare-rates"><div class="racer-compare-rate"><small>全国勝率</small><strong>'+fmt(b.racer_win_rate)+'</strong></div><div class="racer-compare-rate"><small>当地勝率</small><strong>'+fmt(b.local_win_rate)+'</strong></div></div>'+
    '</div><details class="racer-compare-details"><summary>詳細データ・節間成績を見る</summary>'+
     '<div class="racer-detail-grid">'+
      '<div class="racer-detail-cell"><small>モーター2連率</small><strong>'+fmt(b.motor_top2_rate??b.motor_win_rate)+'%</strong></div>'+
      '<div class="racer-detail-cell"><small>ボート2連率</small><strong>'+fmt(b.boat_top2_rate??b.boat_win_rate)+'%</strong></div>'+
      '<div class="racer-detail-cell"><small>展示進入</small><strong>'+fmt(b.course_number,0)+'</strong></div>'+
      '<div class="racer-detail-cell '+timeClass+'"><small>展示タイム</small><strong>'+fmt(time,2)+'</strong></div>'+
      '<div class="racer-detail-cell"><small>展示ST</small><strong>'+st+'</strong></div>'+
     '</div><div class="racer-meeting-history"><strong>節間成績（直近7日・公式Kファイル）</strong>'+meetingHtml+'</div>'+
    '</details></div></article>';
  }).join('');
  const trendCards=sorted.map(b=>{
   const number=String(b.racer_number||'').replace(/\D/g,'');
   const history=[...(meetingStats?.racers?.[number]||[])].sort((a,b)=>{
    const da=String(a.date||'');const db=String(b.date||'');
    return db.localeCompare(da)||(Number(b.race_no||0)-Number(a.race_no||0));
   });
   const latest=history.slice(0,3);
   const finishes=latest.map(x=>{const raw=String(x.finish||'').trim().toUpperCase();return /^[1-6]$/.test(raw)?raw+'着':(raw?raw+'（特殊記録）':'記録不明');});
   const lane=Math.max(1,Math.min(6,Number(b.boat)||1));
   const avg=latest.map(x=>{const raw=String(x.finish||'').trim();return /^[1-6]$/.test(raw)?Number(raw):null;}).filter(n=>n!==null);
   const average=avg.length?(avg.reduce((a,v)=>a+v,0)/avg.length).toFixed(1)+'着':'—';
   const specialCount=latest.length-avg.length;
   let trendLabel='保留',trendMark='・',trendColor='#9db2c8';
   if(latest.length===3&&avg.length===3){
    const previousAverage=(avg[1]+avg[2])/2;
    if(avg[0]<=previousAverage-1){trendLabel='上向き';trendMark='↑';trendColor='#55d6a4';}
    else if(avg[0]>=previousAverage+1){trendLabel='下降';trendMark='↓';trendColor='#ff9b91';}
    else{trendLabel='横ばい';trendMark='→';trendColor='#9fc8f0';}
   }
   const trendBadge='<small style="display:block;white-space:normal;word-break:keep-all;overflow-wrap:anywhere;width:auto;max-width:100%;margin-top:4px;color:'+trendColor+';font-size:10px;font-weight:700;line-height:1.35">'+trendMark+' '+trendLabel+(specialCount?'（特殊記録あり）':'')+'</small>';
   return '<div style="display:grid;grid-template-columns:28px minmax(0,1fr);gap:7px;align-items:start;padding:9px;border:1px solid #35536f;border-radius:9px;background:#102b45;min-width:0">'+
    '<strong style="display:grid;place-items:center;width:28px;height:28px;border-radius:7px;background:'+laneColors[lane-1]+';color:'+laneText[lane-1]+'">'+lane+'</strong>'+
    '<div style="min-width:0;display:block"><strong style="display:block;min-height:20px;line-height:1.25;font-size:11px;color:#f3f8ff;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">'+esc(String(b.racer||'選手名未取得').replace(/\s+/g,''))+'</strong>'+
    '<div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:4px">'+(finishes.length?finishes.map(v=>'<span style="display:inline-block;white-space:nowrap;word-break:keep-all;padding:3px 6px;border-radius:5px;background:#1d4260;color:#e7f2fc;font-size:10px;line-height:1.3">'+esc(v.replace('（特殊記録）','・特殊'))+'</span>').join(''):'<span style="font-size:10px;color:#b8cadd">記録なし</span>')+'</div>'+
    '<div style="display:flex;align-items:baseline;justify-content:space-between;gap:5px;flex-wrap:wrap;margin-top:5px"><strong style="color:#fff;font-size:13px;white-space:nowrap">平均 '+average+'</strong><span style="color:#b8cadd;font-size:9px;white-space:nowrap">記録 '+latest.length+'件／平均対象 '+avg.length+'件</span></div>'+trendBadge+'</div></div>';
  }).join('');
  const trendPanel='<section style="margin:0 0 12px;padding:11px;border:1px solid #3d6688;border-radius:12px;background:#0b2038;color:#edf6ff">'+
   '<div style="display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;column-gap:8px;row-gap:3px"><strong style="font-size:13px;line-height:1.35;min-width:0">02-01 選手コンディション<br>02-02 成績トレンド</strong><span style="font-size:10px;line-height:1.3;color:#b9d4e9;text-align:right;white-space:nowrap">公式K<br>直近7日</span></div>'+
   '<p style="margin:4px 0 7px;color:#c6d8e8;font-size:10px!important;line-height:1.35!important">直近3走の着順・平均。記録なしは評価しません。</p>'+
   '<div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px">'+trendCards+'</div>'+
   '<p style="margin:8px 0 0;color:#a9c2d8;font-size:10px;line-height:1.45">※傾向は直近3走の着順比較による簡易表示です。3走の数値が揃わない場合は判定保留。平均着順は表示記録のみの単純平均で、開催節の成績とは限りません。</p></section>';
  root.innerHTML=trendPanel+'<div class="racer-compare-list">'+rows+'</div><p class="entry-table-note">選手名を押すとプロフィールを確認できます。詳細データではモーター・ボート・展示タイム・ST・節間成績を確認できます。</p>';
  const gradeTargets=[...root.querySelectorAll('.racer-compare-card')];
  const gradeJobs=gradeTargets.map(card=>{
    const link=card.querySelector('.racer-profile-link'),badge=card.querySelector('.racer-grade-badge');
    return {number:String(link?.getAttribute('onclick')||'').match(/openRacerProfile\((\d+)/)?.[1],badge};
  }).filter(item=>item.number&&item.badge);
  (async()=>{
    for(let i=0;i<gradeJobs.length;i+=2){
      await Promise.all(gradeJobs.slice(i,i+2).map(async item=>{
        try{
          const response=await fetch('/api/racer/'+encodeURIComponent(item.number)+'/profile',{cache:'no-store'});
          if(!response.ok)return;
          const profile=await response.json(),grade=String(profile.grade||'').toUpperCase();
          if(/^(A1|A2|B1|B2)$/.test(grade)){item.badge.textContent=grade;item.badge.hidden=false;}
        }catch(_){}
      }));
    }
  })();
}
async function loadMeetingResultsForCurrentRace(boats){
 const venue=document.getElementById('venue')?.value;
 const raceNo=Number(document.getElementById('race')?.value);
 const date=selectedRaceDate();
 const ids=(boats||[]).map(b=>Number(b.racer_number)).filter(n=>Number.isInteger(n)&&n>0);
 if(!venue||!raceNo||!ids.length)return null;
 const query=new URLSearchParams({date,racers:ids.join(',')});
 const base='/api/venue/'+encodeURIComponent(venue)+'/meeting-results?'+query.toString();
 const readHistory=async()=>{
  const response=await fetch(base,{cache:'no-store'});
  if(!response.ok)throw new Error('meeting history '+response.status);
  return await response.json();
 };
 try{
  const initial=await readHistory();
  if(initial.available)return initial;
  const refreshUrl='/api/venue/'+encodeURIComponent(venue)+'/meeting-results/refresh?date='+encodeURIComponent(date);
  const refreshResponse=await fetch(refreshUrl,{method:'POST',cache:'no-store'});
  if(!refreshResponse.ok)return {...initial,checked:true};
  const refresh=await refreshResponse.json();
  if(!refresh.accepted&&!refresh.running)return {...initial,checked:true};
  const pending={...initial,refreshing:true};
  // Refresh the bounded seven-day archive in the background so the race screen stays usable.
  window.setTimeout(async()=>{
   for(let attempt=0;attempt<24;attempt++){
    await new Promise(resolve=>window.setTimeout(resolve,4000));
    let latest=null;
    try{latest=await readHistory();}catch(_){}
    if(latest?.available){
     const stillSelected=String(document.getElementById('venue')?.value)===String(venue)
      &&Number(document.getElementById('race')?.value)===raceNo
      &&selectedRaceDate()===date;
     if(stillSelected)renderRacerPhotoGrid(boats,latest);
     return;
    }
   }
   const stillSelected=String(document.getElementById('venue')?.value)===String(venue)
    &&Number(document.getElementById('race')?.value)===raceNo
    &&selectedRaceDate()===date;
   if(stillSelected)renderRacerPhotoGrid(boats,{available:false,checked:true,racers:{}});
  },1000);
  return pending;
 }catch(_){return {available:false,racers:{},checked:true}}
}

function renderRaceRiskPanel(root,data){
 const race=raceData(),boats=Array.isArray(race.boats)?race.boats:[];
 const ranking=Array.isArray(data?.boat_ranking)?data.boat_ranking:[];
 const coverage=data?.evidence_coverage||{};
 const missingOdds=Number(data?.missing_odds_count??Math.max(0,Number(data?.candidate_count||0)-Number(data?.priced_ticket_count||0)));
 const validTime=Number(coverage.exhibition??0);
 const validSt=Number(coverage.start_timing??0);
 const missingTimeBoats=Array.isArray(coverage.exhibition_missing_boats)?coverage.exhibition_missing_boats:[];
 const missingStBoats=Array.isArray(coverage.start_timing_missing_boats)?coverage.start_timing_missing_boats:[];
 const inside=data?.low_odds_stake_signal?.inside_escape||null;
 const sashi=data?.sashi_scenario||null;
 const headRank=ranking.length?Math.min(...ranking.map(x=>Number(x.rank??999)).filter(Number.isFinite)):null;
 const reasons=[];
 if(validTime<6)reasons.push('展示タイム '+validTime+'/6艇');
 if(validSt<6)reasons.push('ST '+validSt+'/6艇');
 if(missingOdds>0)reasons.push('未取得オッズ '+missingOdds+'点');
 if(inside&&!inside.candidate)reasons.push('イン逃げ条件未達');
 if(sashi?.candidate)reasons.push('差しシナリオあり');
 if(headRank!=null&&headRank>2)reasons.push('頭候補の順位を要確認');
 const dataComplete=validTime===6&&validSt===6&&missingOdds===0;
 let level='判定保留',tone='pending',summary='必要データが揃っていないため、危険度を確定しません。';
 if(dataComplete){
  const signals=(inside&&!inside.candidate?1:0)+(sashi?.candidate?1:0)+(headRank!=null&&headRank>2?1:0);
  if(signals>=2){level='高注意';tone='high';summary='展開上の注意サインが複数あります。無理な購入は避けてください。';}
  else if(signals===1){level='注意';tone='medium';summary='注意サインがあります。頭候補と買い目を再確認してください。';}
  else{level='低注意';tone='low';summary='取得済みデータ上の注意サインは少なめです。的中を保証する判定ではありません。';}
 }
 const panel=document.createElement('section');panel.className='head-evidence race-risk-panel';
 panel.style.cssText='margin:6px 0 10px;padding:10px 12px;border:1px solid '+(tone==='high'?'#e4a1a1':tone==='medium'?'#e8cf8a':'#cbd5e1')+';border-radius:12px;background:var(--card-bg,rgba(127,127,127,.06))';
 const heading=document.createElement('h3');heading.textContent='AIレース危険度判定';heading.style.margin='0 0 6px';panel.append(heading);
 const status=document.createElement('div');status.className='result-status '+(tone==='high'?'bad':tone==='low'?'good':'');status.textContent=level+'｜'+summary;panel.append(status);
 const detail=document.createElement('p');detail.className='muted';detail.textContent='有効データ確認：展示 '+validTime+'/6艇・有効ST '+validSt+'/6艇・オッズ不足 '+missingOdds+'点';panel.append(detail);
 if(missingTimeBoats.length||missingStBoats.length){
  const missing=document.createElement('p');missing.className='muted';
  const parts=[];
  if(missingTimeBoats.length)parts.push('展示未取得：'+missingTimeBoats.map(x=>x+'号艇').join('・'));
  if(missingStBoats.length)parts.push('有効ST不足：'+missingStBoats.map(x=>x+'号艇').join('・'));
  missing.textContent=parts.join(' ／ ');panel.append(missing);
 }
 const note=document.createElement('p');note.className='muted';note.textContent=reasons.length?'注意材料：'+reasons.join(' ／ '):'追加の注意材料は検出されていません。';
 panel.append(note);
 const disclaimer=document.createElement('small');disclaimer.className='muted';disclaimer.textContent='参考判定です。過去の検証で予測性能が確認された確率ではありません。データ不足時は判定保留とし、資金配分の可否を自動変更しません。';panel.append(disclaimer);
 root.append(panel);
}
function renderExhibitionGraphic(root){
 const race=raceData(),boats=Array.isArray(race.boats)?race.boats:[];
 const panel=document.createElement('section');panel.className='head-evidence exhibition-graphic';
 const heading=document.createElement('h3');heading.textContent='展示データ・ビジュアル一覧';panel.append(heading);
 const caption=document.createElement('p');caption.className='muted';caption.textContent='展示タイムとSTを6艇で比較。データ未取得は「未取得」と表示し、推測値は補いません。';panel.append(caption);
 const validTime=boats.map(b=>b.exhibition_time).filter(v=>v!=null&&Number.isFinite(Number(v))).map(Number);
 const validSt=boats.map(b=>b.start_timing).filter(v=>v!=null&&Number.isFinite(Number(v))).map(v=>Math.abs(Number(v)));
 const minTime=validTime.length?Math.min(...validTime):0,maxTime=validTime.length?Math.max(...validTime):1;
 const maxSt=validSt.length?Math.max(...validSt):1;
 const laneColors=['#f5f5f5','#222222','#d94b4b','#2676d2','#e9c52c','#26945b'];
 const laneText=['#222','#fff','#fff','#fff','#222','#fff'];
 const rows=boats.map((b,i)=>{
  const time=b.exhibition_time==null?null:Number(b.exhibition_time);
  const st=b.start_timing==null?null:Number(b.start_timing);
  const timeWidth=time==null?0:Math.max(3,((maxTime-time)/(Math.max(.001,maxTime-minTime)))*190+8);
  const stWidth=st==null?0:Math.max(3,((maxSt-Math.abs(st))/(Math.max(.001,maxSt))*190)+8);
  const name=String(b.racer||'選手名未取得').slice(0,12);
  const stLabel=st==null?'未取得':(st<0?'F'+Math.abs(st).toFixed(2):st.toFixed(2));
  return '<g transform="translate(0 '+(i*39+8)+')"><rect x="8" y="0" width="30" height="27" rx="5" fill="'+laneColors[i]+'" stroke="#888"/><text x="23" y="19" text-anchor="middle" font-size="14" font-weight="700" fill="'+laneText[i]+'">'+(i+1)+'</text><text x="48" y="18" font-size="12" fill="currentColor">'+escHtml(name)+'</text><rect x="190" y="5" width="190" height="16" rx="4" fill="#888" opacity=".15"/>'+(time==null?'':'<rect x="190" y="5" width="'+timeWidth.toFixed(1)+'" height="16" rx="4" fill="#2676d2"/>')+'<text x="388" y="18" font-size="12" fill="currentColor">'+(time==null?'未取得':time.toFixed(2)+'秒')+'</text><rect x="460" y="5" width="130" height="16" rx="4" fill="#888" opacity=".15"/>'+(st==null?'':'<rect x="460" y="5" width="'+(stWidth/190*130).toFixed(1)+'" height="16" rx="4" fill="#26945b"/>')+'<text x="598" y="18" font-size="12" fill="currentColor">'+escHtml(stLabel)+'</text></g>';
 }).join('');
 const svg=document.createElement('div');svg.style.cssText='width:100%;overflow-x:auto';
 svg.innerHTML='<svg viewBox="0 0 660 250" role="img" aria-label="6艇の展示タイムと展示STの比較" style="display:block;width:100%;min-width:330px;height:auto"><text x="190" y="13" font-size="11" fill="currentColor">展示タイム（速いほど長い）</text><text x="460" y="13" font-size="11" fill="currentColor">ST（0に近いほど長い）</text><g transform="translate(0 18)">'+rows+'</g></svg>';
 panel.append(svg);
 const order=boats.filter(b=>b.exhibition_time!=null).slice().sort((a,b)=>Number(a.exhibition_time)-Number(b.exhibition_time));
 const stOrder=boats.filter(b=>b.start_timing!=null).slice().sort((a,b)=>Math.abs(Number(a.start_timing))-Math.abs(Number(b.start_timing)));
 const ranks=document.createElement('p');ranks.className='muted';ranks.textContent='展示タイム順位：'+(order.length?order.map((b,i)=>(i+1)+'位 '+b.boat+'号艇').join(' ／ '):'未取得')+'\nST順位：'+(stOrder.length?stOrder.map((b,i)=>(i+1)+'位 '+b.boat+'号艇').join(' ／ '):'未取得');ranks.style.whiteSpace='pre-wrap';panel.append(ranks);
 root.append(panel);
}
let analysisOddsRecoveryInProgress=false;
let analysisOddsRecoveryRaceKey='';
function currentAnalysisOddsRaceKey(){
 return [document.getElementById('raceDate')?.value||localDateString(),document.getElementById('venue')?.value||'',document.getElementById('race')?.value||''].join('|');
}
async function autoRecoverAnalysisOdds(manual=false){
 const key=currentAnalysisOddsRaceKey();
 if(analysisOddsRecoveryInProgress||(!manual&&analysisOddsRecoveryRaceKey===key))return false;
 analysisOddsRecoveryInProgress=true;
 analysisOddsRecoveryRaceKey=key;
 const panel=document.querySelector('#result .ai-odds-refresh-action');
 const button=panel?.querySelector('button');
 const help=panel?.querySelector('small');
 let recovered=false;
 try{
  const maxAttempts=4;
  for(let attempt=1;attempt<=maxAttempts;attempt++){
   if(currentAnalysisOddsRaceKey()!==key)break;
   const percent=Math.round((attempt/maxAttempts)*100);
   if(button){button.disabled=true;button.textContent='高速再取得 '+percent+'%（'+attempt+'/'+maxAttempts+'）';}
   if(help)help.textContent='保存済み最新オッズを確認中 '+percent+'%。取得できた時点でAI予想と合成オッズを更新します。';
   // Do not let a previous request block the retry loop for several seconds.
   for(let wait=0;oddsFetchInProgress&&wait<8;wait++)await new Promise(resolve=>setTimeout(resolve,250));
   if(currentAnalysisOddsRaceKey()!==key)break;
   if(oddsFetchInProgress)break;
   const ok=await loadOdds(true);
   if(ok&&currentAnalysisOddsRaceKey()===key){
    if(button)button.textContent='取得確認・予想を更新中…';
    await analyzeCore(true);
    const latest=lastRideSideFundData||{};
    const missing=Number(latest.missing_odds_count??Math.max(0,Number(latest.candidate_count||0)-Number(latest.priced_ticket_count||0)));
    if(missing===0){recovered=true;break;}
   }
   // Short backoff: the server-side watcher continues independently.
   if(attempt<maxAttempts)await new Promise(resolve=>setTimeout(resolve,700));
  }
  if(!recovered&&currentAnalysisOddsRaceKey()===key){
   if(button){button.disabled=false;button.textContent='オッズを手動で再確認';}
   if(help)help.textContent='自動再取得を4回行いましたが、必要なオッズを確認できませんでした。推測せず判定保留のままです。BOATERSで対象レースの3連単オッズを表示し、Safari連携後に再確認できます。';
  }
  return recovered;
 }catch(error){
  if(currentAnalysisOddsRaceKey()===key){
   if(button){button.disabled=false;button.textContent='オッズを手動で再確認';}
   if(help)help.textContent='自動再取得に失敗しました：'+(error?.message||String(error))+'。判定保留のままです。';
  }
  return false;
 }finally{analysisOddsRecoveryInProgress=false;}
}
async function savePassDecisionFromAnalysis(data,stake){
 // Only persist a race when the existing AI signal explicitly says "skip".
 if(stake?.tier!=="見送り")return;
 const raceDate=String(data.race_date||"").replace(/-/g,"");
 const venue=Number(data.venue||data.venue_code||0);
 const raceNo=Number(data.race_no||data.race||0);
 if(!/^\d{8}$/.test(raceDate)||!Number.isInteger(venue)||venue<1||venue>24||!Number.isInteger(raceNo)||raceNo<1||raceNo>12)return;
 const key=raceDate+"-"+venue+"-"+raceNo;
 window.__krPassDecisionSaveKeys=window.__krPassDecisionSaveKeys||new Set();
 if(window.__krPassDecisionSaveKeys.has(key))return;
 window.__krPassDecisionSaveKeys.add(key);
 const modelKeys=["new_ai_v2","legacy_ai","rideside","krestiva_character"];
 try{
  const response=await fetch("/api/verification/model-race/"+raceDate+"/"+venue+"/"+raceNo,{cache:"no-store",headers:{Accept:"application/json"}});
  const snapshot=await response.json();
  if(!response.ok||snapshot.available===false)throw new Error(snapshot.reason||("HTTP "+response.status));
  const models=snapshot.models||{};
  const cleanTickets=value=>{
   const rows=Array.isArray(value)?value:[];
   return [...new Set(rows.map(item=>String(typeof item==="string"?item:(item&&item.ticket)||"").trim().replace(/[－−]/g,"-").replace(/\s/g,""))
    .filter(ticket=>/^[1-6]-[1-6]-[1-6]$/.test(ticket)&&new Set(ticket.split("-")).size===3))];
  };
  const modelTicketCounts={};
  const modelSources={};
  const ticketSets={};
  for(const modelKey of modelKeys){
   const model=models[modelKey];
   const tickets=cleanTickets(model?.tickets);
   modelTicketCounts[modelKey]=tickets.length;
   modelSources[modelKey]=String(model?.source_label||"");
   if(model&&tickets.length)ticketSets[modelKey]=tickets;
  }
  const allModelsComplete=modelKeys.every(modelKey=>Array.isArray(models[modelKey]?.tickets)&&modelTicketCounts[modelKey]>0);
  const ticketUnion=allModelsComplete?[...new Set(modelKeys.flatMap(modelKey=>ticketSets[modelKey]))]:[];
  // An explicit AI skip is a skip record even when four-model result verification is still pending.
  const verdict="見送り候補";
  const reasons=[String(stake.reason||"AIの厚張り判定が見送り")];
  if(!allModelsComplete)reasons.push("4モデルすべての独立保存買い目が揃っていないため、結果照合は判定保留にします。");
  else if(!ticketUnion.length)reasons.push("4モデルの保存買い目が空のため、結果照合は判定保留にします。");
  const save=await fetch("/api/verification/pass-decisions",{
   method:"POST",headers:{"Content-Type":"application/json","Accept":"application/json"},
   body:JSON.stringify({
    race_date:raceDate,venue_code:String(venue),race_no:raceNo,verdict,reasons,
    evidence:{
     ticket_union:ticketUnion,
     model_ticket_counts:modelTicketCounts,
     model_source_labels:modelSources,
     model_keys_complete:allModelsComplete,
     skip_decision_explicit:true,
     stake_tier:String(stake.tier||""),
     stake_reason:String(stake.reason||""),
     combined_odds:stake.combined_odds??data.combined_odds??null
    }
   })
  });
  const saved=await save.json();
  if(!save.ok||!saved.saved)throw new Error(saved.detail||("HTTP "+save.status));
  window.__krPassDecisionLastSaved=key;
  const status=document.getElementById("passDecisionStatus");
  if(status)status.textContent="見送り判断を自動保存しました｜"+raceDate+"｜"+venue+"場 "+raceNo+"R｜"+verdict;
  if(typeof window.loadPassDecisionHistory==="function")window.loadPassDecisionHistory();
 }catch(error){
  window.__krPassDecisionSaveKeys.delete(key);
  console.warn("[KRESTIVA] pass-decision auto-save failed",error);
  const status=document.getElementById("passDecisionStatus");
  if(status)status.textContent="見送り記録の自動保存に失敗しました。検証画面で再読み込みしてください。";
 }
}

function renderAnalysis(data){
 // Attach the selected race context explicitly; the analysis API payload may omit it.
 data.race_date=(document.getElementById('raceDate')?.value||localDateString());
 data.venue=Number(document.getElementById('venue')?.value)||Number(data.venue_code)||Number(data.venue_id)||0;
 data.race_no=Number(document.getElementById('race')?.value)||Number(data.race_no)||Number(data.race)||0;
 lastRideSideFundData=data;
 try{localStorage.setItem(LAST_RIDE_SIDE_FUND_KEY,JSON.stringify(data));}catch(_savePredictionError){}
 const root=document.getElementById('result');root.className='result-view';root.innerHTML='';
 // Render the AI race risk panel in the served app bundle, directly below the judgement banner.
 try{renderRaceRiskPanel(root,data)}catch(error){console.warn('[KRESTIVA AI] race risk panel render failed',error);const fallback=document.createElement('section');fallback.className='head-evidence race-risk-panel';fallback.innerHTML='<h3>AIレース危険度判定</h3><p>表示処理でエラーが発生しました。詳細を確認してください。</p>';root.append(fallback);}
 const status=data.race_judgement?.status||'判定保留';
 const statusClass=status.includes('条件クリア')?'good':status.includes('見送り')?'bad':'';
 const statusBox=document.createElement('div');statusBox.className='result-status '+statusClass;statusBox.textContent=status+'：'+(data.race_judgement?.reason||'');root.append(statusBox);

 const kpis=document.createElement('div');kpis.className='result-summary';
 const metrics=[['頭候補',(Array.isArray(data.heads)?data.heads:[]).map(x=>x+'号艇').join('・')||'—'],['買い目',(data.candidate_count??0)+'点'],['オッズ取得',(data.priced_ticket_count??0)+' / '+(data.candidate_count??0)+'点'],['合成オッズ',data.combined_odds==null?'算出不可':Number(data.combined_odds).toFixed(2)+'倍']];
 metrics.forEach(([label,value])=>{const box=document.createElement('div');box.className='result-kpi';box.innerHTML='<small>'+escHtml(label)+'</small><strong>'+escHtml(value)+'</strong>';kpis.append(box)});root.append(kpis);
 // AI head-to-head: compare the live ranking with the existing shadow-only
 // experimental course-evidence ranking from the same six-boat analysis.
 const duelRows=Array.isArray(data.boat_ranking)?data.boat_ranking:[];
 if(duelRows.length===6&&duelRows.every(row=>Number.isFinite(Number(row.experimental_score))&&Number.isFinite(Number(row.experimental_rank)))){
  const duel=document.createElement('section');duel.className='head-evidence';duel.style.marginTop='14px';
  const duelTitle=document.createElement('h3');duelTitle.textContent='AI予想対決｜現行AI vs コース情報モデル';duel.append(duelTitle);
  const currentOrder=duelRows.slice().sort((a,b)=>Number(a.score)-Number(b.score)).reverse();
  const experimentalOrder=duelRows.slice().sort((a,b)=>Number(a.experimental_rank)-Number(b.experimental_rank));
  const currentTop=currentOrder.slice(0,3).map(x=>Number(x.boat));
  const experimentalTop=experimentalOrder.slice(0,3).map(x=>Number(x.boat));
  const overlap=currentTop.filter(x=>experimentalTop.includes(x)).length;
  const summary=document.createElement('p');summary.className='muted';
  summary.textContent='同じ6艇データを使い、現行AIの総合順位と、実進入コース別データを加えた検証用順位を比較します。上位3艇の一致 '+overlap+'/3艇。';duel.append(summary);
  const columns=document.createElement('div');columns.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px';
  const makeColumn=(title,rows,experimental)=>{
   const card=document.createElement('div');card.className='ai-duel-card';card.style.cssText='border:1px solid #c7d5e5;border-radius:10px;padding:12px;min-width:0;background:#f5f8fc';
   const heading=document.createElement('strong');heading.className='ai-duel-card-title';heading.textContent=title;card.append(heading);
   rows.forEach((row,index)=>{
    const line=document.createElement('p');line.className='ai-duel-card-line';
    const score=experimental?Number(row.experimental_score_percent):Number(row.score_percent);
    line.textContent=(index+1)+'位 '+row.boat+'号艇｜'+(Number.isFinite(score)?score.toFixed(1)+'点':'—');
    card.append(line);
   });
   return card;
  };
  columns.append(makeColumn('現行AI（本番順位）',currentOrder,false),makeColumn('コース情報モデル（検証用）',experimentalOrder,true));duel.append(columns);
  const note=document.createElement('p');note.className='muted';note.style.marginTop='10px';
  note.textContent='注意：右側は検証専用のシャドーモデルで、現時点では実績勝負の結果ではありません。的中率・回収率が優れていると確認できるまでは、本番の買い目や資金配分には反映しません。';duel.append(note);
  root.append(duel);
 }

 const missingOdds=Number(data.missing_odds_count??Math.max(0,Number(data.candidate_count||0)-Number(data.priced_ticket_count||0)));
 if(missingOdds>0){
  const refreshPanel=document.createElement('section');refreshPanel.className='ai-odds-refresh-action';
  const refreshButton=document.createElement('button');refreshButton.type='button';
  refreshButton.textContent='オッズを再取得して予想を更新';
  refreshButton.style.background='#175cd3';refreshButton.style.color='#fff';
  refreshButton.textContent='不足オッズを自動再取得中…';
  refreshButton.disabled=true;
  refreshButton.onclick=()=>autoRecoverAnalysisOdds(true);
  refreshPanel.append(refreshButton);
  const refreshHelp=document.createElement('small');refreshHelp.textContent='不足オッズを自動で最大4回確認します。取得できた場合はAI予想と合成オッズを自動更新します。';
  refreshPanel.append(refreshHelp);root.insertBefore(refreshPanel,kpis);
  if(!analysisOddsRecoveryInProgress)autoRecoverAnalysisOdds().catch(error=>console.warn('[KRESTIVA AI] automatic odds retry failed',error));
 }
 const memoAction=document.createElement('section');memoAction.className='ai-memo-action';
 const memoButton=document.createElement('button');memoButton.type='button';memoButton.id='ridesideSelectedMemoButton';memoButton.textContent='選択した買い目をメモへ追加（'+selectedRideSideTickets.size+'点）';memoButton.disabled=selectedRideSideTickets.size===0;memoButton.onclick=()=>addSelectedRideSideTicketsToMemo();memoAction.append(memoButton);
 const memoHelp=document.createElement('small');memoHelp.id='ridesideSelectionHelp';memoHelp.textContent='買い目をタップして選択できます。選択した買い目だけを買い目メモ・資金配分へ引き継げます。';memoAction.append(memoHelp);root.append(memoAction);
 renderExhibitionGraphic(root);
 const boatersAi=data.boaters_ai;
 if(boatersAi?.available&&Array.isArray(boatersAi.events)&&boatersAi.events.length){
  const externalPanel=document.createElement('section');externalPanel.className='head-evidence boaters-external-panel';
  const externalTitle=document.createElement('h3');externalTitle.textContent='BOATERS AI展開予想（外部参考データ）';externalPanel.append(externalTitle);
  const externalNote=document.createElement('p');externalNote.className='muted';externalNote.textContent='Safari連携で受信した「今レース」の決まり手確率です。場平均との比較も表示します。現段階ではKRESTIVA AIの順位・買い目スコアには混ぜず、別指標として検証します。';externalPanel.append(externalNote);
  const externalList=document.createElement('div');externalList.className='ticket-list';
  boatersAi.events.forEach(item=>{
   const row=document.createElement('div');row.className='ticket-item';
   const left=document.createElement('strong');left.textContent=Number(item.boat)+'号艇 '+String(item.method||'');
   const right=document.createElement('span');right.textContent=Number(item.probability).toFixed(1)+'%'+(item.venue_average==null?'':' ／ 場平均 '+Number(item.venue_average).toFixed(1)+'%');
   row.append(left,right);externalList.append(row);
  });
  externalPanel.append(externalList);
  const metrics=boatersAi.metrics;
  if(Array.isArray(metrics?.boats)&&metrics.boats.length){
   const metricsTitle=document.createElement('h4');metricsTitle.textContent='BOATERS AI連対率・着順率（'+String(metrics.period||'集計期間不明')+'）';externalPanel.append(metricsTitle);
   const metricsTable=document.createElement('div');metricsTable.className='ticket-list';
   const metricLabels=[['ai_top3','AI3連対率'],['top2','2連対率'],['top3','3連対率'],['first','1着率'],['second','2着率'],['third','3着率']];
   metrics.boats.forEach(item=>{
    const row=document.createElement('div');row.className='ticket-item';
    const left=document.createElement('strong');left.textContent=Number(item.boat)+'号艇';
    const right=document.createElement('span');right.textContent=metricLabels.filter(([key])=>item[key]!=null).map(([key,label])=>label+' '+Number(item[key]).toFixed(1)+'%').join(' ／ ');
    row.append(left,right);metricsTable.append(row);
   });
   externalPanel.append(metricsTable);
  }
  const captured=document.createElement('p');captured.className='muted';captured.textContent='取得時刻：'+(boatersAi.captured_at||'不明')+' ／ データ元：BOATERS'+(boatersAi.persisted===false?' ／ DB保存未確認':' ／ 保存済み');externalPanel.append(captured);
  const comparison=boatersAi.result_comparison;
  const comparisonBox=document.createElement('div');comparisonBox.className='result-status '+(comparison?.available?(comparison.winner_match?'good':'bad'):'');
  if(comparison?.available){
   comparisonBox.textContent='確定結果との照合：'+(comparison.winner_match?'一致':'不一致')+'｜最高確率イベント '+comparison.predicted_boat+'号艇 '+String(comparison.predicted_method||'')+'（'+Number(comparison.predicted_probability).toFixed(1)+'%）／実際の1着 '+comparison.actual_winner+'号艇｜確定着順 '+comparison.actual_order.join('-')+'。'+comparison.note;
  }else{
   comparisonBox.textContent='確定結果との照合：'+(comparison?.note||'結果取得後に自動照合します。');
  }
  externalPanel.append(comparisonBox);
  root.append(externalPanel);
 }
 const scoringRows=Array.isArray(data.boat_ranking)?data.boat_ranking:[];
 if(scoringRows.some(row=>row.score_breakdown)){
  const details=document.createElement('details');details.className='result-detail';
  const summary=document.createElement('summary');summary.textContent='6艇の評価内訳（選手・モーター・コース・展示・ST）';details.append(summary);
  const note=document.createElement('p');note.className='muted';note.textContent='各項目の寄与点を表示。AI総合スコアは展示タイム25％＋ST25％を含み、選手・当地・モーター・ボート・コース成績等で残り50％を評価します。未取得値は推測せず中立扱い、F.STは通常STより低く評価します。';details.append(note);
  const labels={racer_win_rate:'選手勝率',local_win_rate:'当地勝率',motor_win_rate:'モーター勝率',boat_win_rate:'ボート勝率',national_top2_rate:'全国2連率',national_top3_rate:'全国3連率',local_top2_rate:'当地2連率',local_top3_rate:'当地3連率',motor_top3_rate:'モーター3連率',boat_top3_rate:'ボート3連率',course_win_rate:'コース勝率',exhibition_time:'展示タイム',start_timing:'ST'};
  scoringRows.forEach(row=>{
   const card=document.createElement('div');card.className='head-evidence-card';
   const heading=document.createElement('strong');heading.textContent=row.boat+'号艇｜総合 '+row.score_percent+'点';card.append(heading);
   const body=document.createElement('p');
   body.textContent=Object.entries(row.score_breakdown||{}).map(([key,item])=>labels[key]+': '+(item.raw==null?'未取得':String(item.raw))+'／寄与 '+(item.contribution*100).toFixed(2)+'点'+(item.available?'':'（評価対象外）')).join(' ・ ');
   card.append(body);details.append(card);
  });
  root.append(details);
 }
 const stake=data.low_odds_stake_signal||{};
 // /api/analyze is the authoritative saver; avoid a duplicate client write through the obsolete model-race route.
 const stakePanel=document.createElement('section');stakePanel.className='head-evidence';
 const stakeHeading=document.createElement('h3');stakeHeading.textContent='厚張りベット自動判定';stakePanel.append(stakeHeading);
 const stakeStatus=document.createElement('div');stakeStatus.className='result-status '+(stake.tier==='S'?'good':stake.tier==='見送り'?'bad':'');stakeStatus.textContent=(stake.tier==='S'?'Sランク｜厚張り候補':stake.tier==='A'?'Aランク｜通常ベット候補':stake.tier==='見送り'?'見送り候補':'判定保留')+'：'+(stake.reason||'判定材料がありません。');stakePanel.append(stakeStatus);
 const stakeChecks=document.createElement('div');stakeChecks.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;margin:9px 0';
 [['買い目オッズ全点',stake.all_odds_complete,true],['展示・ST各6艇',stake.evidence_complete,true],['頭候補AI上位2艇',stake.selected_heads_top_two,true],['参考：AI1位艇の展示/ST上位2位',stake.top_head_live_support,false]].forEach(([label,ok,required])=>{const item=document.createElement('div');item.className='stake-check-item';item.textContent=(required?(ok?'✓ ':'× '):'参考：')+label.replace(/^参考：/,'');stakeChecks.append(item)});
 stakePanel.append(stakeChecks);
 const inside=stake.inside_escape||null;
 if(inside){const insideBox=document.createElement('div');insideBox.style.cssText='margin:10px 0;padding:12px;border:1px solid '+(inside.candidate?'#86c99e':'#dbe3ef')+';border-radius:10px;background:'+(inside.candidate?'#edf8f0':'#f8fafc');const insideTitle=document.createElement('strong');insideTitle.style.cssText='display:block;color:#17304d!important;font-weight:900';insideTitle.textContent=inside.candidate?'🏁 イン逃げ候補':'イン逃げ候補：条件未達／データ不足';insideBox.append(insideTitle);const insideDetail=document.createElement('p');insideDetail.className='muted';insideDetail.style.cssText='color:#24364b!important;-webkit-text-fill-color:#24364b!important;opacity:1!important;font-size:14px!important;font-weight:700!important;line-height:1.75!important;margin:10px 0!important';const escapeAdjustment=data.boaters_escape_adjustment||{};insideDetail.textContent='1号艇｜AI順位 '+(inside.overall_rank??'未取得')+'位・BOATERS逃げ確率 '+(inside.boaters_available?Number(inside.boaters_escape_probability).toFixed(1)+'%（場平均 '+Number(inside.boaters_escape_venue_average).toFixed(1)+'%）':'未取得')+'・AI補正 '+(escapeAdjustment.applied?((Number(escapeAdjustment.score_adjustment)>=0?'+':'')+(Number(escapeAdjustment.score_adjustment)*100).toFixed(1)+'点'):'なし')+'・1コース実績 '+(inside.course_win_rate_available&&inside.course_win_rate!=null?Number(inside.course_win_rate).toFixed(1)+'%（'+(inside.course_win_rate_starts??0)+'走）':'未取得')+'・展示 '+(inside.exhibition_rank??'未取得')+'位・ST '+(inside.start_rank??'未取得')+'位';insideBox.append(insideDetail);const insideNote=document.createElement('small');insideNote.style.cssText='display:block;color:#334155!important;-webkit-text-fill-color:#334155!important;opacity:1!important;font-size:13px!important;font-weight:650!important;line-height:1.65!important;margin-top:8px!important';insideNote.textContent=inside.note||'厚張り判定とは独立した参考指標です。';insideBox.append(insideNote);stakePanel.append(insideBox);}
 if(stake.tier==='S'&&Array.isArray(stake.stake_tickets)){
  const sixTitle=document.createElement('h4');sixTitle.textContent='厚張り対象トップ6（合計5,000円）';stakePanel.append(sixTitle);
  const sixList=document.createElement('div');sixList.className='ticket-list';
   stake.stake_tickets.forEach(item=>{const row=document.createElement('div');row.className='ticket-item';row.style.cssText='display:flex!important;align-items:center!important;justify-content:space-between!important;gap:12px!important;min-height:72px!important;padding:14px 16px!important;margin:8px 0!important;background:#f8fbff!important;border:1px solid #b8cbe0!important;border-radius:12px!important;color:#142b45!important;box-sizing:border-box!important;';const left=document.createElement('strong');left.textContent=item.rank+'位 '+item.ticket;left.style.cssText='display:block!important;flex:1 1 auto!important;min-width:0!important;color:#142b45!important;-webkit-text-fill-color:#142b45!important;opacity:1!important;font-size:17px!important;font-weight:900!important;letter-spacing:.03em!important;';const right=document.createElement('span');right.style.cssText='display:block!important;flex:0 0 auto!important;text-align:right!important;color:#174a78!important;-webkit-text-fill-color:#174a78!important;opacity:1!important;font-size:16px!important;font-weight:900!important;line-height:1.5!important;';right.append(document.createTextNode(Number(item.odds).toFixed(1)+'倍'));const amount=document.createElement('small');amount.textContent=Number(item.stake_yen).toLocaleString('ja-JP')+'円';amount.style.cssText='display:block!important;color:#142b45!important;-webkit-text-fill-color:#142b45!important;opacity:1!important;font-size:16px!important;font-weight:900!important;';right.append(amount);row.append(left,right);sixList.append(row)});
  stakePanel.append(sixList);
  const sixOdds=document.createElement('p');sixOdds.className='muted';sixOdds.textContent='6点だけの合成オッズ：'+(stake.six_ticket_combined_odds==null?'算出不可':Number(stake.six_ticket_combined_odds).toFixed(2)+'倍')+'。順位はAI相対スコア順で、的中確率ではありません。';stakePanel.append(sixOdds);
  const sixAddButton=document.createElement('button');
  sixAddButton.type='button';
  sixAddButton.textContent='＋ 厚張りトップ6を買い目メモに追加（5,000円）';
  sixAddButton.style.cssText='display:block;width:100%;margin:12px 0;padding:14px 16px;border:0;border-radius:12px;background:#2563eb;color:#fff;font-size:16px;font-weight:850;line-height:1.45;cursor:pointer';
  sixAddButton.addEventListener('click',()=>addStakeTicketsToOddsMemo(stake.stake_tickets));
  stakePanel.append(sixAddButton);

 }
 const insideTop=inside?.top_tickets||[];
 const insideDetails=document.createElement('details');insideDetails.className='result-detail';
 const insideSummary=document.createElement('summary');insideSummary.textContent='イン逃げ単独トップ6を確認（参考ランキング）';insideSummary.style.cssText='color:#173b83!important;opacity:1!important;font-weight:850!important;font-size:16px!important;line-height:1.6!important';insideDetails.append(insideSummary);
 const insideTopStatus=document.createElement('p');insideTopStatus.className='muted';insideTopStatus.style.cssText='color:#24364b!important;opacity:1!important;font-size:14px!important;font-weight:650!important;line-height:1.75!important;margin:12px 0!important';
 insideTopStatus.textContent=(inside?.candidate?'イン逃げ条件クリア':'イン逃げ条件未達／データ不足')+'。'+(inside?.top_six_note||'1号艇1着固定の参考ランキングです。');insideDetails.append(insideTopStatus);
 if(insideTop.length){
  const insideTopList=document.createElement('div');insideTopList.className='ticket-list';
  const insideChecks=[];
  insideTop.forEach(item=>{
   const row=document.createElement('label');row.className='ticket-item';row.style.cssText='display:flex;align-items:center;gap:10px;cursor:pointer;min-height:54px;padding:12px 14px';
   const check=document.createElement('input');check.type='checkbox';check.className='inside-top-memo-check';check.value=String(item.ticket||'');check.style.cssText='width:20px;height:20px;flex:0 0 20px;accent-color:#27b7e8';
   const main=document.createElement('strong');main.textContent=String(item.rank)+'位 '+String(item.ticket);main.style.cssText='flex:1;text-align:left';
   const odd=document.createElement('span');odd.textContent=item.odds==null?'オッズ未取得':Number(item.odds).toFixed(1)+'倍';odd.style.cssText='white-space:nowrap';
   row.append(check,main,odd);insideTopList.append(row);insideChecks.push(check);
  });
  insideDetails.append(insideTopList);
  const insideActions=document.createElement('div');insideActions.style.cssText='display:grid;gap:8px;margin-top:12px';
  const selectAllLabel=document.createElement('label');selectAllLabel.style.cssText='display:flex;align-items:center;gap:8px;font-size:13px;font-weight:750;color:#b9eaff';
  const selectAll=document.createElement('input');selectAll.type='checkbox';selectAll.style.cssText='width:18px;height:18px;accent-color:#27b7e8';
  const selectAllText=document.createElement('span');selectAllText.textContent='6点をすべて選択';selectAllLabel.append(selectAll,selectAllText);insideActions.append(selectAllLabel);
  const insideMemoStatus=document.createElement('p');insideMemoStatus.className='muted';insideMemoStatus.style.cssText='margin:0;color:#b9d8ed;font-size:12px';
  const insideMemoButton=document.createElement('button');insideMemoButton.type='button';insideMemoButton.className='primary';insideMemoButton.textContent='📝 選択した買い目をメモに追加';insideMemoButton.disabled=true;
  const updateInsideSelection=()=>{const count=insideChecks.filter(node=>node.checked).length;insideMemoStatus.textContent=count+'点を選択中';insideMemoButton.disabled=count===0;selectAll.checked=count===insideChecks.length;selectAll.indeterminate=count>0&&count<insideChecks.length;};
  insideChecks.forEach(node=>node.addEventListener('change',updateInsideSelection));
  selectAll.addEventListener('change',()=>{insideChecks.forEach(node=>node.checked=selectAll.checked);updateInsideSelection();});
  insideMemoButton.addEventListener('click',()=>{
   const selected=insideChecks.filter(node=>node.checked).map(node=>node.value);
   if(!selected.length)return;
   const memoData={...data,priced_candidates:[...(Array.isArray(data?.priced_candidates)?data.priced_candidates:[]),...insideTop]};
   addAiPredictionToMemo(memoData,selected);
  });
  insideActions.append(insideMemoStatus,insideMemoButton);insideDetails.append(insideActions);updateInsideSelection();
 }else{const empty=document.createElement('p');empty.className='muted';empty.textContent='イン逃げ想定の買い目を作成できませんでした。';insideDetails.append(empty)}
 const insideTopOdds=document.createElement('p');insideTopOdds.className='muted';insideTopOdds.style.cssText='color:#24364b!important;opacity:1!important;font-size:14px!important;font-weight:650!important;line-height:1.75!important;margin:14px 0!important';insideTopOdds.textContent='イン逃げトップ6の合成オッズ：'+(inside?.top_six_combined_odds==null?'全6点のオッズ取得後に算出':Number(inside.top_six_combined_odds).toFixed(2)+'倍')+'。総合ランキングとは別の参考値です。';insideDetails.append(insideTopOdds);stakePanel.append(insideDetails);
 const sashi=data.sashi_scenario||null;
 if(sashi?.candidate){
  const sashiDetails=document.createElement('details');sashiDetails.className='result-detail';sashiDetails.open=true;
  const sashiSummary=document.createElement('summary');sashiSummary.textContent='差しシナリオ・ベスト6（参考ランキング）';sashiDetails.append(sashiSummary);
  const sashiInfo=document.createElement('p');sashiInfo.className='muted';sashiInfo.style.cssText='color:#334155!important;opacity:1!important;font-size:14px!important;font-weight:600!important;line-height:1.7!important;margin:12px 0 16px!important';
  sashiInfo.textContent=Number(sashi.boat)+'号艇の差し '+Number(sashi.probability).toFixed(1)+'% ／ 場平均 '+(sashi.venue_average==null?'未取得':Number(sashi.venue_average).toFixed(1)+'%')+' ／ 1号艇逃げ '+(sashi.escape_probability==null?'未取得':Number(sashi.escape_probability).toFixed(1)+'%')+'。差し確率が逃げ確率以上かつ場平均以上のときだけ表示します。';
  sashiDetails.append(sashiInfo);
  const sashiList=document.createElement('div');sashiList.className='ticket-list';
  (Array.isArray(sashi.top_tickets)?sashi.top_tickets:[]).forEach(item=>{
   const row=document.createElement('div');row.className='ticket-item';
   const left=document.createElement('strong');left.textContent=String(item.rank)+'位 '+String(item.ticket);
   const right=document.createElement('span');right.textContent=item.odds==null?'オッズ未取得':Number(item.odds).toFixed(1)+'倍';
   row.append(left,right);sashiList.append(row);
  });
  if(!sashi.top_tickets?.length){const empty=document.createElement('p');empty.className='muted';empty.textContent='差しシナリオの買い目を作成できませんでした。';sashiList.append(empty)}
  sashiDetails.append(sashiList);
  const sashiOdds=document.createElement('p');sashiOdds.className='muted';sashiOdds.style.cssText='color:#334155!important;opacity:1!important;font-size:14px!important;font-weight:600!important;line-height:1.7!important;margin:14px 0!important';sashiOdds.textContent='差しベスト6の合成オッズ：'+(sashi.top_six_combined_odds==null?'全6点のオッズ取得後に算出':Number(sashi.top_six_combined_odds).toFixed(2)+'倍')+'。順位は2・3着艇のAI評価合計による相対順位で、的中確率ではありません。';
  sashiDetails.append(sashiOdds);
  if(Array.isArray(sashi.top_tickets)&&sashi.top_tickets.length){
   const sashiMemo=document.createElement('button');sashiMemo.type='button';sashiMemo.className='secondary';sashiMemo.textContent='差しベスト6を買い目メモへ追加';
   sashiMemo.onclick=()=>addAiPredictionToMemo(data,sashi.top_tickets.map(item=>item.ticket));
   sashiDetails.append(sashiMemo);
  }
  stakePanel.append(sashiDetails);
 }else{
  const sashiNote=document.createElement('p');sashiNote.className='muted';sashiNote.textContent='差しベスト6：今回は非表示（差し確率が逃げ確率または場平均を上回っていない、もしくはBOATERSデータ未取得）。';
  stakePanel.append(sashiNote);
 }
 const unified=data.unified_ticket_ranking||{};
 const unifiedTitle=document.createElement('h3');unifiedTitle.textContent='KRESTIVA AI 総合買い目';stakePanel.append(unifiedTitle);
 const unifiedNote=document.createElement('p');unifiedNote.className='muted';
 const availableModels=Array.isArray(unified.available_models)?unified.available_models:[];
 const missingModels=Array.isArray(unified.missing_models)?unified.missing_models:[];
 unifiedNote.textContent=unified.model_aggregation
  ?'4モデル独立買い目の統合：参加 '+availableModels.length+'/4（'+availableModels.join('・')+'）。未保存：'+(missingModels.join('・')||'なし')+'。各モデル1票で一致数を優先し、同票はモデル内順位で補助します。過去の回収率による重み付けは、同条件の検証データが揃うまで行いません。'
  :'4モデルの独立買い目が揃っていないため、今回は従来方式（通常AI＋BOATERS展開参考）です。4モデル総合とは扱いません。';
 stakePanel.append(unifiedNote);
 const unifiedGroups=[['本線トップ6',unified.top_six||[],'本線'],['Aランク',unified.a_rank||[],'A'],['抑え',unified.cover||[],'抑え']];
 const unifiedRows=[...(unified.top_six||[]),...(unified.a_rank||[]),...(unified.cover||[])];
 const unifiedList=document.createElement('div');unifiedList.className='unified-ticket-list';
 unifiedGroups.forEach(([title,items,grade])=>{
  const group=document.createElement('section');group.className='unified-ticket-group';
  const heading=document.createElement('h4');heading.textContent=title+'（'+items.length+'点）';group.append(heading);
  if(!items.length){const empty=document.createElement('p');empty.className='muted';empty.textContent='該当買い目なし';group.append(empty)}
  items.forEach(item=>{
   const row=document.createElement('label');row.className='unified-ticket-row';
   const check=document.createElement('input');check.type='checkbox';check.className='unified-ticket-check';check.dataset.unifiedTicket=item.ticket;check.checked=grade==='本線';
   const main=document.createElement('span');main.className='unified-ticket-main';
   const ticket=document.createElement('strong');ticket.textContent=item.rank+'位　'+item.ticket;main.append(ticket);
   const source=document.createElement('small');source.textContent=(Array.isArray(item.sources)?item.sources.join(' ＋ '):'AI統合')+' ／ '+grade;main.append(source);
   const odd=document.createElement('strong');odd.className='unified-ticket-odds';odd.textContent=item.odds==null?'オッズ未取得':Number(item.odds).toFixed(1)+'倍';
   row.append(check,main,odd);group.append(row);
  });
  unifiedList.append(group);
 });
 stakePanel.append(unifiedList);
 const selectedUnified=()=>[...stakePanel.querySelectorAll('.unified-ticket-check:checked')].map(node=>node.dataset.unifiedTicket);
 const actionBar=document.createElement('div');actionBar.className='unified-ticket-actions';actionBar.style.cssText='position:relative;z-index:30;pointer-events:auto;isolation:isolate;touch-action:manipulation';
 const bindAiAction=(button,action)=>{button.type='button';button.style.cssText+=';position:relative;z-index:31;pointer-events:auto;touch-action:manipulation;min-height:48px;cursor:pointer';button.addEventListener('click',event=>{event.preventDefault();event.stopPropagation();try{action()}catch(error){console.error('[KRESTIVA AI] action failed',error);alert('操作に失敗しました：'+(error?.message||String(error)));}})};
 const memoAll=document.createElement('button');memoAll.className='primary';memoAll.textContent='総合買い目 '+unifiedRows.length+'点をまとめてメモへ追加';
 bindAiAction(memoAll,()=>{const tickets=[...new Set(unifiedRows.map(item=>normalizeTicketKey(item.ticket)).filter(Boolean))];if(!tickets.length){alert('追加できる買い目がありません。');return}addAiPredictionToMemo(data,tickets)});
 const memoSelected=document.createElement('button');memoSelected.className='secondary';memoSelected.textContent='選択分を買い目メモへ';
 bindAiAction(memoSelected,()=>{const selected=selectedUnified();if(!selected.length){alert('買い目を選択してください。');return}addAiPredictionToMemo(data,selected)});
 const fundSelected=document.createElement('button');fundSelected.className='primary';fundSelected.textContent='選択分を資金配分へ';
 bindAiAction(fundSelected,()=>{const selected=selectedUnified();if(!selected.length){alert('買い目を選択してください。');return}const rows=selected.map(ticket=>unifiedRows.find(row=>normalizeTicketKey(row.ticket)===normalizeTicketKey(ticket))).filter(Boolean);if(rows.some(row=>row.odds==null||!Number.isFinite(Number(row.odds))||Number(row.odds)<1)){alert('選択した買い目にオッズ未取得があります。オッズ取得後に資金配分へ送ってください。');return}importRideSideToFunds(rows)});
 const fundNavigate=document.createElement('button');fundNavigate.className='secondary';fundNavigate.textContent='資金配分画面へ →';fundNavigate.setAttribute('aria-label','資金配分画面へ移動');fundNavigate.style.minHeight='48px';fundNavigate.style.fontWeight='800';fundNavigate.style.border='1px solid #75a6e8';fundNavigate.style.background='linear-gradient(145deg,#203f66,#172e4c)';fundNavigate.style.color='#f1f7ff';
 bindAiAction(fundNavigate,()=>switchMainTab('funds'));
 actionBar.append(memoAll,memoSelected,fundSelected,fundNavigate);stakePanel.append(actionBar);
 const openFundsButton=document.createElement('button');
 openFundsButton.type='button';
 openFundsButton.className='primary ai-open-funds-navigation';
 openFundsButton.textContent='資金配分画面を開く ↓';
 openFundsButton.setAttribute('aria-label','資金配分画面へ移動');
 openFundsButton.style.cssText='display:block;width:100%;min-height:52px;margin:12px 0 4px;padding:13px 16px;font-size:16px;font-weight:850;border-radius:12px';
 openFundsButton.style.position='relative';openFundsButton.style.zIndex='30';openFundsButton.style.pointerEvents='auto';openFundsButton.style.touchAction='manipulation';
 openFundsButton.addEventListener('click',event=>{event.preventDefault();event.stopPropagation();try{switchMainTab('funds');const fundsPanel=document.querySelector('[data-panel="funds"]');if(fundsPanel){fundsPanel.hidden=false;fundsPanel.scrollIntoView({behavior:'smooth',block:'start'});}}catch(error){console.error('[KRESTIVA AI] funds navigation failed',error);alert('資金配分画面を開けません：'+(error?.message||String(error)));}});
 stakePanel.append(openFundsButton);
 const unifiedCount=document.createElement('p');unifiedCount.className='muted';unifiedCount.textContent='本線トップ6を初期選択中。Aランク・抑えは必要な買い目だけチェックして追加できます。順位は相対評価で、的中確率ではありません。';stakePanel.append(unifiedCount);
 const stakeNote=document.createElement('p');stakeNote.className='muted';stakeNote.textContent='28点全体の合成オッズが1.50倍以下なら、AI買い目優先順位トップ6を選択。6点合計5,000円（上位2点各900円、残り4点各800円）。展示/ST各6艇と全点オッズが必要です。順位は的中確率ではありません。';stakePanel.append(stakeNote);root.append(stakePanel);
 const evidence=Array.isArray(data.head_evidence)?data.head_evidence:[];
 if(evidence.length){
  const panel=document.createElement('section');panel.className='head-evidence';
  const heading=document.createElement('h3');heading.textContent='頭候補の根拠チェック';panel.append(heading);
  const coverage=data.evidence_coverage||{};
  const exhibitionCount=Number(coverage.exhibition??0);
  const stCount=Number(coverage.start_timing??0);
  const evidenceComplete=exhibitionCount===6&&stCount===6;
  const coverageText=document.createElement('p');coverageText.className='muted';coverageText.textContent='展示タイム入力 '+exhibitionCount+'/6艇 ・ 有効ST入力 '+stCount+'/6艇';panel.append(coverageText);
  if(!evidenceComplete){
   const warning=document.createElement('div');warning.className='result-status bad';
   warning.textContent='データ不足：展示タイム・有効STが6艇分そろっていません。未入力艇やFは該当項目の評価精度を下げるため、補完後の再分析を推奨します。オッズが全点そろうまで資金配分への反映もロックします。';
   panel.append(warning);
  }
  evidence.forEach(item=>{
   const card=document.createElement('div');card.className='head-evidence-card';
   const title=document.createElement('strong');title.textContent=item.boat+'号艇｜総合順位 '+(item.overall_rank??'—')+'位 ・ 暫定スコア '+(item.score_percent==null?'—':item.score_percent+'点');card.append(title);
   const stValue=item.start_timing==null?'未入力':(Number(item.start_timing)<0?'F'+Math.abs(Number(item.start_timing)).toFixed(2):Number(item.start_timing).toFixed(2))+'（'+(item.start_rank??'—')+'位）';
   const details=document.createElement('p');details.textContent='展示 '+(item.exhibition_time==null?'未入力':Number(item.exhibition_time).toFixed(2)+'秒（'+(item.exhibition_rank??'—')+'位）')+' ／ ST '+stValue+' ／ 進入 '+(item.course_number??'未入力');card.append(details);panel.append(card);
  });
  const disclaimer=document.createElement('p');disclaimer.className='muted';disclaimer.textContent='順位と暫定スコアは入力データ内の相対比較です。的中確率・信頼度を保証する数値ではありません。展示・STが未入力なら、その情報を使った評価はできません。';panel.append(disclaimer);root.append(panel);
 }

 const heads=Array.isArray(data.heads)?data.heads:[];
 const priced=normalizeTicketRows(data.priced_candidates);
 const candidates=normalizeTicketRows(data.rideside_candidates);
 const hasIndependentRideSide=Array.isArray(data.rideside_independent_candidates)&&data.rideside_independent_candidates.length>0;
 const rideDisplayCandidates=hasIndependentRideSide?normalizeTicketRows(data.rideside_independent_candidates):candidates;
 const rideDisplayHeads=[...new Set(rideDisplayCandidates.map(x=>ticketText(x).split('-')[0]).filter(x=>/^[1-6]$/.test(x)).map(Number))].sort((a,b)=>a-b);
 const displayHeads=hasIndependentRideSide?rideDisplayHeads:heads;
 displayHeads.forEach((h,headIndex)=>{
  const axis=data.axis_by_head?.[String(h)]||[];
  const possible=rideDisplayCandidates.filter(x=>ticketText(x).startsWith(h+'-'));
  const items=possible.filter(x=>x&&typeof x==='object'&&(x.odds??x.odd??x.price)!=null);
  const source=possible;
  const section=document.createElement('details');section.className='result-section result-head-group';
  if(headIndex===0)section.open=true;
  const title=document.createElement('summary');
  const subtitle=hasIndependentRideSide?'独立スコア選定':'右隣軸 '+escHtml(axis.join('・')||'—')+'号艇';
  title.innerHTML='<span class="result-head-title">'+h+'号艇頭 <small>'+subtitle+'</small></span><span class="result-head-count">'+source.length+'点 <small>オッズ '+items.length+'/'+possible.length+'</small></span>';
  section.append(title);
  const methodNote=document.createElement('p');methodNote.className='muted result-head-note';methodNote.textContent=hasIndependentRideSide?'RIDE SIDE独立v1：6艇すべての評価スコアから選んだ買い目です。オッズ未取得分は推測せず「—」で表示します。':'RIDE SIDE方式：右隣2艇を軸にした買い目。';section.append(methodNote);
  if(!source.length){const p=document.createElement('p');p.className='muted';p.textContent='この頭の買い目データがありません。';section.append(p)}
  else {const list=document.createElement('div');list.className='ticket-list';source.forEach(item=>{const ticket=ticketText(item)||'買い目';const odd=typeof item==='object'?(item.odds??item.odd??item.price):null;const div=document.createElement('button');div.type='button';div.className='ticket-item rideside-ticket-select'+(selectedRideSideTickets.has(ticket)?' selected':'');div.setAttribute('aria-pressed',selectedRideSideTickets.has(ticket)?'true':'false');div.innerHTML='<strong>'+escHtml(ticket)+'</strong><span>'+(odd==null?'—':escHtml(odd)+'倍')+'</span>';div.addEventListener('click',()=>{if(selectedRideSideTickets.has(ticket))selectedRideSideTickets.delete(ticket);else selectedRideSideTickets.add(ticket);div.classList.toggle('selected',selectedRideSideTickets.has(ticket));div.setAttribute('aria-pressed',selectedRideSideTickets.has(ticket)?'true':'false');updateRideSideSelectionUI()});list.append(div)});section.append(list)}
  root.append(section);
 });
 const ridesideBulkRows=[...new Map(displayHeads.flatMap(h=>{
   const possible=rideDisplayCandidates.filter(x=>ticketText(x).startsWith(h+'-'));
   return possible.map(item=>[ticketText(item),{ticket:ticketText(item)}]);
 }).filter(([ticket])=>/^([1-6])-([1-6])-([1-6])$/.test(ticket))).values()];
 const ridesideBulkPanel=document.createElement('section');ridesideBulkPanel.className='head-evidence';
 const ridesideBulkTitle=document.createElement('h3');ridesideBulkTitle.textContent='RIDE SIDEまとめて資金配分';ridesideBulkPanel.append(ridesideBulkTitle);
 const ridesideBulkNote=document.createElement('p');ridesideBulkNote.className='muted';ridesideBulkNote.textContent='上の頭候補別一覧に表示された買い目をまとめて資金配分へ送れます。最新120点のオッズ確認後、合計5,000円の均等配分を仮設定します。';ridesideBulkPanel.append(ridesideBulkNote);
 const ridesideBulkButtons=document.createElement('div');ridesideBulkButtons.className='unified-ticket-actions';
 const ridesideMemoAllButton=document.createElement('button');ridesideMemoAllButton.type='button';ridesideMemoAllButton.className='secondary';ridesideMemoAllButton.textContent='RIDE SIDE全'+ridesideBulkRows.length+'点を買い目メモへ';
 ridesideMemoAllButton.onclick=()=>{const tickets=ridesideBulkRows.map(item=>item.ticket);if(!tickets.length){alert('追加できる買い目がありません。');return}addAiPredictionToMemo(data,tickets);};
 const ridesideMemoSelectedButton=document.createElement('button');ridesideMemoSelectedButton.type='button';ridesideMemoSelectedButton.className='secondary';ridesideMemoSelectedButton.textContent='選択分を買い目メモへ';
 ridesideMemoSelectedButton.onclick=()=>{const tickets=ridesideBulkRows.filter(item=>selectedRideSideTickets.has(item.ticket)).map(item=>item.ticket);if(!tickets.length){alert('先にRIDE SIDEの買い目を選択してください。');return}addAiPredictionToMemo(data,tickets);};
 const ridesideAllButton=document.createElement('button');ridesideAllButton.type='button';ridesideAllButton.className='primary';ridesideAllButton.textContent='RIDE SIDE全'+ridesideBulkRows.length+'点を資金配分へ';
 ridesideAllButton.onclick=()=>{if(!ridesideBulkRows.length){alert('資金配分へ送れる買い目がありません。');return}if(!confirm('RIDE SIDEの買い目 '+ridesideBulkRows.length+'点を資金配分へ送ります。最新オッズ確認後、仮配分を設定します。よろしいですか？'))return;importRideSideToFunds(ridesideBulkRows);};
 const ridesideSelectedButton=document.createElement('button');ridesideSelectedButton.type='button';ridesideSelectedButton.className='primary';ridesideSelectedButton.textContent='選択したRIDE SIDE買い目を資金配分へ';
 ridesideSelectedButton.onclick=()=>{const rows=ridesideBulkRows.filter(item=>selectedRideSideTickets.has(item.ticket));if(!rows.length){alert('先に頭ごとの一覧から買い目を選択してください。');return}importRideSideToFunds(rows);};
 const ridesideFundsNavigate=document.createElement('button');ridesideFundsNavigate.type='button';ridesideFundsNavigate.className='secondary';ridesideFundsNavigate.textContent='資金配分画面へ →';ridesideFundsNavigate.onclick=()=>switchMainTab('funds');
 ridesideBulkButtons.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin:12px 0;position:relative;z-index:30;pointer-events:auto';
 [ridesideMemoAllButton,ridesideMemoSelectedButton,ridesideAllButton,ridesideSelectedButton,ridesideFundsNavigate].forEach(button=>{button.style.cssText+=';min-height:48px;padding:11px 9px;white-space:normal;line-height:1.35;font-weight:800;position:relative;z-index:31;pointer-events:auto;touch-action:manipulation'});
 ridesideBulkButtons.append(ridesideMemoAllButton,ridesideMemoSelectedButton,ridesideAllButton,ridesideSelectedButton,ridesideFundsNavigate);ridesideBulkPanel.append(ridesideBulkButtons);
 const ridesideBulkCount=document.createElement('p');ridesideBulkCount.className='muted';ridesideBulkCount.textContent=ridesideBulkRows.length+'点を対象。各買い目をタップして選択できます。メモ追加・資金配分への反映後、金額とオッズを確認してください。';ridesideBulkPanel.append(ridesideBulkCount);root.append(ridesideBulkPanel);
 const suppliedPriorityRows=Array.isArray(data.ticket_priority)?data.ticket_priority:[];
 const prioritySource=suppliedPriorityRows.length?suppliedPriorityRows:(priced.length?priced:candidates);
 const priorityRows=[...prioritySource].map(item=>({ ...item,ticket:ticketText(item),priority_score:Number(item.priority_score??item.score??item.rank_score) })).filter(item=>/^([1-6])-([1-6])-([1-6])$/.test(item.ticket));
 if(priorityRows.some(item=>Number.isFinite(item.priority_score)))priorityRows.sort((a,b)=>(Number(b.priority_score)||0)-(Number(a.priority_score)||0));
 if(priorityRows.length){
  const priorityPanel=document.createElement('section');priorityPanel.className='head-evidence';
  const priorityTitle=document.createElement('h3');priorityTitle.textContent='RIDE SIDE 買い目優先表示';priorityPanel.append(priorityTitle);
  const priorityNote=document.createElement('p');priorityNote.className='muted priority-note-compact';priorityNote.textContent=suppliedPriorityRows.length?'AIの買い目優先順位です。的中率ではありません。全買い目は上の一覧で確認できます。':'優先順位データが未返却のため、RIDE SIDE候補を表示しています。順位・的中率を示すものではありません。';priorityPanel.append(priorityNote);
  const priorityList=document.createElement('div');priorityList.className='priority-compact-list';
  priorityRows.slice(0,5).forEach((item,index)=>{
   const row=document.createElement('div');row.className='priority-compact-row';
   const rank=document.createElement('span');rank.className='priority-rank';rank.textContent=(index+1)+'位';
   const detail=document.createElement('div');detail.className='priority-detail';
   const ticket=document.createElement('strong');ticket.className='priority-ticket';ticket.textContent=item.ticket||'—';
   const score=document.createElement('small');score.className='priority-score';score.textContent=Number.isFinite(item.priority_score)?'相対スコア '+item.priority_score.toFixed(3):(suppliedPriorityRows.length?'優先評価':'RIDE SIDE候補');
   const odds=document.createElement('span');odds.className='priority-odds';odds.textContent=item.odds_available&&Number.isFinite(Number(item.odds))?Number(item.odds).toFixed(1)+'倍':'オッズ未取得';
   detail.append(ticket,score);
   if((data.low_odds_stake_signal?.tier==='S'||data.low_odds_stake_signal?.tier==='A')&&index<3){const tag=document.createElement('small');tag.textContent='重点確認';tag.style.cssText='display:inline-block;margin-left:6px;padding:2px 6px;border-radius:5px;background:#fff1cc;color:#815b00;font-weight:800';detail.append(tag)}
   row.append(rank,detail,odds);priorityList.append(row);
  });
  const priorityMemoButton=document.createElement('button');priorityMemoButton.type='button';priorityMemoButton.className='secondary';priorityMemoButton.textContent='優先表示トップ'+Math.min(5,priorityRows.length)+'点を買い目メモへ追加';
  priorityMemoButton.onclick=()=>{const tickets=priorityRows.slice(0,5).map(item=>normalizeTicketKey(item.ticket)).filter(Boolean);if(!tickets.length){alert('追加できる優先買い目がありません。');return}addAiPredictionToMemo(data,tickets);};
  priorityPanel.append(priorityList,priorityMemoButton);root.append(priorityPanel);
 }
 const validRows=priced.map(item=>{const ticket=ticketText(item);const raw=typeof item==='object'?(item.odds??item.odd??item.price):null;const odd=Number(raw);return {ticket,odd}}).filter(x=>x.ticket&&Number.isFinite(x.odd)&&x.odd>=1);
 const reciprocalSum=validRows.reduce((sum,x)=>sum+1/x.odd,0);
 const checkedCombined=reciprocalSum>0?1/reciprocalSum:null;
 const audit=document.createElement('details');audit.className='result-detail result-audit';
 const auditTitle=document.createElement('summary');auditTitle.textContent='合成オッズの計算内訳を確認（全点）';audit.append(auditTitle);
 const auditInfo=document.createElement('div');auditInfo.className='audit-info';
 auditInfo.innerHTML='<p><strong>計算式：</strong> 1 ÷（各買い目の 1 ÷ オッズ の合計）</p><p><strong>計算対象：</strong> '+validRows.length+' / '+(data.candidate_count??0)+'点</p><p><strong>逆数合計：</strong> '+reciprocalSum.toFixed(6)+'</p><p><strong>再計算した合成オッズ：</strong> '+(checkedCombined===null?'算出不可':checkedCombined.toFixed(4)+'倍')+'</p><p><strong>API計算値：</strong> '+(data.combined_odds==null?'算出不可':Number(data.combined_odds).toFixed(4)+'倍')+'</p>';
 if(checkedCombined!==null&&data.combined_odds!=null){const diff=Math.abs(checkedCombined-Number(data.combined_odds));const p=document.createElement('p');p.className=diff<0.0001?'audit-match':'audit-warning';p.textContent=diff<0.0001?'照合結果：一致':'照合結果：不一致（計算対象データを確認してください）';auditInfo.append(p)}
 audit.append(auditInfo);
 const auditTable=document.createElement('div');auditTable.className='audit-rows';
 validRows.forEach((x,i)=>{const row=document.createElement('div');row.className='audit-row';row.innerHTML='<span>'+(i+1)+'. '+escHtml(x.ticket)+'</span><strong>'+x.odd.toFixed(1)+'倍</strong><small>逆数 '+(1/x.odd).toFixed(6)+'</small>';auditTable.append(row)});
 audit.append(auditTable);root.append(audit);
 const note=document.createElement('p');note.className='muted';note.textContent='未取得オッズ：'+(data.missing_odds_count??'—')+'点。オッズが不足する場合は判定を保留します。';root.append(note);
 const fundButton=document.createElement('button');fundButton.type='button';fundButton.className='primary';const oddsFresh=isCurrentOddsFresh();const oddsComplete=Number(data.missing_odds_count??data.candidate_count??0)===0;const allEvidenceComplete=stake.evidence_complete===true;fundButton.textContent=!oddsFresh?'最新オッズ未確認：資金配分ロック中':!oddsComplete?'未取得オッズあり：資金配分ロック中':!allEvidenceComplete?'展示・STデータ不足：資金配分ロック中':stake.escape_f_exception?'F例外条件確認済み：資金配分に反映する':'資金配分に反映する';fundButton.disabled=!oddsFresh||!oddsComplete||!allEvidenceComplete;fundButton.dataset.fundImport='true';fundButton.style.cssText='width:100%;margin:18px 0;padding:16px;font-size:1.05rem';fundButton.onclick=()=>{if(!isCurrentOddsFresh()||!oddsComplete||!allEvidenceComplete){alert('最新120点のオッズ、買い目全点のオッズ、通常条件または強力なイン逃げF例外条件を確認してから資金配分してください。');return}switchMainTab('funds');importRideSideToFunds()};root.append(fundButton);
 const details=document.createElement('details');details.className='result-detail';const summary=document.createElement('summary');summary.textContent='詳細データ（JSON）を表示';const pre=document.createElement('pre');pre.textContent=JSON.stringify(data,null,2);details.append(summary,pre);root.append(details);
}
function updateAiCreateProgress(percent,label,detail){
 const panel=document.getElementById('aiCreateProgress');
 if(!panel)return;
 panel.hidden=false;
 const value=Math.max(0,Math.min(100,Math.round(Number(percent)||0)));
 const bar=document.getElementById('aiCreateProgressBar');
 const number=document.getElementById('aiCreateProgressPercent');
 const title=document.getElementById('aiCreateProgressLabel');
 const note=document.getElementById('aiCreateProgressDetail');
 if(bar)bar.style.width=value+'%';
 if(number)number.textContent=value+'%';
 if(title)title.textContent=label||'AI予想を処理中';
 if(note)note.textContent=detail||'';
 // Mirror the same real progress value on the AI-create button itself.
 const createButton=document.getElementById('createAiPredictionButton');
 if(createButton&&createButton.disabled){
  createButton.textContent=value>0?'AI予想中 '+value+'%':(String(label||'').includes('失敗')?'エラー':'確認してください');
  createButton.setAttribute('aria-label',(label||'AI予想を処理中')+' '+value+'%');
 }
}
async function analyzeCore(skipDataRefresh=false){
  aiAnalysisPhase='レースデータ確認';
 const mode=document.getElementById('headMode').value;
 const namedNow=raceData().boats.filter(b=>String(b.racer||'').trim()).length;
 updateAiCreateProgress(10,'出走表・成績データを確認中',namedNow+'/6艇の選手データを確認しています');
 // If the six entrants are already loaded, do not block analysis on a second live-data request.
 // Missing optional statistics remain visible as missing and are not fabricated.
 if(!skipDataRefresh&&namedNow!==6){
  aiAnalysisPhase='出走表・成績データ取得';
  const ready=await ensureRaceDataLoaded(true);
  if(!ready)return false;
 }
 const currentNamed=raceData().boats.filter(b=>String(b.racer||'').trim()).length;
 updateAiCreateProgress(35,'出走表データの確認完了',currentNamed+'/6艇を確認しました');
 if(mode==='auto'){
  aiAnalysisPhase='AI頭候補選定';
  updateAiCreateProgress(50,'AIが頭候補を選定中','6艇の成績・展示・STを比較しています');
  try{await chooseAiHeads()}catch(e){throw e}
 }
 // Odds are optional for ranking. Fetch them in the background so the AI result appears first.
 if(document.getElementById('oddsMode').value==='auto'&&!isCurrentOddsFresh()&&!oddsFetchInProgress){
  document.getElementById('oddsStatus').textContent='AI分析を優先しています。最新オッズはバックグラウンドで取得します。';
  loadOdds(true).catch(()=>{});
 }
 const selected=getHeads();
 if(!selected.length){document.getElementById('result').textContent='頭候補を1艇以上選んでください。';return false}
 updateAiCreateProgress(70,'AI予想を計算中','選定した頭候補 '+selected.join('・')+'号艇で分析しています');
 const body={race:raceData(),heads:selected,odds:getOdds(),target_combined_odds:Number(document.getElementById('target').value||2)};
 aiAnalysisPhase='サーバーAI分析API通信';
 let r;
 try{
  r=await fetch('/api/analyze',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),cache:'no-store'});
 }catch(networkError){
  aiAnalysisPhase='サーバーAI分析API接続';
  throw new Error('APIへの通信に失敗しました：'+(networkError?.message||String(networkError)));
 }
 aiAnalysisPhase='サーバーAI分析API応答の解析';
 const responseText=await r.text();
 let data;
 try{data=JSON.parse(responseText);}
 catch(parseError){
  const excerpt=String(responseText||'').replace(/\s+/g,' ').slice(0,240);
  throw new Error('API応答がJSONではありません（HTTP '+r.status+'）。応答：'+(excerpt||'本文なし'));
 }
 if(!r.ok){
  const serverDetail=[data.error_type,data.error].filter(Boolean).join('：');
  const trace=typeof data.traceback==='string'&&data.traceback?data.traceback.split('\n').slice(-12).join('\n'):'';
  throw new Error('HTTP '+r.status+'：'+(serverDetail||data.detail||'AI分析APIでエラーが発生しました')+(trace?'\nサーバー発生箇所：\n'+trace:''));
 }
 // BOATERS snapshot is returned by /api/analyze from the same DB read used by escape checks.
 // Avoid a second network request and duplicate database lookup after the main prediction.
 aiAnalysisPhase='予想結果の画面描画';
 updateAiCreateProgress(90,'予想結果を画面に反映中','AI分析結果を表示しています');
 renderAnalysis(data);
 const resultRoot=document.getElementById('result');
 if(resultRoot){resultRoot.classList.remove('krx-result-reveal');void resultRoot.offsetWidth;resultRoot.classList.add('krx-result-reveal');}
 updateAiCreateProgress(100,'AI予想が完了しました','結果画面へ自動移動します');
 return true;
}

async function analyze(){
 // Bring the actual percentage/progress panel into view after it is revealed.
 const progressPanel=document.getElementById('aiCreateProgress');
 const button=document.getElementById('createAiPredictionButton');
 if(button?.disabled)return;
 const original=button?.textContent||'KRESTIVA AI予想を作成';
 if(button){button.disabled=true;button.classList.add('is-loading');button.textContent='データ確認・AI分析中…';button.setAttribute('aria-busy','true')}
 const result=document.getElementById('result');
 if(result){result.className='result-loading';const named=raceData().boats.filter(b=>String(b.racer||'').trim()).length;result.textContent=named===6?'6艇の読み込み済みデータでAI分析を開始します…':'出走表を確認しています…';}
 aiAnalysisPhase='開始処理';
 updateAiCreateProgress(2,'AI予想を開始','処理状況を確認しています');
 if(progressPanel){requestAnimationFrame(()=>progressPanel.scrollIntoView({behavior:'smooth',block:'center'}));}
 try{
  const completed=await analyzeCore();
  if(completed){
   switchMainTab('ai');
   setTimeout(()=>document.getElementById('predictionResultSection')?.scrollIntoView({behavior:'smooth',block:'start'}),120);
  }else{
   updateAiCreateProgress(0,'AI予想を中断しました','必要なデータまたは頭候補が不足しています。内容を確認してください。');
  }
 }catch(error){
  console.error('[KRESTIVA AI] failed phase='+aiAnalysisPhase,error);
  const detail='失敗箇所：'+aiAnalysisPhase+' ／ '+(error?.name||'Error')+'：'+(error?.message||String(error));
  if(result)result.textContent='AI分析でエラーが発生しました：'+detail;
  updateAiCreateProgress(0,'AI予想に失敗しました',detail);
 }
 finally{if(button){button.disabled=false;button.classList.remove('is-loading');button.textContent=original;button.removeAttribute('aria-busy')}}
}

async function showAll(){let out=[];for(let h of getHeads()){const r=await fetch('/api/rideside/'+h);const d=await r.json();out.push(`頭${h} / 軸${d.axis.join(',')} / ${d.count}点\n${d.tickets.join('\n')}`)}document.getElementById('result').textContent=out.join('\n\n')}

const ODDS_BOOKMARKLET = "javascript:(()=>{let path=location.pathname,m={kiryu:1,toda:2,edogawa:3,heiwajima:4,tamagawa:5,hamanako:6,gamagori:7,tokoname:8,tsu:9,mikuni:10,biwako:11,suminoe:12,amagasaki:13,naruto:14,marugame:15,kojima:16,miyajima:17,tokuyama:18,shimonoseki:19,wakamatsu:20,ashiya:21,fukuoka:22,karatsu:23,omura:24},a=path.match(/^\\/race\\/([^/]+)\\/(\d{4}-\d{2}-\d{2})\\/(\d{1,2})R\\/(data|odds)\\/?$/);if(!a||!m[a[1]]){alert('BOATERSの「連対率・展開」または「3連単オッズ」画面で実行してください');return}if(a[4]==='odds'&&new URLSearchParams(location.search).get('odds-content')!=='3rentan'){alert('BOATERSのオッズ画面で「3連単」を選択してから実行してください');return}let tab=a[4]==='data'?'ai':'odds',u='https://krestiva-ai-staging.onrender.com/?tab='+tab+'&date='+encodeURIComponent(a[2])+'&venue='+m[a[1]]+'&race='+Number(a[3]),w=window.open(a[4]==='data'?'about:blank':u,'krestivaAiMainTab');if(w){window.__krestivaAutoTab=w;try{w.focus()}catch(e){}}else alert('KRESTIVA AI用のタブを開けませんでした。Safariのポップアップ設定を確認してください。');let s=document.createElement('script');s.src='https://krestiva-ai-staging.onrender.com/static/odds-bookmarklet.js?v=54';document.head.appendChild(s)})()";
function copyOddsBookmarklet(){
  const status=document.getElementById('bookmarkletStatus');
  const old=document.getElementById('oddsBookmarkletFallback');if(old)old.remove();
  const panel=document.createElement('div');panel.id='oddsBookmarkletFallback';panel.style.cssText='margin:10px 0;padding:12px;border:2px solid #2563eb;border-radius:12px;background:#f8fbff';
  const note=document.createElement('p');note.textContent='下のコード欄を長押しして「すべて選択」→「コピー」してください。';note.style.cssText='margin:0 0 8px;font-weight:700;color:#234675';
  const area=document.createElement('textarea');area.value=ODDS_BOOKMARKLET;area.readOnly=true;area.setAttribute('aria-label','Safariブックマークレットコード');area.style.cssText='width:100%;height:130px;box-sizing:border-box;font-size:12px;padding:8px;user-select:text;-webkit-user-select:text';
  const copy=document.createElement('button');copy.type='button';copy.className='secondary';copy.textContent='コード欄を選択';copy.onclick=()=>{area.focus();area.select();};
  panel.append(note,area,copy);status.after(panel);status.textContent='コード欄を表示しました。長押ししてコピーしてください。';
  area.focus();area.select();
  if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(ODDS_BOOKMARKLET).then(()=>{status.textContent='自動コピーも完了しました。コード欄から手動コピーもできます。';}).catch(()=>{});}
}
async function importOddsFromClipboard(){
  const status=document.getElementById('bookmarkletStatus');
  try{
    const text=await navigator.clipboard.readText();
    const lines=text.split(/\\r?\n/).map(x=>x.trim()).filter(x=>/^([1-6]-){2}[1-6]=[0-9]+(?:\\.[0-9]+)?$/.test(x));
    if(!lines.length) throw new Error('クリップボードに3連単オッズがありません。公式画面でブックマークレットを実行してください。');
    document.getElementById('odds').value=lines.join('\n');
    const importedOdds=Object.fromEntries(lines.map(line=>{const [ticket,value]=line.split('=');return [ticket,Number(value)]}));
    renderOddsBoard(importedOdds);
    document.getElementById('oddsMode').value='manual';
    changeOddsMode();
    status.textContent=lines.length+'件の実オッズを取り込みました。取得できなかった組み合わせは空欄のままです。';
    document.getElementById('oddsStatus').textContent='Safariから'+lines.length+'件を取り込みました。';
  }catch(e){status.textContent='取り込み失敗：'+e.message+'。オッズ欄に直接貼り付けてもOKです。';}
}

function readLocalBets(){
  try{
    const value=JSON.parse(localStorage.getItem(LOCAL_BET_KEY)||'[]');
    if(!Array.isArray(value))return [];
    let changed=false;
    value.forEach(x=>{if(x.key==="2026-12-09-19-6"&&Number(x.stake)===8000&&Number(x.payout||0)===0&&x.recordType!=="test"){x.recordType="test";x.note="テスト記録";changed=true}});
    if(changed)localStorage.setItem(LOCAL_BET_KEY,JSON.stringify(value));
    return value;
  }catch(e){return [];}
}
function renderLocalBetSummary(){
  const el=document.getElementById('localBetSummary');if(!el)return;
  const allRows=readLocalBets();
  const rows=allRows.filter(x=>x.recordType!=='test');
  if(!allRows.length){el.textContent='記録はまだありません。';return;}
  const settledRows=rows.filter(x=>x.settled!==false);
  const pendingRows=rows.filter(x=>x.settled===false);
  const pendingStake=pendingRows.reduce((total,x)=>total+(Number(x.stake)||0),0);
  const sum=items=>items.reduce((a,x)=>({stake:a.stake+x.stake,payout:a.payout+x.payout}),{stake:0,payout:0});
  const format=(items)=>{
    const t=sum(items),net=t.payout-t.stake,roi=t.stake? t.payout/t.stake*100:null;
    return '件数 '+items.length+'件／購入 '+t.stake.toLocaleString()+'円／払戻 '+t.payout.toLocaleString()+'円／収支 '+(net>=0?'+':'')+net.toLocaleString()+'円／回収率 '+(roi===null?'—':roi.toFixed(1)+'%');
  };
  const tiers=[
    ['1.00〜1.49倍',x=>x.odds>=1&&x.odds<1.5],
    ['1.50〜1.79倍',x=>x.odds>=1.5&&x.odds<1.8],
    ['1.80〜2.00倍',x=>x.odds>=1.8&&x.odds<=2],
    ['2.00倍超',x=>x.odds>2],
    ['オッズ未記録',x=>!x.odds]
  ];
  const venues=[...new Set(settledRows.map(x=>Number(x.venue)))].sort((a,b)=>a-b);
  const venueSummary=venues.map(v=>{const items=settledRows.filter(x=>Number(x.venue)===v),t=sum(items),roi=t.stake?t.payout/t.stake*100:null;return (venueNames[v]||('場'+v))+'：'+items.length+'件／収支 '+(t.payout-t.stake>=0?'+':'')+(t.payout-t.stake).toLocaleString()+'円／回収率 '+(roi===null?'—':roi.toFixed(1)+'%')}).join('\n');
  el.textContent='【確定済み実績】\n'+format(settledRows)+'\n結果待ち '+pendingRows.length+'件／購入額 '+pendingStake.toLocaleString()+'円（回収率の計算から除外）\n\n【競艇場別・実購入額ベース】\n'+(venueSummary||'記録なし')+'\n\n【合成オッズ区分別】\n'+tiers.map(([name,fn])=>name+'：'+format(settledRows.filter(fn))).join('\n')+'\n\n【最近の記録】\n'+rows.slice().sort((a,b)=>b.date.localeCompare(a.date)).slice(0,10).map(x=>x.date+' '+String(x.venue).padStart(2,'0')+'｜'+(x.venueName||venueNames[x.venue]||'競艇場不明')+' '+x.race+'R｜'+x.stake.toLocaleString()+'円→'+x.payout.toLocaleString()+'円｜'+(x.settled===false?'結果待ち':'確定')+'｜'+(x.odds?x.odds+'倍':'オッズ未記録')).join('\n');
}

async function applySelectedAiTicketsToFunds(){
 const status=document.getElementById('fundSelectedAiStatus');
 const d=lastRideSideFundData;
 if(!d){if(status)status.textContent='先にAI予想を作成してください。';alert('先にAI予想を作成してください。');return;}
 const checks=[...document.querySelectorAll('.unified-ticket-check:checked')];
 const selectedTickets=[...new Set(checks.map(node=>normalizeTicketKey(node.dataset.unifiedTicket)).filter(ticket=>/^([1-6])-([1-6])-([1-6])$/.test(ticket)))];
 if(!selectedTickets.length){if(status)status.textContent='AI予想画面で反映したい買い目にチェックを入れてください。';alert('AI予想画面で買い目を選択してください。');return;}
 const groups=d.unified_ticket_ranking||{};
 const all=[...(groups.top_six||[]),...(groups.a_rank||[]),...(groups.cover||[])];
 const selectedRows=selectedTickets.map(ticket=>all.find(row=>normalizeTicketKey(row.ticket)===ticket)).filter(Boolean);
 if(selectedRows.length!==selectedTickets.length){alert('選択した買い目の一部を予想データから確認できません。AI予想を再作成してください。');return;}
 const existing=fundRows().filter(row=>/^([1-6])-([1-6])-([1-6])$/.test(row.ticket));
 const existingByTicket=new Map(existing.map(row=>[row.ticket,row]));
 const merged=[...new Map([...existing.map(row=>[row.ticket,{ticket:row.ticket,odds:row.odds}]),...selectedRows.map(row=>[normalizeTicketKey(row.ticket),row])]).values()];
 if(status)status.textContent='選択 '+selectedRows.length+'点を確認中です。既存の金額は保持します…';
 let imported=false;
 try{
  imported=await importRideSideToFunds(merged);
 }catch(error){
  if(status)status.textContent='反映エラー：'+(error?.message||String(error));
  return;
 }
 if(imported!==true){
  if(status&&status.textContent.includes('確認中'))status.textContent='反映できませんでした。日付・競艇場・レースと最新オッズの状態を確認してください。既存の金額は変更していません。';
  return;
 }
 // The importer creates the verified list; restore amounts already entered by the user.
 const rows=[...document.querySelectorAll('#fundRows .fund-row')];
 rows.forEach(row=>{
  const ticket=row.querySelector('.fund-ticket')?.value.trim();
  const old=existingByTicket.get(ticket);
  if(old&&Number(old.amount)>0){
   const amount=row.querySelector('.fund-amount');if(amount)amount.value=String(old.amount);
  }
 });
 const total=fundRows().reduce((sum,row)=>sum+(Number(row.amount)||0),0);
 const budget=document.getElementById('fundBudget');if(budget&&total>0)budget.value=String(total);
 updateFundTotals();
 if(status)status.textContent='反映完了：選択した '+selectedRows.length+'点を資金配分に反映しました。既存の購入金額は保持しています。下の「反映した買い目の入力欄へ移動」で確認できます。';
}
function jumpToAppliedFundRows(){
 const target=document.getElementById('fundRows');
 if(!target){alert('資金配分の買い目欄が見つかりません。');return;}
 target.scrollIntoView({behavior:'smooth',block:'center'});
 target.querySelector('.fund-row input')?.focus({preventScroll:true});
}
async function importRideSideToFunds(unifiedSelection=null){
 const d=lastRideSideFundData;
 if(!d){alert("先にAI予想タブでKRESTIVA AI予想を作成してください。AI予想を作成したタブと同じSafari内で開いてください。");return}
 const selectedDate=(document.getElementById('fundDate')?.value||d.race_date||document.getElementById('raceDate')?.value||localDateString());
 const dateKey=selectedDate.replaceAll('-','');
 const venueValue=String(d.venue).padStart(2,'0');
 const raceValue=Number(d.race_no);
 const aiDate=String(d.race_date||document.getElementById('raceDate')?.value||'');
 const aiDateKey=aiDate.replaceAll('-','');
 const currentVenue=String(document.getElementById('venue')?.value||'').padStart(2,'0');
 const currentRace=Number(document.getElementById('race')?.value||0);
 const currentDate=document.getElementById('raceDate')?.value||'';
 if((aiDateKey&&aiDateKey!==dateKey) || (currentVenue&&currentVenue!==venueValue) || (currentRace&&currentRace!==raceValue) || (currentDate&&currentDate.replaceAll('-','')!==dateKey)){
   alert('AI予想と資金配分の日付・競艇場・レースが一致していません。AI予想日：'+(aiDate||'不明')+'／資金配分日：'+selectedDate+'。レースタブで同じ日付・場・レースを選び、AI予想を作り直してください。');return false;
 }
 const headsToCheck=Array.isArray(d.heads)&&d.heads.length?d.heads:getHeads();
 let oddsCheck=null;
 if(!headsToCheck.length){alert('予想の頭候補が確認できません。AI予想を作り直してください。');return}
 try{
   const params=new URLSearchParams({race_date:dateKey});
   headsToCheck.forEach(h=>params.append('heads',String(h)));
   const venuePath=encodeURIComponent(Number(venueValue));
   const oddsUrl='/api/odds/safari-import/'+venuePath+'/'+raceValue+'?'+params.toString();
   const oddsController=new AbortController();
   const oddsTimeout=setTimeout(()=>oddsController.abort(),15000);
   let oddsResponse;
   try{
    oddsResponse=await fetch(oddsUrl,{cache:'no-store',signal:oddsController.signal});
   }finally{
    clearTimeout(oddsTimeout);
   }
   oddsCheck=await oddsResponse.json();
   const age=Number(oddsCheck.age_seconds);
   const closingSnapshot=oddsCheck.odds_phase==='closing'||oddsCheck.freshness==='closing';
   const oddsMap=oddsCheck.all_odds&&typeof oddsCheck.all_odds==='object'?oddsCheck.all_odds:(oddsCheck.odds&&typeof oddsCheck.odds==='object'?oddsCheck.odds:{});
   const completeCount=Object.keys(oddsMap).filter(ticket=>/^([1-6])-([1-6])-([1-6])$/.test(ticket)&&new Set(ticket.split('-')).size===3&&Number.isFinite(Number(oddsMap[ticket]))&&Number(oddsMap[ticket])>=1).length;
   const expectedCount=expectedTrifectaCount(oddsCheck.scratched_boats);
    const completeSnapshot=oddsResponse.ok&&oddsCheck.available&&completeCount===expectedCount&&Number(oddsCheck.missing_odds_count||0)===0;
   const liveFresh=completeSnapshot&&oddsCheck.freshness==='fresh'&&Number.isFinite(age)&&age>=0&&age<=180;
   if(!liveFresh&&!(completeSnapshot&&closingSnapshot)){
     currentOddsFresh=false;currentOddsCapturedAt=null;fundVerificationMode=false;setOddsCapturedAt(null,'最新オッズ未確認');
     const reason=oddsCheck.warning||oddsCheck.detail||('確認点数 '+completeCount+'/'+expectedCount+'点・経過 '+(Number.isFinite(age)?age+'秒':'不明'));
     const dateDebug='\n指定日：'+(oddsCheck.requested_date||dateKey)+'／サーバー日付：'+(oddsCheck.server_date||'未返却');
     alert('資金配分への反映を停止しました。欠場艇を除いた全有効オッズ、または完全な締切スナップショットが必要です。'+reason+dateDebug+' BOATERSで同じ日付・競艇場・レースのオッズを再取得してください。');
     return false;
   }
   currentOddsFresh=liveFresh;
   fundVerificationMode=!liveFresh&&closingSnapshot;
   currentOddsCapturedAt=oddsCheck.captured_at||oddsCheck.fetched_at;
   setOddsCapturedAt(currentOddsCapturedAt,fundVerificationMode?'締切オッズ検証専用':'サーバー再確認済み');
   if(fundVerificationMode){
     const testToggle=document.getElementById('fundTestRecord');
     if(testToggle)testToggle.checked=true;
     setFundOddsAutoStatus('締切時オッズ'+completeCount+'/'+expectedCount+'点を読み込みました。検証専用として記録します。実購入・投票用の最新オッズではありません。','warn');
   }
 }catch(oddsCheckError){
   currentOddsFresh=false;currentOddsCapturedAt=null;setOddsCapturedAt(null,'確認失敗');
   alert('サーバーで最新120点を再確認できませんでした。通信状態を確認してBOATERSから再取得してください。'+(oddsCheckError?.message||String(oddsCheckError)));
   return false;
 }
 const priced=normalizeTicketRows(d.priced_candidates),candidates=normalizeTicketRows(d.rideside_candidates);
 const stakeSignal=d.low_odds_stake_signal||{};
 // Use the six-ticket preset only when the server confirms S-tier and the exact 5,000-yen allocation.
 const presetRows=Array.isArray(stakeSignal.stake_tickets)?stakeSignal.stake_tickets:[];
 const presetTotal=presetRows.reduce((sum,item)=>sum+(Number(item.stake_yen)||0),0);
 const useSixPointPreset=stakeSignal.tier==="S"&&presetRows.length===6&&presetTotal===5000
   &&presetRows.every(item=>item.ticket&&Number.isFinite(Number(item.odds))&&Number(item.odds)>=1&&Number(item.stake_yen)>0);
 const unifiedGroups=d.unified_ticket_ranking||{};
 const selectedUnified=Array.isArray(unifiedSelection)?unifiedSelection:(unifiedSelection&&Array.isArray(unifiedGroups[unifiedSelection])?unifiedGroups[unifiedSelection]:null);
 const verifiedOdds=oddsCheck.all_odds&&typeof oddsCheck.all_odds==='object'?oddsCheck.all_odds:(oddsCheck.odds&&typeof oddsCheck.odds==='object'?oddsCheck.odds:{});
 const rows=selectedUnified
  ? selectedUnified.filter(item=>item.ticket&&Number(verifiedOdds[item.ticket])>0).map(item=>({...item,odds:Number(verifiedOdds[item.ticket])}))
  : (useSixPointPreset?presetRows:(priced.length?priced:candidates));
 if(selectedUnified&&rows.length!==selectedUnified.length){alert('選択した区分のオッズが全点確認できません。未確認の買い目があるため資金配分への反映を中止しました。');return}
 const unique=[...new Map(rows.map(x=>{const ticket=ticketText(x);return [ticket,{ticket,odd:typeof x==="object"?(x.odds??x.odd??x.price):null,amount:useSixPointPreset?Number(x.stake_yen):null}]})).values()].filter(x=>x.ticket);
 if(!unique.length){alert("KRESTIVA AIの買い目がありません。頭候補を選んで予想を作成してください。");return}
 // Keep the AI-selected tickets in the per-race memo as well as the funding
 // rows, so the memo badge and the funding import stay in sync.
 const memoMerged=new Map(currentOddsMemo().map(item=>[item.ticket,item]));
 unique.forEach(item=>{
   const old=memoMerged.get(item.ticket)||{};
   const odd=Number(item.odd);
   memoMerged.set(item.ticket,{...old,ticket:item.ticket,
     odds:Number.isFinite(odd)&&odd>0?odd:(old.odds??null),
     amount:Number(item.amount)>0?Number(item.amount):(Number(old.amount)||0),
     source:'KRESTIVA AI予想'});
 });
 saveCurrentOddsMemo([...memoMerged.values()]);
 if(selectedUnified){
  const budget=5000,each=Math.floor(budget/unique.length/100)*100;let remainder=budget-each*unique.length;
  unique.forEach((item,index)=>{item.amount=each+(index===0?remainder:0)});
 }
 document.getElementById("fundRows").innerHTML="";
 if(document.getElementById("fundSettled"))document.getElementById("fundSettled").checked=false;
 unique.forEach(x=>addFundRow(x.ticket,(selectedUnified||useSixPointPreset)?x.amount:"",x.odd));
 if(selectedUnified){
  document.getElementById("fundBudget").value="5000";
  const signalNode=document.getElementById("fundStakeSignal");
  if(signalNode)signalNode.textContent="KRESTIVA AI総合ランキングから選択した"+unique.length+"点を資金配分へ反映しました。合計5,000円の仮配分です。金額・最新オッズを確認してから保存してください。";
 }
 if(useSixPointPreset){
   document.getElementById("fundBudget").value="5000";
   document.getElementById("fundOdds").value=Number(stakeSignal.six_ticket_combined_odds).toFixed(2);
   const signalNode=document.getElementById("fundStakeSignal");
   if(signalNode)signalNode.textContent="Sランク条件を満たしたため、AI優先順位トップ6を6点・合計5,000円（900/900/800/800/800/800円）で自動反映しました。保存前に買い目・オッズ・金額を確認してください。";
 }else if(d.combined_odds!=null)document.getElementById("fundOdds").value=Number(d.combined_odds).toFixed(2);
 document.getElementById("fundVenue").value=venueValue;
 document.getElementById("fundRace").value=String(raceValue);
 document.getElementById("fundDate").value=selectedDate;
 updateFundTotals();
 persistCurrentFundMemoToServer().catch(error=>{
  const memoStatus=document.getElementById('fundStakeSignal');
  if(memoStatus)memoStatus.textContent='AI買い目は画面に反映済みですが、サーバー保存に失敗しました：'+(error?.message||String(error));
 });
 // Preserve the AI preset/manual amounts after odds refresh; reallocation is user-triggered only.
 fundAutoTorigamiEnabled=false;
 fundAutoTorigamiPending=false;
 if(selectedUnified)switchMainTab('funds');
 return true;
}
async function importOddsMemoToFunds(options={}){
 const silent=Boolean(options&&options.silent);
 const status=document.getElementById('fundStakeSignal');
 try{
  // Use the funding screen's selected race, not whichever race is active
  // in the prediction panel.
  const dated=document.getElementById('fundDate')?.value||document.getElementById('raceDate')?.value||localDateString();
  const venue=Number(document.getElementById('fundVenue')?.value||document.getElementById('venue')?.value||0);
  const race=Number(document.getElementById('fundRace')?.value||document.getElementById('race')?.value||1);
  const raceKey=String(dated).replaceAll('-','')+'-'+venue+'-'+race;
  const all=readOddsMemos();
  let remote=null;
  try{remote=await loadOddsMemoRaceFromServer(dated,venue,race);}catch(error){
   if(status)status.textContent='サーバー読込に失敗。端末保存を確認します…';
  }
  const localRows=Array.isArray(all[raceKey])?all[raceKey]:[];
  if(!remote&&localRows.length){
   try{
    await persistOddsMemoRaceToServer(raceKey,localRows,memoCombinedOdds(localRows));
    if(status)status.textContent='端末メモ '+localRows.length+'点をサーバーへ移行しました。読み込み中…';
   }catch(syncError){
    if(status)status.textContent='サーバー移行は未完了ですが、端末メモから読み込みます：'+(syncError?.message||String(syncError));
   }
  }
  // Merge server and device copies instead of letting an empty/stale server
  // response hide a valid local memo. The local copy is the latest user-edited
  // allocation on this device, so its amount wins for duplicate tickets.
  const remoteRows=remote&&Array.isArray(remote.tickets)?remote.tickets:[];
  const mergedMemo=new Map(dedupeOddsMemoRows(remoteRows).map(row=>[String(row.ticket),row]));
  dedupeOddsMemoRows(localRows).forEach(localRow=>{
   const key=String(localRow.ticket||'');
   const previous=mergedMemo.get(key)||{};
   const localAmount=Number(localRow.amount)||0;
   const remoteAmount=Number(previous.amount)||0;
   mergedMemo.set(key,{
    ...previous,...localRow,
    amount:localAmount>0?localAmount:remoteAmount,
    odds:localRow.odds??previous.odds??null
   });
  });
  const rows=[...mergedMemo.values()]
   .filter(row=>row&&/^([1-6])-([1-6])-([1-6])$/.test(String(row.ticket||'')));
  if(!rows.length){
   if(status)status.textContent='このレースの買い目メモがありません（'+raceKey+'）。開催日・場・レースを確認してください。';
   if(!silent)alert('このレースの買い目メモがありません。対象：'+raceKey);
   return false;
  }
  const amountTotal=rows.reduce((sum,row)=>sum+(Number(row.amount)||0),0);
  const fundRowsNode=document.getElementById('fundRows');
  if(!fundRowsNode)throw new Error('資金配分の買い目入力欄が見つかりません。');
  fundRowsNode.innerHTML='';
  if(document.getElementById('fundSettled'))document.getElementById('fundSettled').checked=false;
  rows.forEach(row=>addFundRow(row.ticket,Number(row.amount)>0?Number(row.amount):'',row.odds??''));
  const dateInput=document.getElementById('fundDate'),venueInput=document.getElementById('fundVenue'),raceInput=document.getElementById('fundRace');
  if(dateInput)dateInput.value=dated;
  if(venueInput)venueInput.value=String(venue);
  if(raceInput)raceInput.value=String(race);
  const combined=memoCombinedOdds(rows);
  const oddsInput=document.getElementById('fundOdds'),budgetInput=document.getElementById('fundBudget');
  if(oddsInput)oddsInput.value=combined?combined.toFixed(2):'';
  if(budgetInput)budgetInput.value=amountTotal?String(amountTotal):'';
  updateFundTotals();
  // Importing a saved allocation must never trigger automatic reallocation.
  fundAutoTorigamiEnabled=false;
  fundAutoTorigamiPending=false;
  if(status)status.textContent='読み込み完了：'+rows.length+'点／合計 '+amountTotal.toLocaleString()+'円（'+raceKey+'）。';
  if(typeof refreshFundOdds==='function')Promise.resolve(refreshFundOdds()).catch(error=>{
   if(status)status.textContent+=' オッズ更新失敗：'+(error?.message||String(error));
  });
  if(!silent)alert('買い目メモ '+rows.length+'点'+(amountTotal?'と購入金額 '+amountTotal.toLocaleString()+'円':'')+'を資金配分へ読み込みました。');
  return true;
 }catch(error){
  if(status)status.textContent='メモ読み込みエラー：'+(error?.message||String(error));
  if(!silent)alert('買い目メモを読み込めませんでした：'+(error?.message||String(error)));
  return false;
 }
}
window.importOddsMemoToFunds=importOddsMemoToFunds;
function distributeFundBudget(){
 const budget=Math.max(0,Math.floor(Number(document.getElementById("fundBudget").value)||0)),rows=[...document.querySelectorAll("#fundRows .fund-row")];
 if(!rows.length||!budget){alert("先にKRESTIVA AI予想を読み込み、レース予算を入力してください。");return}
 const units=Math.floor(budget/100);
 if(units<rows.length){alert("均等配分には最低でも1点100円、合計"+(rows.length*100).toLocaleString()+"円が必要です。金額は変更していません。");return}
 const baseUnits=Math.floor(units/rows.length),extraUnits=units%rows.length;
 rows.forEach((row,i)=>{
  const input=row.querySelector(".fund-amount");
  input.value=(baseUnits+(i<extraUnits?1:0))*100;
 });
 const allocated=Math.floor(budget/100)*100,unused=budget-allocated;
 updateFundTotals();
 persistFundAllocationAfterDistribution();
 if(unused>0)alert("100円単位で均等配分しました。予算のうち"+unused+"円は100円未満のため未配分です。");
} 
function distributeFundPayoutEvenly(){
 const budget=Math.floor((Number(document.getElementById("fundBudget").value)||0)/100)*100;
 const rows=[...document.querySelectorAll("#fundRows .fund-row")];
 if(!rows.length||budget<=0){alert("先に買い目とレース予算を設定してください。");return}
 const items=rows.map(row=>({row,amount:row.querySelector(".fund-amount"),odds:Number(row.querySelector(".fund-odd").value)}));
 const invalid=items.filter(x=>!Number.isFinite(x.odds)||x.odds<=0);
 if(invalid.length){alert("オッズ未取得・無効の買い目が"+invalid.length+"点あります。全点の最新オッズを取得してから実行してください。");return}
 const totalUnits=budget/100;
 if(totalUnits<items.length){alert("予算が少なすぎます。最低でも1点100円、合計"+(items.length*100).toLocaleString()+"円が必要です。");return}
 if(!confirm("最新オッズを使い、払戻見込みができるだけ近くなるように"+budget.toLocaleString()+"円を再配分します。現在の金額は上書きされます。よろしいですか？"))return;
 let low=0,high=Math.max(...items.map(x=>x.odds))*budget*2;
 for(let k=0;k<70;k++){
  const mid=(low+high)/2;
  const units=items.reduce((sum,x)=>sum+Math.max(1,Math.floor(mid/(100*x.odds))),0);
  if(units<=totalUnits)low=mid;else high=mid;
 }
 const allocations=items.map(x=>Math.max(1,Math.floor(low/(100*x.odds))));
 let used=allocations.reduce((a,b)=>a+b,0);
 while(used<totalUnits){
  let best=0,bestReturn=Infinity;
  for(let i=0;i<items.length;i++){
   const projected=(allocations[i]+1)*100*items[i].odds;
   if(projected<bestReturn){bestReturn=projected;best=i;}
  }
  allocations[best]++;used++;
 }
 while(used>totalUnits){
  let best=-1,bestReturn=-Infinity;
  for(let i=0;i<items.length;i++){
   if(allocations[i]<=1)continue;
   const projected=(allocations[i]-1)*100*items[i].odds;
   if(projected>bestReturn){bestReturn=projected;best=i;}
  }
  if(best<0)break;
  allocations[best]--;used--;
 }
 items.forEach((x,i)=>{x.amount.value=String(allocations[i]*100)});
 updateFundTotals();
 persistFundAllocationAfterDistribution();
 const returns=items.map((x,i)=>allocations[i]*100*x.odds);
 const min=Math.min(...returns),max=Math.max(...returns);
 const total=allocations.reduce((a,b)=>a+b,0)*100;
 alert("払戻見込みを均等化する配分を設定しました。\n購入合計："+total.toLocaleString()+"円\n払戻見込みの幅："+Math.round(min).toLocaleString()+"〜"+Math.round(max).toLocaleString()+"円\n各買い目100円以上。金額を確認して保存してください。");
}
function currentFundAutoRaceKey(){
 return [document.getElementById('fundDate')?.value||'',document.getElementById('fundVenue')?.value||'',document.getElementById('fundRace')?.value||''].join('|');
}
function runAutoFundTorigami(){
 const raceKey=currentFundAutoRaceKey();
 if(fundAutoTorigamiEnabled&&fundAutoTorigamiRaceKey!==raceKey)fundAutoTorigamiEnabled=false;
 if(!fundAutoTorigamiPending&&!fundAutoTorigamiEnabled)return false;
 const rows=[...document.querySelectorAll("#fundRows .fund-row")];
 const budget=Math.floor((Number(document.getElementById("fundBudget")?.value)||0)/100)*100;
 if(!rows.length||budget<=0)return false;
 if(currentOddsFresh!==true||fundVerificationMode===true){
  setFundOddsAutoStatus("自動トリガミ回避：投票用の最新オッズ確認待ちです。締切・過去オッズでは自動配分しません。","warn");
  return false;
 }
 const invalid=rows.filter(row=>{const odd=Number(row.querySelector(".fund-odd")?.value);return !Number.isFinite(odd)||odd<=0});
 if(invalid.length){
  setFundOddsAutoStatus("自動トリガミ回避待機中：オッズ未確認の買い目が"+invalid.length+"点あります。","warn");
  return false;
 }
 fundAutoTorigamiPending=false;
 fundAutoTorigamiEnabled=true;
 fundAutoTorigamiRaceKey=raceKey;
 const applied=distributeFundAvoidTorigami({automatic:true});
 return applied;
}
function distributeFundAvoidTorigami(options={}){
 const automatic=Boolean(options.automatic);
 const budget=Math.floor((Number(document.getElementById("fundBudget").value)||0)/100)*100;
 const rows=[...document.querySelectorAll("#fundRows .fund-row")];
 if(!rows.length||budget<=0){if(automatic)setFundOddsAutoStatus("自動配分待機中：買い目とレース予算を設定してください。","warn");else alert("買い目とレース予算を設定してください。");return false}
 const items=rows.map(row=>({amount:row.querySelector(".fund-amount"),odds:Number(row.querySelector(".fund-odd").value)}));
 const invalid=items.filter(x=>!Number.isFinite(x.odds)||x.odds<=0);
 if(invalid.length){if(automatic)setFundOddsAutoStatus("自動配分を保留：オッズ未取得の買い目が"+invalid.length+"点あります。","warn");else alert("最新オッズが未取得の買い目が"+invalid.length+"点あります。全点のオッズを確認してください。");return false}
 const units=budget/100;
 const minimum=items.map(x=>Math.max(1,Math.ceil((budget/x.odds)/100)));
 const required=minimum.reduce((a,b)=>a+b,0)*100;
 if(required>budget){
  const message="全買い目の払戻見込みを購入合計以上にするには最低"+required.toLocaleString()+"円必要です（予算："+budget.toLocaleString()+"円、不足："+(required-budget).toLocaleString()+"円）。買い目を絞るか予算を見直してください。金額は変更していません。";
  if(automatic)setFundOddsAutoStatus("自動トリガミ回避できません："+message,"warn");
  else alert("この買い目数・オッズでは、全買い目の払戻見込みを購入合計以上にする配分はできません。\n最低必要額："+required.toLocaleString()+"円\n予算："+budget.toLocaleString()+"円\n不足："+(required-budget).toLocaleString()+"円\n買い目を絞るか、予算を見直してください。金額は変更していません。");
  return false;
 }
 if(!automatic&&!confirm("全買い目の払戻見込みが購入合計"+budget.toLocaleString()+"円以上になる最低額を確保し、残額で払戻見込みの差を小さくします。実際の的中・利益を保証するものではありません。現在の金額は上書きされます。実行しますか？"))return false;
 const allocation=[...minimum];
 let remaining=units-allocation.reduce((a,b)=>a+b,0);
 while(remaining>0){
  let best=0,bestReturn=Infinity;
  for(let i=0;i<items.length;i++){
   const projected=allocation[i]*100*items[i].odds;
   if(projected<bestReturn){bestReturn=projected;best=i;}
  }
  allocation[best]++;remaining--;
 }
 items.forEach((x,i)=>{x.amount.value=String(allocation[i]*100)});
 updateFundTotals();
 persistFundAllocationAfterDistribution();
 const returns=allocation.map((n,i)=>n*100*items[i].odds);
 const min=Math.min(...returns),max=Math.max(...returns);
 const message="購入合計："+budget.toLocaleString()+"円／払戻見込み："+Math.round(min).toLocaleString()+"〜"+Math.round(max).toLocaleString()+"円";
 if(automatic)setFundOddsAutoStatus("✓ 最新オッズでトリガミ回避配分を自動設定しました。"+message+"。保存前に内容を確認してください。","good");
 else alert("配分を設定しました。\n購入合計："+budget.toLocaleString()+"円\n各買い目の払戻見込み："+Math.round(min).toLocaleString()+"〜"+Math.round(max).toLocaleString()+"円\n全点が購入合計以上になる計算です。オッズ変動や実際の払戻差により結果は変わります。");
 return true;
}
document.getElementById("fundBudget")?.addEventListener("change",()=>{
 fundAutoTorigamiPending=true;
 runAutoFundTorigami();
});

function sortFundRows(){
 const container=document.getElementById("fundRows");
 const mode=document.getElementById("fundSortOrder")?.value||"original";
 if(!container)return;
 const rows=[...container.querySelectorAll(".fund-row")];
 const num=(row,selector)=>{const raw=row.querySelector(selector)?.value;if(raw==null||raw==="")return null;const n=Number(raw);return Number.isFinite(n)?n:null};
 const metric=row=>{
  if(mode==="oddsAsc"||mode==="oddsDesc")return num(row,".fund-odd");
  if(mode==="amountAsc"||mode==="amountDesc")return num(row,".fund-amount");
  if(mode==="returnAsc"||mode==="returnDesc"){const a=num(row,".fund-amount"),o=num(row,".fund-odd");return a!==null&&o!==null?a*o:null;}
  return Number(row.dataset.fundSortOrder||0);
 };
 rows.sort((a,b)=>{
  if(mode==="ticketAsc"){const at=a.querySelector(".fund-ticket")?.value||"",bt=b.querySelector(".fund-ticket")?.value||"";return at.localeCompare(bt,"ja",{numeric:true})||Number(a.dataset.fundSortOrder||0)-Number(b.dataset.fundSortOrder||0);}
  const av=metric(a),bv=metric(b);
  if(av===null&&bv===null)return Number(a.dataset.fundSortOrder||0)-Number(b.dataset.fundSortOrder||0);
  if(av===null)return 1;if(bv===null)return -1;
  return (mode.endsWith("Desc")?bv-av:av-bv)||(Number(a.dataset.fundSortOrder||0)-Number(b.dataset.fundSortOrder||0));
 });
 rows.forEach(row=>container.appendChild(row));
}
function addFundRow(ticket,amount,odd){
 const row=document.createElement("div");row.className="fund-row";
 row.dataset.fundSortOrder=String(fundSortSequence++);
 row.style.cssText="display:grid;grid-template-columns:minmax(62px,1.05fr) minmax(58px,.9fr) minmax(52px,.8fr) minmax(68px,1.05fr) 32px;gap:5px;align-items:end;margin:5px 0;padding:7px 6px;border:1px solid var(--border,#d5ddeb);border-radius:9px;background:var(--surface,#fff);min-width:0;box-sizing:border-box";
 const makeField=(label,cls,placeholder,value,type="text")=>{
  const box=document.createElement("label");box.style.cssText="display:flex;flex-direction:column;gap:3px;font-size:10px;line-height:1.2;color:var(--muted,#68758a);min-width:0;overflow:hidden";box.textContent=label;
  const input=document.createElement("input");input.type=type;input.placeholder=placeholder;input.className=cls;input.value=value??"";
  if(type==="number"){input.min="0";input.step=cls==="fund-amount"?"100":"0.01";input.inputMode="decimal"}
  input.style.cssText="width:100%;min-width:0;box-sizing:border-box;padding:7px 3px;border:1px solid #d5ddeb;border-radius:6px;font-size:12px;line-height:1.2;text-align:center";
  box.append(input);return {box,input};
 };
 const t=makeField("買い目","fund-ticket","1-2-3",ticket);
 const a=makeField("金額","fund-amount","円",amount,"number");
 const o=makeField("オッズ","fund-odd","倍",odd,"number");
 const estimate=document.createElement("div");estimate.style.cssText="display:flex;flex-direction:column;justify-content:flex-end;gap:5px;min-width:0;font-size:10px;line-height:1.2;color:var(--muted,#68758a);text-align:center";
 const estimateLabel=document.createElement("span");estimateLabel.textContent="払戻見込";
 const value=document.createElement("strong");value.className="fund-return-estimate";value.style.cssText="font-size:12px;color:var(--text,#172033);white-space:nowrap;overflow:hidden;text-overflow:clip";value.textContent="—";estimate.append(estimateLabel,value);
 const d=document.createElement("button");d.type="button";d.className="secondary";d.textContent="×";d.setAttribute("aria-label","この買い目を削除");d.title="削除";d.onclick=()=>{row.remove();updateFundTotals();persistCurrentFundMemoToServer().catch(error=>{const status=document.getElementById('fundStakeSignal');if(status)status.textContent='メモ同期エラー：'+(error?.message||String(error));})};d.style.cssText="min-width:0;width:32px;height:34px;padding:0;font-size:18px;line-height:1;border-radius:7px;align-self:end";
 row.append(t.box,a.box,o.box,estimate,d);document.getElementById("fundRows").append(row);
 [t.input,o.input].forEach(input=>{
  input.oninput=updateFundTotals;
  input.addEventListener("change",()=>persistCurrentFundMemoToServer().catch(error=>{
   const status=document.getElementById('fundStakeSignal');if(status)status.textContent='買い目・オッズのサーバー同期エラー：'+(error?.message||String(error));
  }));
 });
 a.input.oninput=updateFundTotals;
 a.input.addEventListener("change",()=>{const n=Number(a.input.value);if(Number.isFinite(n)&&n>=0)a.input.value=String(Math.round(n/100)*100);updateFundTotals();persistCurrentFundMemoToServer().catch(error=>{const status=document.getElementById('fundStakeSignal');if(status)status.textContent='金額のサーバー同期エラー：'+(error?.message||String(error));})});
 updateFundTotals();
}
function fundRows(){return Array.from(document.querySelectorAll("#fundRows .fund-row")).map(row=>{const amount=Number(row.querySelector(".fund-amount").value)||0,rawOdd=row.querySelector(".fund-odd").value,odd=rawOdd===""?null:Number(rawOdd);return {ticket:row.querySelector(".fund-ticket").value.trim(),amount,odds:odd,estimated_return:odd!==null&&Number.isFinite(odd)&&odd>0?Math.round(amount*odd):null}}).filter(x=>x.ticket||x.amount||x.odds!==null)}

async function copyFundTicketsForTeleboat(){
 const status=document.getElementById("fundTeleboatCopyStatus");
 const date=document.getElementById("fundDate")?.value||"";
 const venue=Number(document.getElementById("fundVenue")?.value||0);
 const race=Number(document.getElementById("fundRace")?.value||0);
 const rows=fundRows().filter(x=>x.ticket||x.amount);
 const total=rows.reduce((sum,x)=>sum+(Number(x.amount)||0),0);
 const venueName=(venueNames&&venueNames[venue])?venueNames[venue]:("競艇場コード"+venue);
 const validTicket=/^[1-6]-[1-6]-[1-6]$/;
 if(!date||venue<1||venue>24||race<1||race>12){if(status)status.textContent="日付・競艇場・レース番号を確認してください。";return;}
 if(!rows.length||rows.some(x=>!validTicket.test(String(x.ticket||""))||!Number.isFinite(Number(x.amount))||Number(x.amount)<100||Number(x.amount)%100!==0)){
  if(status)status.textContent="買い目形式または金額が未入力・不正です。各点100円単位で入力してください。";return;
 }
 const body=rows.map(x=>x.ticket+" "+String(Number(x.amount))).join("\n");
 try{
  if(navigator.clipboard&&window.isSecureContext)await navigator.clipboard.writeText(body);
  else{
   const area=document.createElement("textarea");area.value=body;area.setAttribute("readonly","");
   area.style.position="fixed";area.style.opacity="0";document.body.appendChild(area);area.select();
   const ok=document.execCommand("copy");area.remove();if(!ok)throw new Error("コピーに失敗しました");
  }
  if(status)status.textContent="コピー完了："+rows.length+"点／合計 "+total.toLocaleString("ja-JP")+"円。テレボートアプリに切り替えて入力内容を確認してください。";
 }catch(error){if(status)status.textContent="コピーできませんでした："+(error?.message||String(error))+"。Safariの共有メニューまたは手動コピーをお試しください。";}
}


async function loadDataConfidence(){
 const node=document.getElementById('dataConfidenceStatus');if(!node)return;
 node.textContent='DB・Apify・BOATERS・開催場の状態を確認しています…';
 try{
  const [hr,a]=await Promise.all([fetch('/api/diagnostics/data-confidence',{cache:'no-store'}),getAutoPredictionStatusData()]);
  const d=await hr.json();if(!hr.ok)throw Error(d.detail||'診断APIエラー');
  const db=d.database||{},t=d.apify_today||{},b=d.apify_backfill||{},w=d.boaters_ai||{},cov=a.daily_data_coverage||{},inv=Array.isArray(a.venue_inventory)?a.venue_inventory:[],progressRows=Array.isArray(a.venue_progress)?a.venue_progress:[],progressMap=new Map(progressRows.map(x=>[Number(x.venue),x]));
  const warnings=[...(d.warnings||[])];
  if(Number(b.remaining||0)>0)warnings.push('過去オッズ補完が未完了：残り '+b.remaining+' レース');
  if(Number(b.failed||0)>0)warnings.push('過去オッズ取得失敗：'+b.failed+' 件');
  if(Number(t.failed||0)>0)warnings.push('当日Apify取得失敗：'+t.failed+' 件');
  if(Number(w.checked||0)>0&&Number(w.saved||0)===0)warnings.push('BOATERS AIは取得試行がありますが保存成功は0件です');
  if(cov.error)warnings.push('予想・結果・オッズ監査エラー：'+cov.error);
  const esc=x=>String(x??'—').replace(/[&<>"']/g,z=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[z]));
  const m=(l,v,sub)=>'<div class="confidence-metric"><small>'+esc(l)+'</small><strong>'+esc(v)+'</strong><span>'+esc(sub||'')+'</span></div>';
  const hit=Number(a.daily_database_counts?.rideside_hits||0),n=Number(a.daily_database_counts?.evaluated||0);
  const metrics=[
   m('履歴DB',db.enabled?'接続中':'未接続',(db.backend||'不明')+' / '+(db.persistence||'保存先不明')),
   m('本日開催場の巡回',progressRows.length+' / '+inv.length+'場','全国24場中 '+inv.length+'場に開催情報あり・'+(a.running?'自動巡回中':'最終巡回')),
   m('過去オッズ保存',String(b.saved??0)+'件','残り '+String(b.remaining??'未集計')+' / 失敗 '+String(b.failed??0)),
   m('当日Apify',String(t.completed??0)+'件','状態 '+String(t.state||'不明')+' / 失敗 '+String(t.failed??0)),
   m('BOATERS AI',String(w.saved??0)+'件','取得試行 '+String(w.checked??0)+' / 待機 '+String(w.waiting??0)),
   m('RIDE SIDE照合',n?(hit/n*100).toFixed(1)+'%':'—',hit+' 的中 / '+n+' 照合済み')
  ].join('');
  const errors=[...(t.last_error?['当日Apify：'+t.last_error]:[]),...(b.last_error?['過去オッズ：'+b.last_error]:[]),...(w.last_error?['BOATERS AI：'+w.last_error]:[]),...(cov.error?['紐付け監査：'+cov.error]:[]),...(cov.odds_failures||[]).slice(0,5).map(x=>'場'+x.venue_code+' '+x.race_no+'R：'+(x.error||'取得失敗')+' ('+(x.odds_count||0)+'/120点)')];
  const venue=inv.length?'<div class="confidence-venues">'+inv.slice().sort((x,y)=>Number(x.venue)-Number(y.venue)).map(v=>{const p=progressMap.get(Number(v.venue));const checked=!!p;const state=v.status||'状態不明';return '<span class="confidence-venue '+(state==='終了'?'finished':state==='開催中'?'live':'')+' '+(checked?'scanned':'not-scanned')+'">'+esc(v.name||'場'+v.venue)+'<small>'+esc(state)+'</small><small class="confidence-scan">'+(checked?'✓ 巡回確認済':'… 巡回待ち')+'</small></span>';}).join('')+'</div><p class="confidence-muted">開催状況 '+inv.length+'場 ／ 巡回確認済 '+progressRows.length+'場 ／ 未確認 '+Math.max(0,inv.length-progressRows.length)+'場</p>':'<p>開催場一覧はまだ取得できていません。</p>';
  node.innerHTML='<div class="confidence-topline"><b>'+(warnings.length?'確認が必要な項目があります':'取得・保存状態を確認しました')+'</b><small>確認 '+esc(d.checked_at||'時刻不明')+'</small></div><div class="confidence-metrics">'+metrics+'</div><section class="confidence-sub"><b>本日、開催情報がある競艇場</b>'+venue+'</section><section class="confidence-sub"><b>未完了・注意事項</b>'+(warnings.length?'<ul class="confidence-warnings">'+warnings.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul>':'<p class="confidence-ok">現在、診断上の未完了警告はありません。</p>')+'</section><details class="confidence-sub"><summary>取得エラーの詳細（'+errors.length+'件）</summary>'+(errors.length?'<ul>'+errors.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul>':'<p>直近のエラー詳細はありません。</p>')+'</details><p class="confidence-footnote">'+esc(d.note||'個別レースの展示・ST・オッズの鮮度を保証するものではありません。')+'</p>';
 }catch(err){node.textContent='診断に失敗しました：'+(err.message||err);}
}
async function loadHeadConfidence(){
 const node=document.getElementById('headConfidenceStatus');if(!node)return;
 const startInput=document.getElementById('headConfidenceStart');
 const endInput=document.getElementById('headConfidenceEnd');
 const toLocalDate=d=>{const y=d.getFullYear(),m=String(d.getMonth()+1).padStart(2,'0'),day=String(d.getDate()).padStart(2,'0');return y+'-'+m+'-'+day;};
 if(startInput&&!startInput.value){const d=new Date();d.setDate(d.getDate()-90);startInput.value=toLocalDate(d);}
 if(endInput&&!endInput.value)endInput.value=toLocalDate(new Date());
 const start=startInput?.value;
 const end=endInput?.value;
 if(!start||!end){node.textContent='開始日と終了日を指定してください。';return;}
 node.textContent='保存済み予想と確定結果を照合しています…';
 try{
  const qs=new URLSearchParams({start_date:start.replaceAll('-',''),end_date:end.replaceAll('-','')});
  const response=await fetch('/api/history/head-confidence?'+qs.toString(),{cache:'no-store'});
  const data=await response.json();if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
  const fmt=v=>v==null?'—':v+'%';
  const lines=[
   '検証レース：'+(data.evaluated_races||0)+'件',
   '先頭の頭候補が1着：'+(data.top_head_hits||0)+'件（'+fmt(data.top_head_hit_rate)+'）',
   '選択した頭候補のいずれかが1着：'+(data.candidate_hits||0)+'件（'+fmt(data.candidate_hit_rate)+'）',
   '',
   '艇番別（選択されたときの1着率）'
  ];
  Object.entries(data.by_head||{}).forEach(([boat,item])=>lines.push(boat+'号艇：'+item.first_hits+'/'+item.selected+'件（'+fmt(item.first_hit_rate)+'）'));
  lines.push('',data.note||'');
  node.textContent=lines.join('\n');
 }catch(error){node.textContent='集計に失敗しました：'+(error.message||String(error));}
}

function updateFundCombinedOdds(){
 const node=document.getElementById("fundCombinedOdds");if(!node)return;
 // The countdown reaching zero does not prove that a complete closing snapshot was saved.
 // Only the API-confirmed closing/review phase may label the combined odds as closing odds.
 const phaseText=document.getElementById("fundOddsPhase")?.textContent||"";
 const closingTimeText=document.getElementById("fundClosingOddsAt")?.textContent||"";
 const hasSavedClosingSnapshot=/検証・収支確認/.test(phaseText)&&
   !/未取得|保存待ち/.test(closingTimeText)&&/締切時保存時刻：/.test(closingTimeText);
 const label=hasSavedClosingSnapshot?"締切時保存オッズ合成オッズ：":"最新オッズ合成オッズ：";
 const rows=fundRows().filter(row=>row.ticket);
 if(!rows.length){node.textContent=label+"買い目未登録";return}
 const valid=rows.filter(row=>Number.isFinite(Number(row.odds))&&Number(row.odds)>0);
 if(valid.length!==rows.length){node.textContent=label+"未確定（オッズ未取得 "+(rows.length-valid.length)+"点）";node.style.color="#b45309";return}
 const inverse=valid.reduce((sum,row)=>sum+1/Number(row.odds),0);
 const combined=inverse>0?1/inverse:null;
 node.textContent=label+(combined?combined.toFixed(2)+"倍":"計算できません");
 node.style.color=combined?"#16734b":"#b45309";
}
function updateFundTotals(){
 const rows=[...document.querySelectorAll("#fundRows .fund-row")],items=fundRows(),s=items.reduce((a,x)=>a+x.amount,0),p=Number(document.getElementById("fundPayout").value)||0;
 rows.forEach(row=>{
  const amount=Number(row.querySelector(".fund-amount").value)||0,raw=row.querySelector(".fund-odd").value,odd=raw===""?null:Number(raw),out=row.querySelector(".fund-return-estimate");
  out.textContent=odd!==null&&Number.isFinite(odd)&&odd>0?(amount*odd).toLocaleString("ja-JP",{maximumFractionDigits:0})+"円":"—";
 });
 document.getElementById("fundStakeTotal").textContent=s.toLocaleString()+"円";
 document.getElementById("fundNet").textContent=(p-s>=0?"+":"")+(p-s).toLocaleString()+"円";
 const summaryRows=items.filter(x=>x.ticket);
 const lossNode=document.getElementById("fundWorstLoss");
 if(lossNode)lossNode.textContent="全買い目不的中時の損失："+s.toLocaleString("ja-JP")+"円";
 const budgetNode=document.getElementById("fundBudgetRisk");
 const raceBudget=Number(document.getElementById("fundBudget")?.value||document.getElementById("settingRaceBudget")?.value||0);
 const overBudget=raceBudget>0&&s>raceBudget;
 if(budgetNode){budgetNode.textContent=raceBudget>0?"設定予算："+raceBudget.toLocaleString("ja-JP")+"円 ／ "+(overBudget?"予算超過："+(s-raceBudget).toLocaleString("ja-JP")+"円":"予算内"):"設定予算：未設定";}
 const valid=summaryRows.filter(x=>Number.isFinite(Number(x.odds))&&Number(x.odds)>0&&x.amount>0);
 const minNode=document.getElementById("fundReturnMin"),maxNode=document.getElementById("fundReturnMax"),gapNode=document.getElementById("fundReturnGap"),statusNode=document.getElementById("fundReturnStatus");
 if(minNode&&maxNode&&gapNode&&statusNode){
  if(!summaryRows.length||valid.length!==summaryRows.length){
   minNode.textContent="最低払戻見込み：未計算";
   maxNode.textContent="最高払戻見込み：未計算";
   gapNode.textContent="最低払戻との差額：未計算";
   statusNode.textContent=summaryRows.length?"オッズまたは購入金額が未入力の買い目があります。":"買い目と金額を入力してください。";
   statusNode.style.color="#b45309";
  }else{
   const returns=valid.map(x=>Math.floor(x.amount*Number(x.odds)));
   const minReturn=Math.min(...returns),maxReturn=Math.max(...returns),difference=minReturn-s;
   const blackHits=returns.filter(value=>value>s).length;
   const breakEvenHits=returns.filter(value=>value===s).length;
   const torigamiHits=returns.filter(value=>value>0&&value<s).length;
   minNode.textContent="最低払戻見込み："+minReturn.toLocaleString("ja-JP")+"円";
   maxNode.textContent="最高払戻見込み："+maxReturn.toLocaleString("ja-JP")+"円";
   gapNode.textContent="最低払戻と購入合計の差額："+(difference>=0?"+":"")+difference.toLocaleString("ja-JP")+"円";
   const outcomeSummary="黒字 "+blackHits+"点／損益ゼロ "+breakEvenHits+"点／トリガミ "+torigamiHits+"点";
   statusNode.textContent=overBudget?"設定した1レース予算を超えています。購入前に金額を見直してください。":difference>0?"入力オッズ上の全的中候補が黒字見込みです。"+outcomeSummary:difference===0?"最低払戻は購入合計と同額です。利益ゼロの可能性があります。"+outcomeSummary:"入力オッズ上、トリガミになる的中候補があります。"+outcomeSummary;
   statusNode.style.color=overBudget?"#b91c1c":difference>0?"#16734b":difference===0?"#b45309":"#b91c1c";
  }
 }
 updateFundCombinedOdds();
}

function formatFundOddsTime(value){
 if(!value)return '未取得';
 const date=new Date(value);
 return Number.isFinite(date.getTime())?date.toLocaleString('ja-JP',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}):'確認できません';
}
function setFundOddsTimes(data={},phase='unknown'){
 const sourceLabel=document.getElementById('fundOddsSourceLabel');
 if(sourceLabel){
  const isOfficial=String(data.source||'').startsWith('BOAT RACE公式サイト')||data.official_only===true;
  sourceLabel.textContent='取得元：'+(isOfficial?'BOAT RACE公式':data.source?'BOATERS／保存データ':'未確認')+'｜データ：'+(phase==='closing'||data.odds_status==='締切時'?'締切時オッズ':data.odds_phase==='live'||phase==='live'?'通常オッズ':'未確認');
 }

 const live=document.getElementById('fundLiveOddsAt');
 const closing=document.getElementById('fundClosingOddsAt');
 const current=document.getElementById('fundOddsPhase');
 const receivedAt=data.received_at||data.persistence_status?.received_at||data.live_fetched_at||data.live_captured_at;
 const closingAt=data.closing_fetched_at||data.closing_captured_at;
 const sourceAt=data.race_odds_at||data.live_fetched_at||data.fetched_at;
 if(live)live.textContent='KRESTIVA AI受信時刻：'+formatFundOddsTime(receivedAt);
 if(closing)closing.textContent='締切時保存時刻：'+(closingAt?formatFundOddsTime(closingAt):(phase==='live'?'締切前（保存待ち）':'未取得'));
 const source=document.getElementById('fundSourceUpdatedAt');
 if(source){
  const rawAge=data.source_age_seconds??data.age_seconds;
  const age=rawAge===null||rawAge===undefined?NaN:Number(rawAge);
  const ageLabel=Number.isFinite(age)&&age>=0?'（'+(age<60?age+'秒前':Math.floor(age/60)+'分'+(age%60)+'秒前')+'）':'';
  source.textContent=(data.race_odds_time_kind==='provider'?'BOATERS配信元更新時刻：':'BOATERS画面取得確認時刻：')+formatFundOddsTime(sourceAt)+ageLabel;
 }
 if(current){
  const review=phase==='closing'||data.freshness==='closing'||data.freshness==='historical'||data.historical===true;
  const rawAge=data.source_age_seconds??data.age_seconds;
  const age=rawAge===null||rawAge===undefined?NaN:Number(rawAge);
  const stale=!review&&(!Number.isFinite(age)||age>60);
  const expired=!review&&(!Number.isFinite(age)||age>180);
  current.textContent=review?'モード：締切後・検証専用（投票不可）':expired?'警告：最新オッズの有効性を確認できません':stale?'注意：オッズ取得から60秒以上経過':'モード：最新オッズ確認済み';
  current.style.fontWeight='700';
  current.style.color=review||stale?'#b45309':expired?'#b91c1c':phase==='live'?'#16734b':'var(--muted,#68758a)';
 }
}
function expectedTrifectaCount(scratchedBoats=[]){
 const scratched=new Set((Array.isArray(scratchedBoats)?scratchedBoats:[]).map(Number).filter(n=>Number.isInteger(n)&&n>=1&&n<=6));
 let count=0;
 for(let a=1;a<=6;a++)for(let b=1;b<=6;b++)for(let c=1;c<=6;c++)if(a!==b&&a!==c&&b!==c&&!scratched.has(a)&&!scratched.has(b)&&!scratched.has(c))count++;
 return count;
}
function normalizeFundTicket(value){
 const digits=String(value??'').normalize('NFKC').replace(/[^1-6]/g,'');
 return digits.length===3?digits.split('').join('-'):'';
}
function setFundOddsAutoStatus(message,kind='info'){
 const node=document.getElementById('fundOddsAutoStatus');
 if(!node)return;
 node.textContent=message;
 node.style.color=kind==='good'?'#16734b':kind==='warn'?'#b45309':'var(--muted,#68758a)';
}
async function checkFundOddsAccuracy(){
 const button=document.getElementById('fundOddsAccuracyButton');
 const output=document.getElementById('fundOddsAccuracyResult');
 const dateValue=document.getElementById('fundDate')?.value||'';
 const venue=Number(document.getElementById('fundVenue')?.value||0);
 const race=Number(document.getElementById('fundRace')?.value||0);
 if(!dateValue||venue<1||venue>24||race<1||race>12){
  if(output)output.textContent='日付・競艇場・レースを選択してください。';
  return;
 }
 const date=dateValue.replaceAll('-','');
 if(button){button.disabled=true;button.textContent='照合中…'}
 if(output)output.textContent='保存済み履歴と締切時オッズを照合しています…';
 try{
  const params=new URLSearchParams({race_date:date});
  for(let boat=1;boat<=6;boat++)params.append('heads',String(boat));
  const base='/api/odds/safari-import/'+encodeURIComponent(venue)+'/'+encodeURIComponent(race);
  const [historyResponse,closingResponse]=await Promise.all([
   fetch('/api/odds/history/'+encodeURIComponent(venue)+'/'+encodeURIComponent(race)+'?race_date='+encodeURIComponent(date),{cache:'no-store'}),
   fetch(base+'?'+params.toString(),{cache:'no-store'})
  ]);
  const history=await historyResponse.json();
  const closing=await closingResponse.json();
  if(!historyResponse.ok)throw new Error(history.detail||'取得履歴を読み込めません');
  if(!closingResponse.ok)throw new Error(closing.detail||'締切オッズを読み込めません');
  const finalOdds=closing.all_odds&&typeof closing.all_odds==='object'?closing.all_odds:(closing.odds||{});
  const expected=expectedTrifectaCount(closing.scratched_boats||[]);
  if(closing.odds_phase!=='closing'||Object.keys(finalOdds).length!==expected){
   throw new Error('完全な締切時オッズがありません。現在の保存状態：'+(closing.odds_phase||'不明')+'／'+Object.keys(finalOdds).length+'/'+expected+'点。締切後の保存データが必要です。');
  }
  const phases=history.torigami_snapshots||{};
  const candidates=[
   {label:'締切10分前',target:phases.t10},
   {label:'締切5分前',target:phases.t5}
  ];
  const reports=[];
  candidates.forEach(item=>{
   const snap=item.target;
   if(!snap||!snap.odds){reports.push(item.label+'：保存データなし');return;}
   const common=Object.keys(snap.odds).filter(ticket=>Number.isFinite(Number(finalOdds[ticket]))&&Number(finalOdds[ticket])>0&&Number(snap.odds[ticket])>0);
   if(!common.length){reports.push(item.label+'：締切時と共通する買い目なし');return;}
   const errors=common.map(ticket=>Math.abs(Number(snap.odds[ticket])-Number(finalOdds[ticket]))/Number(finalOdds[ticket])*100);
   const mae=errors.reduce((a,b)=>a+b,0)/errors.length;
   const within10=errors.filter(value=>value<=10).length/errors.length*100;
   reports.push(item.label+'｜'+(snap.source||'取得元不明')+'\n比較 '+common.length+'点／平均絶対誤差 '+mae.toFixed(1)+'%／誤差10%以内 '+within10.toFixed(1)+'%\n取得 '+(snap.captured_at||'時刻不明'));
  });
  const finalSource=closing.source||'取得元不明';
  const finalAt=closing.closing_fetched_at||closing.fetched_at||'時刻不明';
  output.textContent='【締切時データ】'+finalSource+'／'+finalAt+'／'+Object.keys(finalOdds).length+'点\n'+reports.join('\n\n')+'\n\n※同一レース・同一組番の保存値を締切時スナップショットと比較した実測値です。平均絶対誤差が小さいほど締切値に近い結果です。締切時データが完全でない場合は比較しません。';
 }catch(error){
  if(output)output.textContent='照合できません：'+(error?.message||String(error));
 }finally{
  if(button){button.disabled=false;button.textContent='締切オッズと取得精度を照合'}
 }
}
let fundOddsChangeRaceKey='';
function showFundOddsChanges(changes,phase,sourceTime){
 const panel=document.getElementById('fundOddsChangePanel');
 if(!panel)return;
 if(!changes.length){
  panel.textContent='オッズ変更履歴：前回取得から変更なし（'+phase+'）。'+(sourceTime?'取得 '+sourceTime:'');
  panel.style.whiteSpace='normal';
  return;
 }
 const lines=changes.slice(0,20).map(item=>{
  const delta=item.previous>0?(item.current-item.previous)/item.previous*100:null;
  const deltaText=delta===null?'':('（'+(delta>0?'+':'')+delta.toFixed(1)+'%）');
  return item.ticket+'：'+item.previous.toFixed(1)+'倍 → '+item.current.toFixed(1)+'倍 '+deltaText;
 });
 panel.textContent='【'+phase+'で変化した買い目 '+changes.length+'点】'+(sourceTime?' 取得 '+sourceTime:'')+'\n'+lines.join('\n')+(changes.length>20?'\nほか '+(changes.length-20)+'点':'');
 panel.style.whiteSpace='pre-line';
}
let fundSourceCompareRequestKey='';
let fundSourceCompareInProgress=false;
async function loadFundOddsSourceComparison(dateKey,venueValue,raceValue){
 const panel=document.getElementById('fundOddsSourceComparePanel');
 if(!panel||fundSourceCompareInProgress)return;
 const requestKey=dateKey+'-'+venueValue+'-'+raceValue;
 fundSourceCompareRequestKey=requestKey;
 fundSourceCompareInProgress=true;
 try{
  const url='/api/odds/source-comparison/'+encodeURIComponent(venueValue)+'/'+encodeURIComponent(raceValue)+'?race_date='+encodeURIComponent(dateKey);
  let data=null;
  // Safari import is acknowledged before its background DB write finishes.
  // Retry an empty comparison briefly so the just-saved history can appear.
  for(let attempt=0;attempt<4;attempt++){
   const response=await fetch(url,{cache:'no-store'});
   data=await response.json();
   if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
   if(fundSourceCompareRequestKey!==requestKey)return;
   const apifyCount=Number(data.sources?.Apify?.capture_count)||0;
   const boatersCount=Number(data.sources?.BOATERS?.capture_count)||0;
   if(apifyCount>0||boatersCount>0||attempt===3)break;
   await new Promise(resolve=>setTimeout(resolve,[700,1200,1800][attempt]));
  }
  if(fundSourceCompareRequestKey!==requestKey)return;
  const apify=data.sources?.Apify||{};
  const boaters=data.sources?.BOATERS||{};
  const fmt=item=>item?.captured_at?new Date(item.captured_at).toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit',second:'2-digit'}):'未取得';
  const detail=(name,item)=>{const shot=item?.first_complete;const phase=shot?.phase==='closing'?'締切時':'通常';const target=shot?.target_minutes?'・T-'+shot.target_minutes+'分目標':'';return name+'：'+fmt(shot)+'（完全'+(shot?.odds_count||0)+'/120点・'+phase+target+'・'+(item?.capture_count||0)+'件）';};
  let winner='両方の完全な保存データがそろうと先着を判定します。';
  if(data.first_complete_source&&data.first_capture_gap_seconds!==null){
   winner='先に完全保存：'+data.first_complete_source+'（もう一方より'+data.first_capture_gap_seconds+'秒早い）';
  }else if(data.first_complete_source){
   winner='現在の先着：'+data.first_complete_source+'。もう一方の完全データ待ちです。';
  }
  panel.textContent='【同一レース・取得速度比較】\n'+detail('Apify',apify.first_complete)+'\n'+detail('BOATERS',boaters.first_complete)+'\n'+winner+'\n'+(data.comparison_basis||'')+'\n※履歴に保存された取得時刻で比較。未取得データは推測しません。';
  panel.style.whiteSpace='pre-line';
 }catch(error){
  if(fundSourceCompareRequestKey===requestKey)panel.textContent='Apify／BOATERS速度比較：'+(error?.message||String(error));
 }finally{fundSourceCompareInProgress=false;}
}
let fundPersistenceStatusKey='';
let fundPersistencePollAttempts=0;
let fundPersistencePollTimer=null;
let fundPersistenceRequestKey='';
async function refreshFundBoatersHeartbeat(dateKey,venueValue,raceValue){
 const node=document.getElementById('fundSourceUpdatedAt');
 if(!node)return;
 try{
  const response=await fetch('/api/safari/connection-status/'+encodeURIComponent(venueValue)+'/'+encodeURIComponent(raceValue)+'?race_date='+encodeURIComponent(dateKey),{cache:'no-store'});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
  const item=data.status?.odds||{};
  node.textContent+='\\nSafari連携応答：'+formatFundOddsTime(item.last_seen_at)+(Number.isFinite(Number(item.age_seconds))?'（'+item.age_seconds+'秒前）':'')+(item.online?'・接続確認':'・応答なし');
  node.style.color=item.online?'#16734b':'#b45309';
 }catch(error){
  node.textContent+='\\nSafari連携応答：未確認（'+(error?.message||String(error))+'）';
  node.style.color='#b45309';
 }
}
async function refreshFundServerPersistenceStatus(dateKey,venueValue,raceValue){
 const node=document.getElementById('fundServerPersistenceStatus');
 if(!node)return;
 const key=dateKey+'-'+venueValue+'-'+raceValue;
 if(fundPersistenceRequestKey===key)return;
 fundPersistenceRequestKey=key;
 if(fundPersistenceStatusKey!==key){
  if(fundPersistencePollTimer){clearTimeout(fundPersistencePollTimer);fundPersistencePollTimer=null;}
  fundPersistenceStatusKey=key;
  fundPersistencePollAttempts=0;
  node.textContent='サーバー保存状態：確認中…';
 }
 try{
  const response=await fetch('/api/odds/safari-persistence-status/'+encodeURIComponent(venueValue)+'/'+encodeURIComponent(raceValue)+'?race_date='+encodeURIComponent(dateKey),{cache:'no-store'});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
  if(fundPersistenceStatusKey!==key)return;
  // Reflect source/phase from the authoritative DB snapshot, not from the
  // separate Safari-import receipt status.
  if(data.official_only===true&&String(data.source||'').startsWith('BOAT RACE公式サイト')){
   const savedClosing=data.phase==='closing'&&data.snapshot_saved===true&&data.history_saved===true;
   setFundOddsTimes({
    ...data,
    received_at:data.fetched_at||data.received_at,
    closing_fetched_at:data.closing_fetched_at||data.fetched_at,
    source:data.source,
    official_only:true,
    odds_status:savedClosing?'締切時':data.odds_status
   },savedClosing?'closing':'unknown');
  }
  const stamp=value=>value?new Date(value).toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit',second:'2-digit'}):'—';
  const labels={
   queued:'受付済み・サーバー保存待ち',
   saving:'受付済み・DB保存処理中',
   saved:'DB保存完了',
   failed:'DB保存失敗・要確認',
   not_received:'BOATERS受信記録なし'
  };
  const phase=data.phase==='closing'?'締切時オッズ':'通常オッズ';
  const count=Number(data.odds_count)||0;
  const detail=(data.snapshot_saved?'スナップショット保存済み':data.status==='saving'?'スナップショット保存中':data.status==='queued'?'スナップショット保存待ち':'スナップショット未保存')
   +'／履歴 '+(data.history_saved===true?'保存済み':data.history_saved===false?(data.status==='queued'||data.status==='saving'?'保存待ち':'未保存'):'状態不明')
   +'／'+count+'点／'+phase;
  const complete=data.status==='saved'&&data.snapshot_saved===true&&data.history_saved===true;
  node.textContent='サーバー保存状態：'+(labels[data.status]||'状態不明')+'（受付 '+stamp(data.received_at)+'）｜'+detail
   +(complete?'｜✓ DB・履歴とも保存完了':data.error?'｜'+data.error:'');
  node.style.color=complete?'#16734b':data.status==='failed'?'#b91c1c':(data.status==='queued'||data.status==='saving')?'#b45309':'#b91c1c';
  if((data.status==='queued'||data.status==='saving')&&fundPersistencePollAttempts<30){
   fundPersistencePollAttempts++;
   fundPersistencePollTimer=setTimeout(()=>{fundPersistencePollTimer=null;refreshFundServerPersistenceStatus(dateKey,venueValue,raceValue);},1000);
  }else{
   if(data.status==='queued'||data.status==='saving'){
    node.textContent+='｜保存確認が長引いています。少し待って再確認してください。';
    node.style.color='#b45309';
   }
   fundPersistencePollAttempts=0;
  }
 }catch(error){
  if(fundPersistenceStatusKey===key)node.textContent='サーバー保存状態：確認できません（'+(error?.message||String(error))+'）';
 }finally{
  if(fundPersistenceRequestKey===key)fundPersistenceRequestKey='';
 }
}
async function refreshFundOdds(){
 if(fundOddsFetchInProgress)return false;
 if(fundOddsRetryCount>=3)fundOddsRetryCount=0;
 const dateValue=document.getElementById('fundDate')?.value||'';
 const venueValue=Number(document.getElementById('fundVenue')?.value||0);
 const raceValue=Number(document.getElementById('fundRace')?.value||0);
 if(dateValue&&venueValue>=1&&venueValue<=24&&raceValue>=1&&raceValue<=12){
  refreshFundServerPersistenceStatus(dateValue.replaceAll('-',''),venueValue,raceValue);
 }
 const rows=[...document.querySelectorAll('#fundRows .fund-row')];
 if(!dateValue||venueValue<1||venueValue>24||raceValue<1||raceValue>12){
   setFundOddsAutoStatus('自動更新待機中：日付・競艇場・レースを設定してください。');
   return false;
 }
 // Official market/source verification is tied to the selected race, not to
 // whether the user has entered tickets. Fetch it even with an empty ticket list.
 if(!rows.length){
   setFundOddsAutoStatus('買い目未登録：選択レースの公式オッズ取得元を確認中…');
 }
 const raceKey=dateValue.replaceAll('-','')+'-'+venueValue+'-'+raceValue;
 if(fundOddsChangeRaceKey!==raceKey){
  fundOddsChangeRaceKey=raceKey;
  const panel=document.getElementById('fundOddsChangePanel');
  if(panel)panel.textContent='オッズ変更履歴：このレースの前回取得値を待っています。';
 }
 const dateKey=dateValue.replaceAll('-','');
 refreshFundBoatersHeartbeat(dateKey,venueValue,raceValue);
 loadFundOddsSourceComparison(dateKey,venueValue,raceValue);
 const params=new URLSearchParams({race_date:dateKey});
 for(let boat=1;boat<=6;boat++)params.append('heads',String(boat));
 fundOddsFetchInProgress=true;
 setFundOddsAutoStatus(isFundRaceDeadlineReached()?'締切後の公式オッズを最終確認中…':'最新オッズを確認中…');
 try{
   // At/after the ticket deadline, explicitly request the official closing snapshot.
   // The Safari import endpoint is not a substitute for this official verification.
   if(isFundRaceDeadlineReached()){
     const officialCacheKey=raceKey;
     const officialCache=window.__krestivaOfficialOddsCache||(window.__krestivaOfficialOddsCache={});
     let official=officialCache[officialCacheKey]&&Date.now()-officialCache[officialCacheKey].savedAt<25000?officialCache[officialCacheKey].data:null;
     let officialOk=true;
     if(!official){
       setFundOddsAutoStatus('取得元：BOAT RACE公式｜締切時オッズを取得中…');
       const officialResponse=await fetch('/api/odds/official/'+encodeURIComponent(venueValue)+'/'+encodeURIComponent(raceValue)+'?race_date='+encodeURIComponent(dateKey),{cache:'no-store'});
       official=await officialResponse.json();
       officialOk=officialResponse.ok;
       // The pre-fetch status check can only see the previous DB state.
       // Re-read persistence after the official endpoint has completed its save attempt.
       refreshFundServerPersistenceStatus(dateKey,venueValue,raceValue);
       if(officialOk)officialCache[officialCacheKey]={savedAt:Date.now(),data:official};
     }
     if(!officialOk)throw new Error(official.detail||'公式オッズ取得に失敗しました');
     const persistence=official.snapshot_persistence||{};
     const officialOdds=official.all_odds&&typeof official.all_odds==='object'?official.all_odds:{};
     const validClosing={};
     Object.entries(officialOdds).forEach(([rawTicket,value])=>{
       const ticket=normalizeFundTicket(rawTicket);
       if(/^([1-6])-([1-6])-([1-6])$/.test(ticket)&&new Set(ticket.split('-')).size===3&&Number.isFinite(Number(value))&&Number(value)>0)validClosing[ticket]=Number(value);
     });
     const expectedClosing=expectedTrifectaCount(official.scratched_boats);
     const completeClosing=official.odds_status==='締切時'&&Object.keys(validClosing).length===expectedClosing&&
       persistence.snapshot_saved===true&&persistence.history_saved===true;
     if(!completeClosing){
       setFundOddsTimes({...official,received_at:official.fetched_at,race_odds_at:official.fetched_at},'unknown');
       const reason=persistence.reason||('公式締切時表示・全点照合・DB/履歴保存の条件未達（'+Object.keys(validClosing).length+'/'+expectedClosing+'点）');
       setFundOddsAutoStatus('取得元：BOAT RACE公式｜締切時オッズの確定待ち｜'+reason+'。30秒後に自動再確認します。通常オッズを締切時オッズとして扱っていません。','warn');
       fundOddsRetryCount=0;
       return false;
     }
     const rowsNow=[...document.querySelectorAll('#fundRows .fund-row')];
     const missing=[];
     rowsNow.forEach(row=>{
       const ticket=normalizeFundTicket(row.querySelector('.fund-ticket')?.value);
       const input=row.querySelector('.fund-odd');
       if(!ticket||!input)return;
       if(Object.prototype.hasOwnProperty.call(validClosing,ticket))input.value=String(validClosing[ticket]);
       else missing.push(ticket);
     });
     const captured=official.fetched_at||persistence.saved_at||new Date().toISOString();
     setFundOddsTimes({...official,received_at:captured,closing_fetched_at:captured,race_odds_at:captured,source_age_seconds:0},'closing');
     const currentRows=fundRows().filter(x=>x.ticket);
     const allCurrent=currentRows.length>0&&currentRows.every(x=>Number.isFinite(Number(x.odds))&&Number(x.odds)>0);
     const combinedNode=document.getElementById('fundOdds');
     if(combinedNode)combinedNode.value=allCurrent?(1/currentRows.reduce((sum,x)=>sum+1/Number(x.odds),0)).toFixed(2):'';
     updateFundTotals();
     setFundOddsAutoStatus('公式締切時オッズ保存・履歴確認済み：'+Object.keys(validClosing).length+'/'+expectedClosing+'点｜検証専用（投票不可）'+(missing.length?'｜買い目未取得 '+missing.join('、'):'')+'｜購入金額は変更していません。',missing.length?'warn':'good');
     stopRaceOddsAutoRefresh('公式締切時オッズをDB・履歴で確認しました。自動取得を停止しました。');
     return true;
   }
   const response=await fetch('/api/odds/safari-import/'+encodeURIComponent(venueValue)+'/'+encodeURIComponent(raceValue)+'?'+params.toString(),{cache:'no-store'});
   const data=await response.json();
   // Safari userscript may have POSTed the 120-point snapshot immediately before this read.
   // Poll persistence again after the import/read request so queued/saving states are observed.
   refreshFundServerPersistenceStatus(dateKey,venueValue,raceValue);
   const odds=data.all_odds&&typeof data.all_odds==='object'?data.all_odds:(data.odds&&typeof data.odds==='object'?data.odds:{});
   const valid={};
   Object.entries(odds).forEach(([rawTicket,value])=>{
    const ticket=normalizeFundTicket(rawTicket);
    if(/^([1-6])-([1-6])-([1-6])$/.test(ticket)&&new Set(ticket.split('-')).size===3&&Number.isFinite(Number(value))&&Number(value)>0){
     valid[ticket]=Number(value);
    }
   });
   const count=Object.keys(valid).length;
   const expectedCount=expectedTrifectaCount(data.scratched_boats);
   const coverage=expectedCount?Math.round(count/expectedCount*100):0;
   const closing=data.odds_phase==='closing'||data.freshness==='closing';
   let historical=data.historical===true||data.freshness==='historical';
   const age=Number(data.age_seconds);
   const usableClosing=closing&&Boolean(data.available)&&count===expectedCount;
   const fresh=!closing&&Boolean(data.available)&&data.freshness==='fresh'&&count===expectedCount&&Number.isFinite(age)&&age>=0&&age<=180;
   // Finished races may only have a stored closing snapshot. It is valid for
   // review/settlement display, never as a live betting quote.
   if(!response.ok||(!fresh&&!usableClosing)){
     // Same-day races are not "historical" by date. Confirm completion from
     // the published result endpoint before switching them to review mode.
     let completedToday=false;
     if(!closing&&!historical&&dateKey===new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Tokyo'}).replaceAll('-','')){
       try{
         const resultResponse=await fetch('/api/result/'+encodeURIComponent(dateKey)+'/'+encodeURIComponent(venueValue)+'/'+encodeURIComponent(raceValue),{cache:'no-store'});
         if(resultResponse.ok){
           const resultData=await resultResponse.json();
           const payouts=resultData?.payouts||{};
           completedToday=Boolean(resultData?.actual_order||resultData?.actualOrder||resultData?.trifecta||payouts?.trifecta||payouts?.['3連単']||payouts?.sanrentan);
         }
       }catch(_){}
     }
     historical=historical||completedToday;
     currentOddsFresh=false;
     setFundOddsTimes({...data,historical},closing?'closing':historical?'historical':'unknown');
     // Never erase odds that were explicitly imported into the memo/fund rows.
     // A stale or unavailable feed means "not verified for betting", not "no odds".
     const currentCombined=document.getElementById('fundOdds');
     const retained=fundRows().filter(x=>x.ticket&&Number.isFinite(Number(x.odds))&&Number(x.odds)>0);
     if(currentCombined&&retained.length===fundRows().filter(x=>x.ticket).length&&retained.length){
       currentCombined.value=(1/retained.reduce((sum,x)=>sum+1/Number(x.odds),0)).toFixed(2);
     }
     updateFundTotals();
     setFundOddsAutoStatus((closing||historical)
       ?(completedToday?'終了済みレース：公開結果を確認しました。検証・収支確認モードです。':'終了・過去レースの検証モード：締切時オッズの保存データは'+(closing?'確認できません':'未取得です')+'。')+'買い目に保存済みのオッズと金額は保持しています。取得状況 '+count+'/'+expectedCount+'点（'+coverage+'%）。投票には使用できません。'
       :'最新オッズ確認不可：買い目に保存済みのオッズは保持しています（検証用）。取得状況 '+count+'/'+expectedCount+'点（'+coverage+'%）。投票前はBOATERSの有効オッズを再取得してください。','warn');
     if(closing||isFundRaceDeadlineReached())stopRaceOddsAutoRefresh(closing?'締切時オッズの配信を確認しました。自動取得・再取得を停止しました。':'締切時刻に到達したため、自動取得を停止しました。');
     if(count<expectedCount&&!closing&&!isFundRaceDeadlineReached())scheduleFundOddsRetry(count+'/'+expectedCount+'点取得');
     else fundOddsRetryCount=0;
     return false;
   }
   if(usableClosing){
     currentOddsFresh=false;
     setFundOddsTimes(data,'closing');
     let missing=[];
     const changedRows=[];
     rows.forEach(row=>{
       const ticket=normalizeFundTicket(row.querySelector('.fund-ticket')?.value);
       const input=row.querySelector('.fund-odd');
       if(!ticket||!input)return;
       if(Object.prototype.hasOwnProperty.call(valid,ticket)){
         const next=Number(valid[ticket]);
         const previous=Number(input.value);
         if(Number.isFinite(previous)&&previous>0&&previous!==next)changedRows.push({ticket,previous,current:next});
         input.value=String(next);
       }else missing.push(ticket);
     });
     showFundOddsChanges(changedRows,'締切時オッズ',data.fetched_at||data.closing_fetched_at||'');
     const current=fundRows().filter(x=>x.ticket);
     const complete=current.length>0&&current.every(x=>Number.isFinite(Number(x.odds))&&Number(x.odds)>0);
     const combined=document.getElementById('fundOdds');
     if(combined)combined.value=complete?(1/current.reduce((sum,x)=>sum+1/Number(x.odds),0)).toFixed(2):'';
     updateFundTotals();
     setFundOddsAutoStatus('締切時オッズ反映済み：'+count+'/'+expectedCount+'点｜検証・収支確認用（投票用の最新オッズではありません）'+(missing.length?'｜未取得 '+missing.join('、'):'')+'｜購入金額は変更していません。',missing.length?'warn':'good');
     fundOddsRetryCount=0;
     stopRaceOddsAutoRefresh('締切時オッズを確認しました。以後の自動取得・再取得を停止しました。');
     return true;
   }
   currentOddsFresh=true;
   setFundOddsTimes(data,closing?'closing':'live');
   let changed=0,missing=[];
   const changedRows=[];
   rows.forEach(row=>{
     const ticket=normalizeFundTicket(row.querySelector('.fund-ticket')?.value);
     const input=row.querySelector('.fund-odd');
     if(!ticket||!input)return;
     if(Object.prototype.hasOwnProperty.call(valid,ticket)){
       const next=Number(valid[ticket]);
       const previous=Number(input.value);
       if(Number.isFinite(previous)&&previous>0&&previous!==next){
         changed++;
         changedRows.push({ticket,previous,current:next});
       }
       input.value=String(next);
     }else missing.push(ticket);
   });
   // Recalculate the combined odds only when every entered ticket has a valid quote.
   const current=fundRows().filter(x=>x.ticket);
   const complete=current.length>0&&current.every(x=>Number.isFinite(Number(x.odds))&&Number(x.odds)>0);
   const combined=document.getElementById('fundOdds');
   if(combined)combined.value=complete?(1/current.reduce((sum,x)=>sum+1/Number(x.odds),0)).toFixed(2):'';
   updateFundTotals();
   const autoReallocated=!closing?runAutoFundTorigami():false;
   const label=closing?'締切時オッズ':'最新オッズ';
   showFundOddsChanges(changedRows,label,data.fetched_at||data.closing_fetched_at||'');
   setFundOddsAutoStatus(label+'反映済み：'+count+'/'+expectedCount+'点（'+coverage+'%）｜買い目 '+(current.length-missing.length)+'/'+current.length+'点更新'+(missing.length?'｜未取得 '+missing.join('、'):'')+(autoReallocated?'｜予算 '+Math.floor((Number(document.getElementById('fundBudget')?.value)||0)/100)*100+'円で自動再配分済み':'｜購入金額は変更していません。'),missing.length?'warn':'good');
   if(count<expectedCount&&!isFundRaceDeadlineReached())scheduleFundOddsRetry(count+'/'+expectedCount+'点取得');else {fundOddsRetryCount=0;if(isFundRaceDeadlineReached()&&fundOddsRetryTimer){clearTimeout(fundOddsRetryTimer);fundOddsRetryTimer=null;}}
   return true;
 }catch(error){
   setFundOddsAutoStatus('オッズ自動更新に失敗：'+(error?.message||String(error))+'。既存値は変更していません。','warn');
   scheduleFundOddsRetry(error?.message||String(error));
   return false;
 }finally{
   fundOddsFetchInProgress=false;
 }
}

async function applyImportedSettlements(date, settlements){
 const list=readFund();let updated=0,totalPayout=0;
 // API uses YYYYMMDD while the browser ledger stores YYYY-MM-DD.
 const ledgerDate=String(date||'').replace(/^(\d{4})(\d{2})(\d{2})$/, '$1-$2-$3');
 const byKey=new Map((settlements||[]).map(x=>[ledgerDate+'-'+Number(x.venue_code)+'-'+Number(x.race_no),x]));
 list.forEach(entry=>{
   if(entry.date!==ledgerDate)return;
   const result=byKey.get(entry.key);
   if(!result||!Array.isArray(result.actual_order)||result.actual_order.length<3||!result.trifecta)return;
   const winning=result.trifecta.combination;
   const dividend=Number(result.trifecta.payout_per_100);
   if(!/^([1-6])-([1-6])-([1-6])$/.test(winning)||!Number.isFinite(dividend)||dividend<0)return;
   const actual= result.actual_order.slice(0,3).join('-');
   if(actual!==winning)return;
   const tickets=Array.isArray(entry.tickets)?entry.tickets:[];
   // Settle only when every saved line is one exact trifecta combination.
   // Grouped shorthand is deliberately left pending because its stake semantics
   // cannot be expanded safely without knowing whether the amount is per line.
   const exactTickets=tickets.length>0&&tickets.every(ticket=>/^([1-6])-([1-6])-([1-6])$/.test(String(ticket.ticket||'').replace(/\s/g,'')));
   if(!exactTickets)return;
   let payout=0;
   tickets.forEach(ticket=>{
     const text=String(ticket.ticket||'').replace(/\s/g,'');
     if(text===winning){
       const amount=Math.max(0,Number(ticket.amount)||0);
       payout+=Math.floor(amount*dividend/100);
     }
   });
   // A published result with no matching exact ticket is a confirmed loss (0 yen).
   entry.payout=payout;
   entry.settled=true;
   entry.settlementSource='published-trifecta-result';
   entry.settledAt=new Date().toISOString();
   entry.actualOrder=result.actual_order;
   entry.winningCombination=winning;
   entry.trifectaPayoutPer100=dividend;
   entry.resultPopularity=result.trifecta.popularity??result.trifecta.popularity_rank??null;
   entry.settlementSource='published-trifecta-result';
   updated++;totalPayout+=payout;
 });
 localStorage.setItem('boatAiFundRaces',JSON.stringify(list));
 // Keep the secondary ledger aligned with the finance tab's canonical race records.
 const ledger=readLocalBets();
 list.filter(x=>x.date===ledgerDate&&x.settlementSource==='published-trifecta-result').forEach(x=>{
   const row={key:x.key,date:x.date,venue:x.venue,venueName:x.venueName||venueNames[x.venue],race:x.race,odds:x.odds,stake:x.stake,payout:x.payout,settled:true,note:'結果データで自動精算'};
   const i=ledger.findIndex(y=>y.key===x.key);if(i>=0)ledger[i]=row;else ledger.push(row);
 });
 localStorage.setItem(LOCAL_BET_KEY,JSON.stringify(ledger));
 // The server-side importer already settles matching pending records in
 // fund_records within the same bulk transaction. Do not POST each settled
 // race again from the browser; that caused one sequential network round-trip
 // per race and made the all-venue operation unnecessarily slow.
 return {updated,payout:totalPayout};
}
function readFund(){try{const rows=JSON.parse(localStorage.getItem("boatAiFundRaces")||"[]");let changed=false;rows.forEach(x=>{if(x.key==="2026-12-09-19-6"&&Number(x.stake)===8000&&Number(x.payout||0)===0&&x.recordType!=="test"){x.recordType="test";changed=true}});if(changed)localStorage.setItem("boatAiFundRaces",JSON.stringify(rows));return rows}catch(e){return []}}
async function syncFundRecord(entry){
 const payload={date:entry.date,venue:entry.venue,race:entry.race,odds:entry.odds,stake:entry.stake,payout:entry.payout||0,
  heads:Array.isArray(entry.heads)?entry.heads:[],tickets:Array.isArray(entry.tickets)?entry.tickets:[],
  actualOrder:entry.actualOrder||null,settlementSource:entry.settlementSource||null,settled:Boolean(entry.settled||entry.settlementSource),recordType:entry.recordType==='test'?'test':'real'};
 const response=await fetch('/api/funds/records',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
 const data=await response.json();if(!response.ok)throw new Error(data.detail||'Supabase保存に失敗しました');return data;
}
async function saveFundRace(){
 const date=document.getElementById("fundDate").value,venue=Number(document.getElementById("fundVenue").value),race=Number(document.getElementById("fundRace").value),tickets=fundRows(),stake=tickets.reduce((a,x)=>a+x.amount,0),payout=Number(document.getElementById("fundPayout").value)||0,odds=Number(document.getElementById("fundOdds").value)||null;
 const ticketPattern=/^[1-6]-[1-6]-[1-6]$/;
 const ticketKeys=tickets.map(x=>String(x.ticket||"").replace(/\s/g,""));
 const invalidTickets=tickets.some((x,i)=>!ticketPattern.test(ticketKeys[i])||new Set(ticketKeys[i].split("-")).size!==3||!Number.isFinite(Number(x.amount))||x.amount<100||x.amount%100!==0||(x.odds!==null&&(!Number.isFinite(Number(x.odds))||Number(x.odds)<=0)));
 const duplicateTickets=new Set(ticketKeys).size!==ticketKeys.length;
 if(!date||venue<1||venue>24||race<1||race>12||!tickets.length||!stake||invalidTickets||duplicateTickets){
  alert("保存できません。開催日・競艇場・レース、重複のない三連単買い目、各点100円以上・100円単位の購入金額を確認してください。");return;
 }
 const key=date+"-"+venue+"-"+race,list=readFund();
 const prediction=lastRideSideFundData&&String(lastRideSideFundData.venue)===String(venue).padStart(2,'0')&&Number(lastRideSideFundData.race_no)===race?lastRideSideFundData:null;
 const settled=Boolean(document.getElementById("fundSettled")?.checked);
 const recordType=(fundVerificationMode||document.getElementById("fundTestRecord")?.checked)?'test':'real';
 const entry={key,date,venue,venueName:venueNames[venue],race,odds,stake,payout,tickets,heads:prediction?.heads||[],settled,recordType};
 const idx=list.findIndex(x=>x.key===key);if(idx>=0){if(!confirm("同じレースの記録を上書きしますか？"))return;list[idx]=entry}else list.push(entry);
 localStorage.setItem("boatAiFundRaces",JSON.stringify(list));
 try{await persistCurrentFundMemoToServer();}
 catch(error){const syncStatus=document.getElementById('fundStakeSignal');if(syncStatus)syncStatus.textContent='注意：買い目メモのサーバー同期に失敗しました。購入記録の保存は続行します。'+(error?.message||String(error));}
 if(document.getElementById("fundSettled"))document.getElementById("fundSettled").checked=false;
 if(document.getElementById("fundTestRecord"))document.getElementById("fundTestRecord").checked=false;
 const ledger=readLocalBets(),record={key,date,venue,venueName:venueNames[venue],race,odds,stake,payout,settled,recordType,note:fundVerificationMode?"締切時オッズによる検証記録":(recordType==='test'?"テスト記録":"資金配分タブから保存")};
 const li=ledger.findIndex(x=>x.key===key);if(li>=0)ledger[li]=record;else ledger.push(record);
 localStorage.setItem(LOCAL_BET_KEY,JSON.stringify(ledger));renderFundDaily();renderLocalBetSummary();
 try{await syncFundRecord(entry);await loadFundPerformance();alert("端末とSupabaseに購入記録を保存しました。")}
 catch(error){alert("端末には保存しましたが、Supabase同期に失敗しました："+error.message+"。通信復旧後にもう一度保存してください。")}
}
function syncAllocationSummaryDate(source='daily'){
 const daily=document.getElementById('fundSummaryDate');
 const filter=document.getElementById('allocationDateFilter');
 if(!daily||!filter)return;
 if(source==='allocation')daily.value=filter.value||localDateString();
 else filter.value=daily.value||localDateString();
 allocationSettlementShown=20;
 renderFundDaily();
 renderAllocationSettlementRows();
 refreshVirtual5000Summary();
}
function resetAllocationSummaryDate(){
 const date=localDateString();
 const daily=document.getElementById('fundSummaryDate');
 const filter=document.getElementById('allocationDateFilter');
 if(daily)daily.value=date;
 if(filter)filter.value=date;
 allocationSettlementShown=20;
 renderFundDaily();
 renderAllocationSettlementRows();
 refreshVirtual5000Summary();
}
async function refreshVirtual5000Summary(){
 const box=document.getElementById('virtual5000Summary');
 const rowsBox=document.getElementById('virtual5000VenueRows');
 const dateNode=document.getElementById('fundSummaryDate');
 if(!box||!dateNode)return;
 if(!dateNode.value)dateNode.value=localDateString();
 box.textContent='仮想配分の集計を取得中…';
 try{
  const controller=new AbortController();
  const timeout=setTimeout(()=>controller.abort(),12000);
  let memoResponse,settlementResponse;
  try{
   [memoResponse,settlementResponse]=await Promise.all([
    fetch('/api/funds/memos?limit=5000',{cache:'no-store',signal:controller.signal}),
    fetch('/api/funds/allocation-settlements?limit=2000',{cache:'no-store',signal:controller.signal})
   ]);
  }finally{clearTimeout(timeout);}
  const [memoData,settlementData]=await Promise.all([
   memoResponse.json().catch(()=>({})),settlementResponse.json().catch(()=>({}))
  ]);
  if(!memoResponse.ok||memoData.enabled===false)throw new Error(memoData.error||('買い目メモ HTTP '+memoResponse.status));
  if(!settlementResponse.ok||settlementData.enabled===false)throw new Error(settlementData.error||('精算履歴 HTTP '+settlementResponse.status));
  const selectedDate=String(dateNode.value||localDateString()).replaceAll('-','');
  const memos=(memoData.memos||[]).filter(m=>String(m.date||'').replaceAll('-','')===selectedDate&&
   (m.tickets||[]).some(t=>String(t.source||'')==='auto-unified-18-fixed-5000'));
  const keyOf=m=>String(m.date||'').replaceAll('-','')+'-'+Number(m.venue)+'-'+Number(m.race);
  let settledByKey=new Map((settlementData.records||[]).map(r=>[keyOf(r),r]));
  const needsResult=memos.filter(m=>settledByKey.get(keyOf(m))?.settled!==true);
  if(needsResult.length){
   await Promise.all(needsResult.map(async m=>{
    try{
     await fetch('/api/funds/virtual-results/receive/'+selectedDate+'/'+Number(m.venue)+'/'+Number(m.race),{
      method:'POST',headers:{'Accept':'application/json'},cache:'no-store'
     });
    }catch(error){console.warn('VIRTUAL_RESULT_REFRESH_FAILED',m.venue,m.race,error);}
   }));
   const refreshed=await fetch('/api/funds/allocation-settlements?limit=2000',{cache:'no-store'});
   if(refreshed.ok){
    const latest=await refreshed.json().catch(()=>({}));
    if(Array.isArray(latest.records))settledByKey=new Map(latest.records.map(r=>[keyOf(r),r]));
   }
  }
  const rows=memos.map(m=>{
   const settlement=settledByKey.get(keyOf(m));
   return {...m,_settlement:settlement||null};
  });
  const settled=rows.filter(m=>m._settlement?.settled===true);
  const pending=rows.filter(m=>m._settlement?.settled!==true);
  const stake=rows.reduce((sum,m)=>sum+Number(m.totalStake??m.total_stake??0),0);
  const settledStake=settled.reduce((sum,m)=>sum+Number(m._settlement?.stake??m.totalStake??0),0);
  const pendingStake=pending.reduce((sum,m)=>sum+Number(m.totalStake??m.total_stake??0),0);
  const payout=settled.reduce((sum,m)=>sum+Number(m._settlement?.payout||0),0);
  const net=payout-settledStake;
  const hits=settled.filter(m=>m._settlement?.hit===true).length;
  const roi=settledStake>0?(payout/settledStake*100).toFixed(1)+'%':'—';
  const hitRate=settled.length?(hits/settled.length*100).toFixed(1)+'%':'—';
  const valid=rows.filter(m=>(m.tickets||[]).filter(t=>String(t.source||'')==='auto-unified-18-fixed-5000').length===18&&Number((m.totalStake??m.total_stake)??0)===5000).length;
  const pendingDetails=pending.map(m=>{ 
   const r=m._settlement||{};
   const state=Array.isArray(r.actual_order)&&r.actual_order.length>=3&&!r.payout_per_100?'3連単払戻未取得':'公式着順・払戻未取得';
   return '<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:8px 2px;border-top:1px solid #405a78"><strong>'+escHtml(venueNames[Number(m.venue)]||r.venue_name||('場コード'+m.venue))+' '+Number(m.race)+'R</strong><span>'+state+'</span><span>投資 '+Number(m.totalStake??m.total_stake??0).toLocaleString()+'円</span></div>';
  }).join('');
  box.innerHTML='<strong>対象日：'+escHtml(dateNode.value||'未選択')+'</strong>'+
   '<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px">'+
   [['仮想配分レース',rows.length+'レース'],['配分条件OK',valid+'レース'],['仮想投資合計',stake.toLocaleString()+'円'],['確定分投資',settledStake.toLocaleString()+'円'],['結果待ち投資',pendingStake.toLocaleString()+'円'],['結果確定',settled.length+'レース'],['結果待ち',pending.length+'レース'],['的中',hits+'レース'],['的中率',hitRate],['仮想払戻',payout.toLocaleString()+'円'],['仮想収支',(net>=0?'+':'')+net.toLocaleString()+'円'],['回収率',roi]].map(([k,v])=>'<div style="padding:9px;border:1px solid #405a78;border-radius:9px"><small style="display:block;color:#aebfd5">'+k+'</small><strong>'+v+'</strong></div>').join('')+'</div>'+
   '<p style="margin:8px 0 0;color:#aebfd5;font-size:12px">※結果待ちは不的中に含めません。公式結果で確定したレースのみ的中率・回収率を計算します。実購入記録とは別集計です。</p>'+
   (pending.length?'<div style="margin-top:12px;padding:10px;border:1px solid #b58b43;border-radius:9px;background:#332a19"><strong>結果待ちレース（'+pending.length+'R）</strong>'+pendingDetails+'</div>':'<p style="margin-top:10px;color:#8ed9ad">結果待ちレースはありません。</p>');
  const venues={};
  for(const m of rows){
   const key=String(m.venue);const v=venues[key]||(venues[key]={races:0,settled:0,hits:0,stake:0,settledStake:0,payout:0});
   const amount=Number(m.totalStake??m.total_stake??0);
   v.races++;v.stake+=amount;
   if(m._settlement?.settled===true){
    v.settled++;v.settledStake+=Number(m._settlement.stake??amount);
    v.payout+=Number(m._settlement.payout||0);if(m._settlement.hit===true)v.hits++;
   }
  }
  rowsBox.innerHTML=Object.entries(venues).sort((a,b)=>Number(a[0])-Number(b[0])).map(([code,v])=>{
   const name=venueNames[Number(code)]||('場コード'+code);
   const diff=v.payout-v.settledStake;
   return '<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:8px 2px;border-top:1px solid #304966"><strong>'+escHtml(name)+'</strong><span>'+v.races+'R／確定 '+v.settled+'R／的中 '+v.hits+'R</span><span>投資 '+v.stake.toLocaleString()+'円</span><strong>収支 '+(diff>=0?'+':'')+diff.toLocaleString()+'円</strong></div>';
  }).join('')||'<p class="muted">この日の自動仮想配分はまだありません。</p>';
 }catch(error){
  box.textContent='仮想配分の集計を取得できませんでした：'+(error?.name==='AbortError'?'通信が12秒でタイムアウトしました。更新ボタンでもう一度お試しください。':(error?.message||String(error)));
 }
}
function renderFundDaily(){
 const date=document.getElementById("fundSummaryDate").value,rows=readFund().filter(x=>x.date===date);
 const realRows=rows.filter(x=>x.recordType!=='test');
 const settled=realRows.filter(x=>x.settled!==false),pending=realRows.filter(x=>x.settled===false);
 const testCount=rows.filter(x=>x.recordType==='test').length;
 const s=settled.reduce((a,x)=>a+x.stake,0),p=settled.reduce((a,x)=>a+x.payout,0),net=p-s;
 const pendingStake=pending.reduce((a,x)=>a+x.stake,0);
 document.getElementById("fundDailySummary").textContent="実購入：確定 "+settled.length+"レース／購入 "+s.toLocaleString()+"円／実払戻 "+p.toLocaleString()+"円／収支 "+(net>=0?"+":"")+net.toLocaleString()+"円／回収率 "+(s?(p/s*100).toFixed(1)+"%":"—")+"｜結果待ち "+pending.length+"レース（"+pendingStake.toLocaleString()+"円）｜テスト記録 "+testCount+"件（集計外）";
 const details=rows.map(x=>{
  const name=venueNames[x.venue]||("場コード"+x.venue),isTest=x.recordType==='test',diff=Number(x.payout||0)-Number(x.stake||0);
  const state=x.settled===false?"結果待ち":(diff>=0?"+":"")+diff.toLocaleString()+"円";
  const tickets=Array.isArray(x.tickets)?x.tickets:[];
  const order=Array.isArray(x.actualOrder)&&x.actualOrder.length>=3?x.actualOrder.slice(0,3).join(' - '):'結果未取得';
  const officialDividend=Number(x.trifectaPayoutPer100||0);
  const hasResult=x.settlementSource==='published-trifecta-result';
  const dividendText=officialDividend>0?officialDividend.toLocaleString()+'円／100円':'未取得（再取得待ち）';
  const winning=String(x.winningCombination||order.replace(/\s/g,'')).replace(/\s/g,'');
  const hitTickets=tickets.filter(t=>String(t.ticket||'').replace(/\s/g,'')===winning);
  const hitStake=hitTickets.reduce((sum,t)=>sum+Math.max(0,Number(t.amount)||0),0);
  const hitPayout=hitTickets.reduce((sum,t)=>sum+(officialDividend>0?Math.floor(officialDividend*Math.max(0,Number(t.amount)||0)/100):0),0);
  const hitLabel=hasResult?(hitStake>0?'的中':'不的中'):'結果待ち';
  const hitColor=hitStake>0?'#15803d':'#b91c1c';
  const resultLine='<div style="display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:8px 12px;padding:10px 0;border-top:1px solid #e5e7eb"><span style="color:#64748b;font-size:.92em">確定着順</span><strong style="font-size:1.08em;white-space:nowrap">'+escHtml(order)+'</strong><span style="color:#64748b;font-size:.92em">3連単的中組番</span><strong style="white-space:nowrap">'+escHtml(winning)+'</strong><span style="color:#64748b;font-size:.92em">公式払戻（100円）</span><strong style="white-space:nowrap;color:#1d4ed8">'+(hasResult?dividendText:'未取得')+'</strong><span style="color:#64748b;font-size:.92em">購入判定</span><strong style="white-space:nowrap;color:'+hitColor+'">'+hitLabel+'</strong></div>';
  const hitDetail=hasResult
   ? '<div style="margin:8px 0;padding:12px;border:1px solid '+(hitStake>0?'#86c99e':'#f0b4b0')+';border-radius:10px;background:'+(hitStake>0?'#effaf2':'#fff5f4')+'"><strong style="display:block;margin-bottom:6px;color:'+hitColor+'">'+(hitStake>0?'的中買い目':'的中買い目なし')+'</strong>'+(hitStake>0?hitTickets.map(t=>'<div style="display:flex;justify-content:space-between;gap:8px;padding:4px 0"><span>'+escHtml(t.ticket||winning)+'</span><strong>'+Number(t.amount||0).toLocaleString()+'円購入</strong></div>').join(''):'<div>購入した買い目に確定組番はありません。</div>')+'<div style="display:flex;justify-content:space-between;gap:8px;border-top:1px solid #d7e5dc;margin-top:7px;padding-top:8px"><span>的中買い目の払戻</span><strong style="color:'+hitColor+'">'+(officialDividend>0?hitPayout.toLocaleString()+'円':'未取得')+'</strong></div></div>'
   : '<div class="muted" style="padding:8px 0">結果取得後に的中買い目と払戻を表示します。</div>';
  const actualPayoutLine='<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:10px 0;border-top:1px solid #e5e7eb"><span>実際の払戻額</span><strong>'+Number(x.payout||0).toLocaleString()+'円</strong><span>購入 '+Number(x.stake||0).toLocaleString()+'円</span><strong style="color:'+(diff>=0?'#15803d':'#b91c1c')+'">収支 '+(diff>=0?'+':'')+diff.toLocaleString()+'円</strong></div>';
  const sortedTickets=[...tickets].sort((a,b)=>{
   const amountDiff=(Number(b.amount)||0)-(Number(a.amount)||0);
   if(amountDiff)return amountDiff;
   const ao=Number(String(a.odds||'').replace(/[^0-9.]/g,'')),bo=Number(String(b.odds||'').replace(/[^0-9.]/g,''));
   if(Number.isFinite(ao)&&Number.isFinite(bo)&&ao!==bo)return ao-bo;
   if(Number.isFinite(ao)!==Number.isFinite(bo))return Number.isFinite(ao)?-1:1;
   return String(a.ticket||'').localeCompare(String(b.ticket||''),'ja');
  });
  const ticketHtml=tickets.length
   ? '<div style="display:grid;grid-template-columns:minmax(0,1fr) 76px 82px;gap:8px;padding:7px 8px;background:#eaf0f8;color:#344a65;border-radius:7px;font-size:12px;font-weight:850"><span>買い目</span><span style="text-align:right">購入額</span><span style="text-align:right">オッズ</span></div>'+sortedTickets.map(t=>{
    const isHit=hasResult&&String(t.ticket||'').replace(/\s/g,'')===winning;
    return '<div style="display:grid;grid-template-columns:minmax(0,1fr) 76px 82px;align-items:center;gap:8px;padding:9px 8px;border-top:1px solid #e5e7eb;'+(isHit?'background:#effaf2;font-weight:800;border-radius:6px;':'')+'"><span style="font-variant-numeric:tabular-nums">'+escHtml(t.ticket||"買い目不明")+(isHit?' ✓ 的中':'')+'</span><span style="text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums">'+Number(t.amount||0).toLocaleString()+'円</span><span style="text-align:right;white-space:nowrap;color:#285a98;font-variant-numeric:tabular-nums">'+(t.odds?escHtml(t.odds)+'倍':'—')+'</span></div>';
   }).join("")
   :'<p class="muted">保存された買い目明細はありません。</p>';
  return '<details style="margin:8px 0;padding:10px 12px;border:1px solid #dbe3f0;border-radius:10px"><summary style="cursor:pointer;font-weight:700">'+(isTest?'[テスト・集計外] ':'')+escHtml(name+" "+x.race+"R")+"｜購入 "+Number(x.stake||0).toLocaleString()+"円｜実払戻 "+Number(x.payout||0).toLocaleString()+"円｜"+escHtml(isTest?'テスト記録':state)+'</summary><div style="margin-top:8px">'+resultLine+hitDetail+actualPayoutLine+'<div style="font-weight:700;padding:6px 0">購入買い目・金額（的中は緑色）</div>'+ticketHtml+'</div></details>';
 }).join("");
 document.getElementById("fundDailyRows").innerHTML=details||'<p class="muted">この日の保存記録はありません。</p>';
}
document.getElementById("fundVenue").innerHTML=Object.keys(venueNames).map(k=>"<option value='"+k+"'>"+k.padStart(2,"0")+"｜"+venueNames[k]+"</option>").join("");document.getElementById("fundVenue").value="14";document.getElementById("fundDate").value=localDateString();
['venue','race','raceDate'].forEach(id=>document.getElementById(id)?.addEventListener('change',()=>{currentOddsFresh=false;fundVerificationMode=false;currentOddsCapturedAt=null;setOddsCapturedAt(null,'レース変更・未取得');const b=document.querySelector('#result button[data-fund-import]');if(b){b.disabled=true;b.textContent='最新オッズ未確認：資金配分はロック中'}}));document.getElementById("fundSummaryDate").value=localDateString();const allocationDate=document.getElementById("allocationDateFilter");if(allocationDate)allocationDate.value=localDateString();addFundRow();document.getElementById("fundPayout").oninput=updateFundTotals;document.getElementById("fundSummaryDate").onchange=()=>syncAllocationSummaryDate("daily");['fundDate','fundVenue','fundRace'].forEach(id=>document.getElementById(id)?.addEventListener('change',()=>{setFundOddsTimes({},'unknown');if(document.querySelector('[data-panel="funds"]:not([hidden])'))refreshFundOdds()}));renderFundDaily();refreshVirtual5000Summary();

async function saveLocalBet(){
  const date=document.getElementById('betDate').value,venue=Number(document.getElementById('betVenue').value),race=Number(document.getElementById('betRace').value),oddsRaw=document.getElementById('betOdds').value,stake=Number(document.getElementById('betStake').value),payout=Number(document.getElementById('betPayout').value);
  const odds=oddsRaw===''?null:Number(oddsRaw);
  if(!date||!Number.isInteger(venue)||venue<1||venue>24||!Number.isInteger(race)||race<1||race>12||!Number.isFinite(stake)||stake<=0||!Number.isFinite(payout)||payout<0||(odds!==null&&(!Number.isFinite(odds)||odds<=0))){alert('日付・場・レース・購入額・払戻額を正しく入力してください。');return;}
  const rows=readLocalBets(),key=date+'-'+venue+'-'+race;
  const venueName=venueNames[venue]||'競艇場不明';
  const entry={key,date,venue,venueName,race,odds,stake:Math.round(stake),payout:Math.round(payout),settled:true,note:document.getElementById('betNote').value.slice(0,120),updatedAt:new Date().toISOString()};
  const index=rows.findIndex(x=>x.key===key);
  if(index>=0){if(!confirm('同じレースの記録があります。今回の数値で上書きしますか？'))return;rows[index]=entry;}else rows.push(entry);
  try{
    localStorage.setItem(LOCAL_BET_KEY,JSON.stringify(rows));renderLocalBetSummary();
    try{await syncFundRecord(entry);await loadFundPerformance();alert('端末とSupabaseに購入・払戻記録を保存しました。');}
    catch(error){alert('端末には保存しましたが、Supabase同期に失敗しました：'+error.message);}
  }catch(e){alert('端末に保存できませんでした。Safariのサイトデータ容量・設定を確認してください。');}
}
function clearLocalBetForm(){
  ['betOdds','betStake','betPayout','betNote'].forEach(id=>document.getElementById(id).value='');
}
function exportLocalBets(){
  const rows=readLocalBets();if(!rows.length){alert('出力する記録がありません。');return;}
  const csv=[['日付','場コード','競艇場名','レース','合成オッズ','購入総額','払戻総額','精算状態','収支','回収率','メモ'],...rows.map(x=>[x.date,x.venue,x.venueName||venueNames[x.venue]||'競艇場不明',x.race,x.odds??'',x.stake,x.payout,x.settled===false?'結果待ち':'確定',x.settled===false?'':x.payout-x.stake,x.settled===false?'':x.stake?(x.payout/x.stake*100).toFixed(1):'',x.note||''])].map(row=>row.map(v=>'"'+String(v).replace(/"/g,'""')+'"').join(',')).join('\r\n');
  const blob=new Blob(['\uFEFF'+csv],{type:'text/csv;charset=utf-8'}),url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='boat-ai-bet-ledger.csv';a.click();URL.revokeObjectURL(url);
}
document.getElementById('betDate').value=localDateString();
renderLocalBetSummary();

async function loadFundPerformance(){
 const target=document.getElementById('fundPerformanceStatus');if(!target)return;
 target.textContent='購入実績を集計中…';
 try{
  const response=await fetch('/api/funds/performance',{cache:'no-store'}),data=await response.json();
  if(!response.ok)throw new Error(data.detail||'取得に失敗しました');
  const yen=n=>Number(n||0).toLocaleString()+'円';
  const signed=n=>(Number(n)>=0?'+':'')+yen(n);
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const records=readFund().slice().sort((a,b)=>String(b.date).localeCompare(String(a.date))||Number(b.venue)-Number(a.venue)||Number(b.race)-Number(a.race));
  const cards=records.map(x=>{
   const isTest=x.recordType==='test';
   const name=x.venueName||venueNames[x.venue]||('場'+x.venue),tickets=Array.isArray(x.tickets)?x.tickets:[];
   const winning=String(x.winningCombination||'').replace(/\s/g,'');
   const order=Array.isArray(x.actualOrder)&&x.actualOrder.length>=3?x.actualOrder.slice(0,3).join('-'):'結果未取得';
   const hit=tickets.filter(t=>String(t.ticket||'').replace(/\s/g,'')===winning);
   const payout=Number(x.payout||0),stake=Number(x.stake||0),net=payout-stake;
   const state=x.settled===false?'結果待ち':(winning?(hit.length?'的中':'不的中'):'結果確認中');
   const color=state==='的中'?'#16834a':state==='不的中'?'#b8322a':'#64748b';
   const date=String(x.date||'').replace(/^(\d{4})(\d{2})(\d{2})$/,'$1/$2/$3');
   const rows=tickets.map(t=>{
    const isHit=!!winning&&String(t.ticket||'').replace(/\s/g,'')===winning;
    return '<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px 8px;border-bottom:1px solid #e2e8f0;background:'+(isHit?'#ecfdf3':'#fff')+';color:'+(isHit?'#16834a':'#1e293b')+';font-weight:'+(isHit?'800':'400')+';border-radius:'+(isHit?'7px':'0')+'"><span>'+esc(t.ticket)+(isHit?' ✓ 的中':'')+'</span><span>'+yen(t.amount)+(isHit?'<small style="display:block;text-align:right;color:#16834a">払戻 '+yen(payout)+'</small>':'')+'</span></div>';
   }).join('');
   return '<article style="border:1px solid #dbe3ef;border-radius:14px;padding:14px;margin:12px 0;background:#fff;color:#1e293b!important"><div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;color:#1e293b"><strong style="color:#1e293b!important">'+(isTest?'[テスト・集計外] ':'')+esc(date)+' '+esc(name)+' '+esc(x.race)+'R</strong><span style="font-weight:700;color:'+color+'">'+(isTest?'テスト記録':state)+'</span></div><div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin:12px 0"><div style="background:#f1f5f9;border-radius:9px;padding:9px"><small>確定着順</small><div style="font-size:19px;font-weight:700">'+esc(order)+'</div></div><div style="background:#f1f5f9;border-radius:9px;padding:9px"><small>購入／払戻</small><div style="font-weight:700">'+yen(stake)+'／'+yen(payout)+'</div></div></div><div style="font-weight:700;color:'+(net>=0?'#16834a':'#b8322a')+';margin:8px 0">実払戻 '+yen(payout)+'　｜　収支 '+signed(net)+'</div>'+(winning?'<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;background:#f1f5f9;border-radius:8px;padding:10px;margin:8px 0"><span style="color:#64748b">3連単確定結果</span><strong style="color:#1e293b">'+esc(winning)+'</strong></div>':'')+'<div style="font-weight:700;margin-top:12px">購入買い目・金額（的中は緑色）</div>'+ (rows||'<div style="color:#64748b;padding:8px 0">買い目明細なし</div>')+'</article>';
  }).join('');
  const stats=[
   '実購入保存件数：'+data.records+'レース（確定 '+Number(data.settled_records||0)+'／結果待ち '+Number(data.pending_records||0)+'）',
   'テスト記録：'+Number(data.test_records||0)+'件（実購入集計から除外）',
   '実購入額：'+yen(data.stake),'確定払戻：'+yen(data.payout),'収支：'+signed(data.net),
   '回収率：'+(data.roi==null?'未算出':data.roi+'%'),'','【月別成績】',
   ...((data.month_stats||[]).map(x=>x.month.slice(0,4)+'年'+Number(x.month.slice(4,6))+'月：'+x.records+'レース／購入 '+yen(x.stake)+'／払戻 '+yen(x.payout)+'／収支 '+signed(x.net)+'／回収率 '+(x.roi==null?'—':x.roi+'%'))),
   '','【競艇場別】',...(data.venue_stats||[]).map(x=>'場'+String(x.venue_code).padStart(2,'0')+'：'+x.records+'レース／収支 '+signed(x.net)+'／回収率 '+(x.roi==null?'—':x.roi+'%')),
   '','【頭候補別】',...(data.head_stats||[]).map(x=>x.head+'号艇を頭候補に含む：'+x.records+'レース／収支 '+signed(x.net)+'／回収率 '+(x.roi==null?'—':x.roi+'%'))
  ].join('\n');
  target.innerHTML='<div style="background:#0f172a;color:#e2e8f0;border-radius:14px;padding:16px;white-space:pre-wrap;line-height:1.8;overflow-wrap:anywhere">'+esc(stats)+'</div><h3 style="margin:20px 0 8px">レース別履歴・買い目明細</h3>'+(cards||'<p>購入履歴はこの端末にありません。</p>')+'<p style="color:#64748b;font-size:13px">Supabase保存・集計：'+(data.enabled?'有効':'利用不可')+'</p>';
 }catch(error){target.textContent='実績を取得できませんでした：'+error.message}
}
async function loadOfficialKHistoryStatus(){
 const target=document.getElementById('officialKImportStatus');
 if(!target)return;
 try{
  const response=await fetch('/api/history/official-k/status',{cache:'no-store'});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||'取得状況を取得できませんでした');
  const percent=Number(data.total||0)>0?Math.round(Number(data.processed||0)/Number(data.total)*100):0;
  target.textContent=[
   '状態：'+(data.running?'取得中':'待機中'),
   '進捗：'+(data.processed||0)+' / '+(data.total||0)+'日（'+percent+'%）',
   '最終処理日：'+(data.last_date||'—'),
   '保存済みファイル：'+(data.completed_files||0)+'日',
   '保存データ行数：'+(data.stored_result_rows||0).toLocaleString(),
   '保存期間：'+(data.first_completed_date||'—')+' ～ '+(data.last_completed_date||'—'),
   '保存先：'+(data.storage_backend||'不明'),
   data.error?'エラー：'+data.error:'',
   data.storage_error?'DBエラー：'+data.storage_error:'',
   '※公式配信元が403・404を返す日や未公開日は取得できない場合があります。'
  ].filter(Boolean).join('\n');
  return data;
 }catch(e){target.textContent='状況取得エラー：'+e.message;return null}
}
async function startOfficialKHistoryImport(){
 const button=document.getElementById('officialKImportButton');
 const target=document.getElementById('officialKImportStatus');
 const token=document.getElementById('officialKImportToken')?.value?.trim();
 const days=Number(document.getElementById('officialKDays')?.value||90);
 const endDate=(document.getElementById('officialKEndDate')?.value||'').replaceAll('-','');
 if(!token){target.textContent='Render環境変数 OFFICIAL_K_IMPORT_TOKEN と同じトークンを入力してください。';return}
 if(!Number.isInteger(days)||days<1||days>183){target.textContent='取得日数は1〜183日で指定してください。';return}
 if(!/^\d{8}$/.test(endDate)){target.textContent='終了日を指定してください。';return}
 if(!confirm(days+'日分の公式Kデータを順番に取得します。通信状況によって数分かかります。開始しますか？'))return;
 button.disabled=true;
 target.textContent='取り込みを開始しています…';
 try{
  const response=await fetch('/api/admin/history/official-k/import?days='+encodeURIComponent(days)+'&end_date='+encodeURIComponent(endDate),{
   method:'POST',headers:{'X-Import-Token':token}
  });
  const started=await response.json();
  if(!response.ok)throw new Error(started.detail||'取り込みを開始できませんでした');
  target.textContent=started.message||'取り込みを開始しました。';
  for(let attempt=0;attempt<240;attempt++){
   await new Promise(resolve=>setTimeout(resolve,2000));
   const status=await loadOfficialKHistoryStatus();
   if(!status)continue;
   if(!status.running){
    if(status.error)target.textContent+='\n処理停止：'+status.error;
    else target.textContent+='\n取り込み処理が終了しました。取得できた日付・件数を確認してください。';
    break;
   }
  }
 }catch(e){target.textContent='取り込みエラー：'+e.message}
 finally{button.disabled=false;const tokenInput=document.getElementById('officialKImportToken');if(tokenInput)tokenInput.value=''}
}
function officialKErrorMessage(value){
 if(value==null)return '不明なエラー';
 if(typeof value==='string')return value;
 if(typeof value==='object'){
  if(typeof value.detail==='string')return value.detail;
  if(typeof value.message==='string')return value.message;
  try{return JSON.stringify(value)}catch(_){return String(value)}
 }
 return String(value);
}
async function refreshOfficialKStatus(){
 const target=document.getElementById('officialKStatus');
 if(!target)return null;
 const button=document.getElementById('officialKRefreshButton');
 const label=document.getElementById('officialKProgressLabel');
 const bar=document.getElementById('officialKProgressBar');
 if(button){button.disabled=true;button.textContent='更新中…'}
 if(label)label.textContent='取得状況をサーバーに確認しています…';
 target.textContent='取得状況を更新しています。しばらくお待ちください…';
 const controller=new AbortController();
 const timeout=setTimeout(()=>controller.abort(),15000);
 try{
  const response=await fetch('/api/history/official-k/status?ts='+Date.now(),{cache:'no-store',headers:{'Accept':'application/json'},signal:controller.signal});
  const raw=await response.text();
  let data;
  try{data=JSON.parse(raw)}catch(_){throw new Error('サーバー応答をJSONとして読み取れません（HTTP '+response.status+'）。')}
  if(!response.ok)throw new Error('HTTP '+response.status+'：'+officialKErrorMessage(data.detail||data));
  const processed=Number(data.processed||0),total=Number(data.total||0);
  const percent=total>0?Math.max(0,Math.min(100,Number.isFinite(Number(data.progress_percent))?Number(data.progress_percent):Math.round(processed/total*100))):0;
  const remaining=total>0?Math.max(0,total-processed):0;
  if(bar){bar.style.width=percent+'%';bar.setAttribute('aria-valuenow',String(percent));}
  if(label)label.textContent=total>0?'進捗：'+percent+'%（'+processed+' / '+total+'日・残り'+remaining+'日）':(data.running?'取得準備中…':'進捗：未実行');
  const daily=(data.daily_files||[]).map(item=>{
   const note=String(item.note||'');
   const source=note.includes('BoatraceOpenAPI')?'代替API':(note.includes('手動アップロード')?'手動取込':'公式K');
   const status=item.status==='complete'?'完了':item.status==='blocked'?'取得不可':item.status==='incomplete'?'一部未完了':item.status;
   return String(item.date||'').replace(/^(\d{4})(\d{2})(\d{2})$/,'$1-$2-$3')+'：'+status+'／'+Number(item.records||0)+'艇／'+source;
  });
  target.textContent=[
   '最終更新：'+new Date().toLocaleString('ja-JP'),
   '状態：'+(data.running?'取得中':'待機中'),
   '進捗：'+(total>0?percent+'%（'+processed+' / '+total+'日・残り'+remaining+'日）':'未実行'),
   '処理済み日数：'+(total>0?processed+'日':'—'),
   '保存日数：'+(data.completed_files??0)+'日（正常・完了）',
   'うち代替API：'+(data.fallback_completed_files??data.fallback_days??0)+'日',
   '取得不可：'+(data.blocked_files??data.blocked_days??0)+'日',
   '保存レコード：'+(data.stored_result_rows??0).toLocaleString('ja-JP')+'艇分',
   '保存先：'+(data.storage_backend||'不明'),
   '保存期間：'+(data.first_completed_date||'—')+' ～ '+(data.last_completed_date||'—'),
   'エラー：'+(data.error?officialKErrorMessage(data.error):data.storage_error?officialKErrorMessage(data.storage_error):'なし'),
   '',
   '【日付別状況（直近60日）】',
   ...daily
  ].join('\n');
  return data;
 }catch(error){
  const message=error.name==='AbortError'?'応答が15秒以内にありません。通信またはサーバーを確認してください。':officialKErrorMessage(error.message);
  target.textContent='取得状況の更新に失敗しました：'+message;
  if(label)label.textContent='更新失敗：'+message;
  return null;
 }finally{
  clearTimeout(timeout);
  if(button){button.disabled=false;button.textContent='取得状況を更新'}
 }
}
async function startOfficialKImport(){
 const target=document.getElementById('officialKStatus');
 const button=document.getElementById('officialKStartButton');
 const days=Math.max(1,Math.min(365,Number(document.getElementById('officialKDays')?.value||365)));
 const endDate=(document.getElementById('officialKImportEndDate')?.value||'').replaceAll('-','');
 const token=document.getElementById('officialKToken')?.value?.trim()||'';
 if(!token){target.textContent='Render環境変数 OFFICIAL_K_IMPORT_TOKEN と同じトークンを入力してください。';return}
 if(button)button.disabled=true;
 target.textContent='過去'+days+'日分の取得を開始しています…';
 try{
  if(!/^\d{8}$/.test(endDate)){throw new Error('取得終了日を指定してください。')}
  const response=await fetch('/api/admin/history/official-k/import?days='+encodeURIComponent(days)+'&end_date='+encodeURIComponent(endDate),{method:'POST',headers:{'X-Import-Token':token}});
  const data=await response.json();
  if(!response.ok)throw new Error(officialKErrorMessage(data.detail||data));
  target.textContent=data.message||'取得を開始しました。';
  for(let attempt=0;attempt<360;attempt++){
   await new Promise(resolve=>setTimeout(resolve,2000));
   const status=await refreshOfficialKStatus();
   if(status&&!status.running){
    if(status.error)target.textContent+='\n注意（この日付の取得結果）：'+officialKErrorMessage(status.error);
    target.textContent+='\n全日付の処理が終了しました。成功・代替取得・取得不可の日数を確認してください。';
    break;
   }
  }
 }catch(error){target.textContent='取得開始エラー：'+officialKErrorMessage(error.message)}
 finally{if(button)button.disabled=false;const input=document.getElementById('officialKToken');if(input)input.value=''}
}
async function uploadOfficialKFiles(){
 const target=document.getElementById('officialKUploadStatus');
 const button=document.getElementById('officialKUploadButton');
 const token=document.getElementById('officialKToken')?.value?.trim()||'';
 const picker=document.getElementById('officialKFiles');
 const files=Array.from(picker?.files||[]);
 if(!token){target.textContent='Render環境変数 OFFICIAL_K_IMPORT_TOKEN と同じトークンを入力してください。';return}
 if(!files.length){target.textContent='先に .lzh ファイルを選択してください。';return}
 if(button)button.disabled=true;
 target.textContent=files.length+'個のファイルをアップロードしています…';
 try{
  const body=new FormData();files.forEach(file=>body.append('files',file));
  const response=await fetch('/api/admin/history/official-k/upload',{method:'POST',headers:{'X-Import-Token':token},body});
  const data=await response.json();
  if(!response.ok)throw new Error(officialKErrorMessage(data.detail||data));
  target.textContent=[
   '選択：'+data.uploaded+'ファイル',
   '成功：'+data.succeeded+'ファイル',
   '失敗：'+data.failed+'ファイル',
   ...(data.results||[]).map(item=>item.filename+'：'+(item.error||item.records+'艇分を保存（'+item.date+'）'))
  ].join('\n');
  await refreshOfficialKStatus();
 }catch(error){target.textContent='アップロードエラー：'+officialKErrorMessage(error.message)}
 finally{if(button)button.disabled=false}
}
function setCombinedBacktestProgress(percent,label,running=true){
 const panel=document.getElementById('combinedBacktestProgress');
 const bar=document.getElementById('combinedBacktestProgressBar');
 const pct=document.getElementById('combinedBacktestProgressPercent');
 const text=document.getElementById('combinedBacktestProgressLabel');
 if(panel)panel.style.display='block';
 const value=Math.max(0,Math.min(100,Math.round(Number(percent)||0)));
 if(bar){bar.style.width=value+'%';bar.classList.toggle('running',!!running&&value<100);}
 if(pct)pct.textContent=value+'%';
 if(text)text.textContent=label||'検証中';
}
async function runCombinedHistoricalAudit(){
 const days=Math.max(1,Math.min(365,Number(document.getElementById('officialKBacktestDays')?.value||365)));
 const end=new Date();end.setDate(end.getDate()-1);
 const start=new Date(end);start.setDate(start.getDate()-days+1);
 const fmt=d=>d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
 const startValue=fmt(start),endValue=fmt(end);
 const headStart=document.getElementById('headConfidenceStart'),headEnd=document.getElementById('headConfidenceEnd');
 const fundStart=document.getElementById('fundBtStart'),fundEnd=document.getElementById('fundBtEnd');
 if(headStart)headStart.value=startValue;if(headEnd)headEnd.value=endValue;
 if(fundStart)fundStart.value=startValue;if(fundEnd)fundEnd.value=endValue;
 const status=document.getElementById('combinedHistoricalAuditStatus');
 const button=document.getElementById('combinedHistoricalAuditButton');
 if(button){button.disabled=true;button.textContent='総合検証中…';}
 if(status)status.textContent='同じ期間で3種類の検証を順番に実行します。';
 try{
  setCombinedBacktestProgress(5,'① 公式K展示タイムを検証中');
  await runOfficialKBacktest({progressStart:5,progressEnd:33});
  setCombinedBacktestProgress(38,'② AI頭候補を検証中');
  await loadHeadConfidence();
  setCombinedBacktestProgress(66,'② AI頭候補の検証完了');
  setCombinedBacktestProgress(71,'③ 資金配分・オッズを検証中');
  await runFundAllocationBacktest();
  setCombinedBacktestProgress(100,'3種類の検証が完了',false);
  if(status)status.textContent='3種類の検証処理が終了しました。各結果欄を確認してください。データ不足・オッズ不足は各欄に表示されます。';
 }catch(error){
  const message=error?.message||String(error);
  setCombinedBacktestProgress(71,'検証停止：'+message,false);
  if(status)status.textContent='総合検証エラー：'+message;
 }finally{
  if(button){button.disabled=false;button.textContent='3種類をまとめて検証';}
 }
}

async function runOfficialKBacktest(options={}){
 const target=document.getElementById('officialKBacktestStatus');if(!target)return;
 const pStart=Number.isFinite(options.progressStart)?options.progressStart:0;
 const pEnd=Number.isFinite(options.progressEnd)?options.progressEnd:100;
 const update=(fraction,label)=>setCombinedBacktestProgress(pStart+(pEnd-pStart)*fraction,label,true);
 let phase='入力値の確認';
 update(0,'公式K検証：'+phase);
 target.textContent='過去データを集計中…';
 try{
  const raw=document.getElementById('officialKBacktestDays')?.value||'365';
  const days=Number(raw);
  if(!Number.isInteger(days)||days<1||days>365)throw new Error('検証日数は1〜365の整数で指定してください。');
  phase='API URL生成';
  const url='/api/history/official-k/backtest?'+new URLSearchParams({days:String(days)}).toString();
  update(.15,'公式K検証：API通信中');
  phase='API通信';
  const requestStartedAt=Date.now();
  const progressLabel=document.getElementById('combinedBacktestProgressLabel');
  const progressPercent=document.getElementById('combinedBacktestProgressPercent');
  const progressBar=document.getElementById('combinedBacktestProgressBar');
  if(progressBar)progressBar.classList.add('running');
  if(progressLabel)progressLabel.textContent='公式K検証：API通信中（経過 00:00）';
  const progressTimer=setInterval(()=>{
   const elapsed=Math.max(0,Math.floor((Date.now()-requestStartedAt)/1000));
   const clock=String(Math.floor(elapsed/60)).padStart(2,'0')+':'+String(elapsed%60).padStart(2,'0');
   if(progressLabel)progressLabel.textContent='公式K検証：API通信中（経過 '+clock+'）';
   if(target)target.textContent='過去データを集計中…\nサーバー応答待ち：'+clock;
   if(progressPercent)progressPercent.textContent=Math.round(pStart+(pEnd-pStart)*.15)+'%';
  },1000);
  let response;
  try{
   response=await fetch(url,{cache:'no-store',headers:{'Accept':'application/json'}});
  }finally{
   clearInterval(progressTimer);
  }
  phase='レスポンス解析';
  const contentType=response.headers.get('content-type')||'';
  const rawBody=await response.text();
  let data;
  try{data=JSON.parse(rawBody);}catch(parseError){
   throw new Error('JSON解析失敗（HTTP '+response.status+'、Content-Type '+contentType+'）。'+rawBody.slice(0,500));
  }
  if(!response.ok){
   const detail=typeof data.detail==='string'?data.detail:JSON.stringify(data.detail||data).slice(0,1200);
   throw new Error('HTTP '+response.status+'：'+detail);
  }
  update(.75,'公式K検証：集計結果を表示中');
  const pct=v=>v==null?'未算出':v+'%';
  const wilson=(hits,n)=>{
   if(!n)return '—';
   const z=1.96,p=hits/n,den=1+z*z/n,center=(p+z*z/(2*n))/den;
   const margin=z*Math.sqrt((p*(1-p)+z*z/(4*n))/n)/den;
   return (Math.max(0,center-margin)*100).toFixed(1)+'〜'+(Math.min(1,center+margin)*100).toFixed(1)+'%';
  };
  const reliability=n=>n<30?'少数・参考':n<100?'中程度':'比較的多い';
  target.textContent=[
   '対象期間：'+data.start_date+' ～ '+data.end_date,
   '公式Kファイル：'+data.completed_files+'日分／保存艇データ '+data.official_k_rows+'件',
   '検証可能レース：'+data.complete_races_tested+'件','','【展示タイム基準】',
   '最速艇が1着：'+data.top_exhibition_head_hits+'件（'+pct(data.top_exhibition_head_hit_rate)+'）',
   '上位2艇に1着艇：'+data.top2_head_candidate_hits+'件（'+pct(data.top2_head_candidate_hit_rate)+'）',
   'RIDE SIDE 3連単的中：'+data.rideside_3ren_hit_count+'件（'+pct(data.rideside_3ren_hit_rate)+'）',
   'RIDE SIDE的中率の95%信頼区間：'+wilson(data.rideside_3ren_hit_count,data.complete_races_tested),'',
   '【場別成績（件数・95%信頼区間つき）】',
   ...(data.venue_stats||[]).map(v=>'場'+v.venue_code+'：'+v.races+'件／最速艇 '+pct(v.top_exhibition_head_hit_rate)+'／上位2艇 '+pct(v.top2_head_candidate_hit_rate)+'／RIDE SIDE '+pct(v.rideside_3ren_hit_rate)+'（95%区間 '+wilson(v.rideside_hits,v.races)+'・'+reliability(v.races)+'）'),
   '','【読み方】','95%信頼区間は標本数によるブレの目安です。件数30未満は少数・参考、30〜99件は中程度、100件以上は比較的多い標本です。','この基準は将来の的中を保証しません。','', '【注意】',...(data.limitations||[])
  ].join('\n');
  update(1,'公式K検証完了');
 }catch(error){
  const detail='段階：'+phase+'\n'+(error?.stack||error?.message||String(error));
  target.textContent='バックテストエラー\\n'+detail;
  setCombinedBacktestProgress(pStart,'公式K検証エラー：'+(error?.message||String(error)),false);
  throw error;
 }
}
function featureSignalLines(items){
 const specs=[
  ['racer_win_rate','選手勝率',true],['local_win_rate','当地勝率',true],
  ['motor_win_rate','モーター勝率',true],['course_win_rate','コース勝率',true],
  ['exhibition_time','展示タイム',false],['start_timing','展示ST',false],['course_number','進入コース',false]
 ];
 const stats=Object.fromEntries(specs.map(([key])=>[key,{winner:0,others:0,winnerN:0,otherN:0,races:0}]));
 const venueRows={};
 const pct=(hits,n)=>n?(hits/n*100).toFixed(1)+'%':'—';
 for(const item of items||[]){
  if(item.state!=='evaluated'||!Array.isArray(item.actual_order)||!item.actual_order.length)continue;
  const venue=String(item.venue_code||'').padStart(2,'0');
  const v=venueRows[venue]||(venueRows[venue]={races:0,head1:0,headCandidate:0,rideside:0,exN:0,exHits:0,stN:0,stHits:0,bothN:0,bothHits:0});
  v.races++;v.head1+=Number(item.head_hit===true);v.headCandidate+=Number(item.head_candidate_hit===true);v.rideside+=Number(item.rideside_hit===true);
  const evidence=item.feature_evidence||{};
  const rows=Object.entries(evidence).map(([boat,row])=>({boat:Number(boat),value:row&&row.features||{}})).filter(x=>x.boat>=1&&x.boat<=6);
  if(rows.length<4)continue;
  const winner=Number(item.actual_order[0]);
  for(const [key,,higher] of specs){
   const valid=rows.filter(x=>x.value[key]!==null&&x.value[key]!==undefined&&Number.isFinite(Number(x.value[key]))&&!(key==='start_timing'&&Number(x.value[key])<0));
   if(valid.length<4)continue;
   const sorted=[...valid].sort((a,b)=>(higher?-1:1)*(Number(a.value[key])-Number(b.value[key])));
   const scores=new Map();let pos=0;
   while(pos<sorted.length){let finish=pos+1;while(finish<sorted.length&&Number(sorted[finish].value[key])===Number(sorted[pos].value[key]))finish++;const percentile=sorted.length>1?1-((pos+finish-1)/2)/(sorted.length-1):0.5;for(let k=pos;k<finish;k++)scores.set(sorted[k].boat,percentile);pos=finish;}
   const w=scores.get(winner);if(w===undefined)continue;
   const rest=[...scores.entries()].filter(([boat])=>boat!==winner).map(([,score])=>score);if(!rest.length)continue;
   stats[key].winner+=w;stats[key].winnerN++;stats[key].others+=rest.reduce((a,b)=>a+b,0)/rest.length;stats[key].otherN++;stats[key].races++;
  }
  const ex=rows.filter(x=>Number.isFinite(Number(x.value.exhibition_time))).sort((a,b)=>Number(a.value.exhibition_time)-Number(b.value.exhibition_time));
  const st=rows.filter(x=>x.value.start_timing!==null&&x.value.start_timing!==undefined&&Number.isFinite(Number(x.value.start_timing))&&Number(x.value.start_timing)>=0).sort((a,b)=>Number(a.value.start_timing)-Number(b.value.start_timing));
  if(ex.length>=4){v.exN++;v.exHits+=Number(ex.slice(0,2).some(x=>x.boat===winner));}
  if(st.length>=4){v.stN++;v.stHits+=Number(st.slice(0,2).some(x=>x.boat===winner));}
  if(ex.length>=4&&st.length>=4){v.bothN++;v.bothHits+=Number(ex.slice(0,2).some(x=>x.boat===winner)&&st.slice(0,2).some(x=>x.boat===winner));}
 }
 const lines=['【勝ち艇の特徴比較（照合済みレース内順位・参考値）】'];
 for(const [key,label] of specs){const x=stats[key];if(!x.winnerN){lines.push(label+'：データ不足');continue;}lines.push(label+'：勝ち艇 '+(x.winner/x.winnerN*100).toFixed(1)+'／他艇平均 '+(x.others/x.otherN*100).toFixed(1)+'（'+x.races+'レース）');}
 lines.push('','【競艇場別・得意不得意】');
 const venues=Object.entries(venueRows).sort((a,b)=>a[0].localeCompare(b[0]));
 if(!venues.length)lines.push('照合済みレースがありません。');
 for(const [venue,v] of venues){
  const venueName=venueNames[Number(venue)]||('場'+venue);
  const caution=v.races<10?'【データ不足・参考】':v.races<30?'【参考値】':'【傾向確認中】';
  lines.push(venueName+'：照合 '+v.races+'件 '+caution+'／頭1位 '+v.head1+'/'+v.races+'（'+pct(v.head1,v.races)+'）／頭候補内 '+v.headCandidate+'/'+v.races+'（'+pct(v.headCandidate,v.races)+'）／3連単 '+v.rideside+'/'+v.races+'（'+pct(v.rideside,v.races)+'）');
  lines.push('  展示上位2艇 '+v.exHits+'/'+v.exN+'（'+pct(v.exHits,v.exN)+'）／ST上位2艇 '+v.stHits+'/'+v.stN+'（'+pct(v.stHits,v.stN)+'）／展示・ST両方 '+v.bothHits+'/'+v.bothN+'（'+pct(v.bothHits,v.bothN)+'）');
 }
 const usable=venues.filter(([,v])=>v.races>=10).sort((a,b)=>(a[1].rideside/a[1].races)-(b[1].rideside/b[1].races));
 if(usable.length){const weak=usable[0],strong=[...usable].sort((a,b)=>(b[1].rideside/b[1].races)-(a[1].rideside/a[1].races))[0];const weakName=venueNames[Number(weak[0])]||('場'+weak[0]);const strongName=venueNames[Number(strong[0])]||('場'+strong[0]);lines.push('','【現時点の比較】','3連単成績が低い場：'+weakName+'（'+weak[1].rideside+'/'+weak[1].races+'件・'+pct(weak[1].rideside,weak[1].races)+'）','3連単成績が高い場：'+strongName+'（'+strong[1].rideside+'/'+strong[1].races+'件・'+pct(strong[1].rideside,strong[1].races)+'）','※10件以上の場だけを暫定比較。30件未満は参考値として扱います。');}
 lines.push('※展示STは予想保存時の入力値を使用し、F値・負数は除外。上位2艇は各項目で個別に順位付けしています。','※場別の数値は過去照合分の記述統計で、的中確率の保証やAIスコア重みの自動変更には使いません。');
 return lines;
}
function renderDailyAuditDashboard(data,selectedDate){
 const root=document.getElementById('dailyAuditDashboard');if(!root)return;
 root.replaceChildren();
 const items=Array.isArray(data.items)?data.items:[];
 // Prefer returned rows when the aggregate counter is unexpectedly zero.
 const cancelledCount=items.filter(x=>x.state==='cancelled').length;
 const eligibleItems=items.filter(x=>x.state!=='cancelled');
 const savedCount=eligibleItems.length;
 const evaluated=eligibleItems.filter(x=>x.state==='evaluated');
 const hit= evaluated.filter(x=>x.rideside_hit===true).length;
 const headHit=evaluated.filter(x=>x.head_hit===true).length;
 const candidateHit=evaluated.filter(x=>x.head_candidate_hit===true).length;
 const rate=(n,d)=>d?(n/d*100).toFixed(1)+'%':'—';
 const cardWrap=document.createElement('div');
 cardWrap.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-bottom:12px';
 const cards=[
  ['予想保存',String(savedCount)+'レース'],
  ['結果照合',String(evaluated.length)+' / '+String(savedCount)],
  ['AI順位1位の頭的中',headHit+'件（'+rate(headHit,evaluated.length)+'）'],
  ['選択頭候補内',candidateHit+'件（'+rate(candidateHit,evaluated.length)+'）'],
  ['3連単的中',hit+'件（'+rate(hit,evaluated.length)+'）'],
  ['未照合',String(Math.max(0,savedCount-evaluated.length))+'レース'],
  ['中止（集計対象外）',String(cancelledCount)+'レース'],
  ['見送りレース','取得中…']
 ];
 let skippedValueNode=null;
 cards.forEach(([label,value])=>{
  const box=document.createElement('div');
  box.style.cssText='padding:12px;border:1px solid #dbe3ef;border-radius:12px;background:#f7f9fc;min-width:0';
  const small=document.createElement('div');small.textContent=label;small.style.cssText='font-size:12px;color:#64748b;font-weight:700';
  const strong=document.createElement('div');strong.textContent=value;strong.style.cssText='font-size:19px;font-weight:800;color:#172033;margin-top:5px;overflow-wrap:anywhere';
  if(label==='見送りレース')skippedValueNode=strong;
  box.append(small,strong);cardWrap.append(box);
 });
 root.append(cardWrap);
 // Read only explicitly saved pass decisions for the selected date. Never infer a skip from a missing prediction.
 if(skippedValueNode){
  const dateKey=String(selectedDate||'').replaceAll('-','');
  if(dateKey.length===8&&Array.from(dateKey).every(ch=>ch>='0'&&ch<='9')){
   fetch('/api/verification/pass-decisions?date_from='+encodeURIComponent(dateKey)+'&date_to='+encodeURIComponent(dateKey)+'&limit=1000',{cache:'no-store',headers:{Accept:'application/json'}})
    .then(response=>{if(!response.ok)throw new Error('HTTP '+response.status);return response.json();})
    .then(payload=>{
     if(payload.available===false)throw new Error('見送り記録APIが利用できません');
     const records=Array.isArray(payload.records)?payload.records:[];
     skippedValueNode.textContent=records.filter(record=>record.verdict==='見送り候補'||record.verdict==='見送り'||record.evidence?.stake_tier==='見送り'||record.evidence?.saved_stake_tier==='見送り'||record.saved_stake_tier==='見送り'||record.saved_stake_tier==='見送り候補').length+'レース';
    })
    .catch(error=>{
     skippedValueNode.textContent='取得失敗';
     console.warn('[KRESTIVA] pass-decision ledger read failed',error);
    });
  }else{
   skippedValueNode.textContent='日付未選択';
  }
 }
 const quickNav=document.createElement('nav');quickNav.setAttribute('aria-label','検証画面のクイック移動');quickNav.style.cssText='display:flex;gap:7px;overflow-x:auto;padding:2px 0 10px;margin:0 0 8px;-webkit-overflow-scrolling:touch';
 const quickTargets=[['03-08 敗因分析','auditFailureAnalysis'],['的中一覧','auditHits'],['万舟','auditJackpots'],['未照合','auditPending'],['場別照合','auditVenueStatus']];
 quickTargets.forEach(([label,id])=>{const button=document.createElement('button');button.type='button';button.textContent=label;button.style.cssText='flex:0 0 auto;padding:9px 13px;border:1px solid #cbd5e1;border-radius:999px;background:#eef2f7;color:#244477;font-size:12px;font-weight:800';button.addEventListener('click',()=>document.getElementById(id)?.scrollIntoView({behavior:'smooth',block:'start'}));quickNav.append(button)});
 root.append(quickNav);
 const progressPanel=document.createElement('section');progressPanel.style.cssText='padding:12px;border:1px solid #dbe3ef;border-radius:12px;background:#f8fafc;margin:0 0 14px';
 const progressTitle=document.createElement('strong');progressTitle.textContent='自動取得・保存状況';progressTitle.style.cssText='display:block;font-size:14px;color:#1e3a5f;margin-bottom:8px';progressPanel.append(progressTitle);
 const progressStatus=document.createElement('div');progressStatus.textContent='サーバー状況を確認中…';progressStatus.style.cssText='font-size:12px;color:#64748b;margin-bottom:9px';progressPanel.append(progressStatus);
 const progressRows=document.createElement('div');progressRows.style.cssText='display:grid;gap:9px';
 const addProgressRow=(label,count,percent)=>{const wrap=document.createElement('div');const top=document.createElement('div');top.style.cssText='display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12px;color:#334155;margin-bottom:4px;min-width:0';const name=document.createElement('strong');name.textContent=label;name.style.cssText='min-width:0;overflow-wrap:anywhere';const value=document.createElement('span');value.textContent=count+' ／ '+(percent===null?'—':percent+'%');value.style.cssText='flex:0 0 auto;white-space:nowrap;text-align:right;font-variant-numeric:tabular-nums';top.append(name,value);const track=document.createElement('div');track.style.cssText='height:7px;border-radius:999px;background:#e2e8f0;overflow:hidden';const bar=document.createElement('div');bar.style.cssText='height:100%;width:'+(percent===null?0:percent)+'%;border-radius:999px;background:#315dcc';track.append(bar);wrap.append(top,track);progressRows.append(wrap)};
 addProgressRow('AI予想の保存','—',null);addProgressRow('結果データの保存','—',null);addProgressRow('結果照合','—',null);progressPanel.append(progressRows);
 const oddsStatusLine=document.createElement('div');oddsStatusLine.style.cssText='font-size:13px;color:#475569;margin-top:10px;line-height:1.7;font-weight:600';oddsStatusLine.textContent='オッズ保存：確認中';progressPanel.append(oddsStatusLine);
 // Force readable contrast inside this light card even when global dark-theme rules apply.
 progressPanel.querySelectorAll('*').forEach(node=>node.style.setProperty('color','#334155','important'));progressPanel.style.setProperty('background','#f8fafc','important');progressPanel.style.setProperty('color','#172033','important');root.append(progressPanel);
 (async()=>{try{
  const day=String(selectedDate||localDateString()).replaceAll('-','');
  const status=await getAutoPredictionStatusData(day),daily=status.daily_database_counts||{},coverage=status.daily_data_coverage||{};
  const predictions=Number(daily.predictions_saved??status.predictions_saved??savedCount)||0;
  const results=Number(daily.results_saved??coverage.results??0)||0;
  const evaluations=Number(daily.evaluated??coverage.evaluations??evaluated.length)||0;
  const ratio=(n,d)=>d>0?Math.max(0,Math.min(100,Math.round(n/d*100))):null;
  const rows=progressRows.children;
  const update=(index,count,pct)=>{const row=rows[index];if(!row)return;const value=row.querySelector('span');value.textContent=count+' ／ '+(pct===null?'—':pct+'%');value.style.cssText='flex:0 0 auto;white-space:nowrap;text-align:right;font-variant-numeric:tabular-nums';row.querySelector('div div').style.width=(pct===null?0:pct)+'%'};
  update(0,predictions+'件',ratio(predictions,Number(status.race_items_seen)||predictions));
  update(1,results+'件',ratio(results,predictions));
  update(2,evaluations+'件',ratio(evaluations,results||predictions));
  const last=status.last_scan_at?new Date(status.last_scan_at).toLocaleString('ja-JP',{timeZone:'Asia/Tokyo'}):'最終巡回時刻未取得';
  progressStatus.textContent=(status.running?'自動巡回中':'最終巡回：'+last)+' ／ 開催場 '+(status.venues_checked??'—')+'/24';
  const t10Success=Number(coverage.odds_t10_success||0),t10Attempt=Number(coverage.odds_t10_attempted||0),t5Success=Number(coverage.odds_t5_success||0),t5Attempt=Number(coverage.odds_t5_attempted||0);
  oddsStatusLine.textContent='オッズ保存：'+Number(coverage.odds_snapshots||0)+'レース ／ T-10分 '+t10Success+'/'+t10Attempt+'件 ／ T-5分 '+t5Success+'/'+t5Attempt+'件 ／ 未照合 '+Number(daily.awaiting_evaluation??Math.max(0,predictions-evaluations))+'件';
  if((t10Attempt+t5Attempt)>0&&(t10Success+t5Success)===0){const warning=document.createElement('div');warning.textContent='T-10分・T-5分のオッズ取得成功が0件です。保存件数30レースとは別に、締切前取得の失敗原因を確認してください。';warning.style.cssText='margin-top:7px;padding:8px 10px;border-radius:8px;background:#fff7ed;color:#9a3412;font-size:12px;font-weight:750;line-height:1.55';progressPanel.append(warning);}
  if(Array.isArray(coverage.odds_failures)&&coverage.odds_failures.length){
   const failureDetails=document.createElement('details');failureDetails.style.cssText='display:block;margin-top:10px;padding:8px 10px;border:1px solid #cbd5e1;border-radius:9px;background:#f8fafc;font-size:12px;color:#334155;opacity:1;visibility:visible';
   const failureSummary=document.createElement('summary');failureSummary.textContent='オッズ取得の失敗内容（直近'+coverage.odds_failures.length+'件）';failureSummary.style.cssText='display:list-item;min-height:28px;padding:4px 2px;cursor:pointer;font-weight:800;color:#1e3a5f;opacity:1;visibility:visible;line-height:1.5';
   const failureList=document.createElement('div');failureList.style.cssText='display:grid;gap:5px;margin-top:6px';
   coverage.odds_failures.forEach(failure=>{const line=document.createElement('div');line.style.cssText='overflow-wrap:anywhere;padding:6px 8px;border-radius:8px;background:#fff1f2;color:#9f1239';line.textContent='場'+String(failure.venue_code||'').padStart(2,'0')+' '+failure.race_no+'R｜'+(failure.source||'取得')+'｜'+(failure.error||'原因不明')+'｜'+(failure.odds_count||0)+'/120点';failureList.append(line)});
   failureDetails.append(failureSummary,failureList);progressPanel.append(failureDetails);
  }
 }catch(error){progressStatus.textContent='自動取得状況を取得できませんでした（'+error.message+'）。予想・照合の集計表示は利用できます。';}})();
 const venueMap=venueNames;
 const groups=new Map();
 const actualTrifecta=item=>{
  const combo=Array.isArray(item.actual_order)&&item.actual_order.length>=3?item.actual_order.slice(0,3).join('-'):'';
  const payouts=Array.isArray(item.result_payouts_trifecta)?item.result_payouts_trifecta:[];
  const found=payouts.find(x=>String(x?.combination||'').replace(/[－−]/g,'-').replace(/\s/g,'')===combo);
  if(!found)return null;
  const yen=Number(found.payout??found.amount??found.refund??found.payout_per_100);
  if(!Number.isFinite(yen)||yen<0)return null;
  const popularity=Number(found.popularity??found.popularity_rank??found.ninki);
  return {combo,odds:yen/100,payout:yen,popularity:Number.isInteger(popularity)&&popularity>0?popularity:null};
 };
 const payoutVerified=evaluated.map(actualTrifecta).filter(Boolean);
 const jackpotRaces=payoutVerified.filter(x=>x.payout>=10000);
 const jackpotRate=payoutVerified.length?(jackpotRaces.length/payoutVerified.length*100).toFixed(1)+'%':'—';
 const jackpotAverage=jackpotRaces.length?Math.round(jackpotRaces.reduce((sum,x)=>sum+x.payout,0)/jackpotRaces.length).toLocaleString('ja-JP')+'円':'—';
 const settledWithTickets=evaluated.map(item=>({item,payout:actualTrifecta(item),tickets:Array.isArray(item.predicted_tickets)?item.predicted_tickets:[]})).filter(x=>x.payout&&x.tickets.length>0&&x.tickets.length<=50);
 const SIMULATED_RACE_BUDGET=5000, SIMULATED_UNIT=100;
 const stakeUnitsForRace=tickets=>{const units=Math.floor(SIMULATED_RACE_BUDGET/SIMULATED_UNIT),base=Math.floor(units/tickets.length),remainder=units%tickets.length;return tickets.map((ticket,index)=>(base+(index<remainder?1:0))*SIMULATED_UNIT)};
 const simulatedStake=settledWithTickets.length*SIMULATED_RACE_BUDGET;
 const simulatedReturn=settledWithTickets.reduce((sum,x)=>{if(x.item.rideside_hit!==true)return sum;const ticketIndex=x.tickets.findIndex(ticket=>String(ticket).replace(/[－−]/g,'-')===x.payout.combo);if(ticketIndex<0)return sum;const allocated=stakeUnitsForRace(x.tickets)[ticketIndex];return sum+x.payout.payout*(allocated/SIMULATED_UNIT)},0);
 const simulatedRoi=simulatedStake?(simulatedReturn/simulatedStake*100).toFixed(1)+'%':'—';
 const jackpotAiHits=settledWithTickets.filter(x=>x.payout.payout>=10000&&x.item.rideside_hit===true).length;
 [['万舟件数',jackpotRaces.length+'件'],['万舟率',jackpotRate+'（'+jackpotRaces.length+'/'+payoutVerified.length+'件）'],['万舟平均払戻',jackpotAverage],['AI万舟的中',jackpotAiHits+'件'],['仮想回収率（1R5,000円）',simulatedRoi],['仮想購入額（1R5,000円固定）',''+(simulatedStake?simulatedStake.toLocaleString('ja-JP')+'円':'—')]].forEach(([label,value])=>{
  const box=document.createElement('div');box.style.cssText='padding:12px;border:1px solid #f1d6a5;border-radius:12px;background:#fffaf0;min-width:0';
  const small=document.createElement('div');small.textContent=label;small.style.cssText='font-size:12px;color:#9a5b13;font-weight:700';
  const strong=document.createElement('div');strong.textContent=value;strong.style.cssText='font-size:19px;font-weight:800;color:#78350f;margin-top:5px;overflow-wrap:anywhere';
  box.append(small,strong);cardWrap.append(box);
 });
 evaluated.forEach(item=>{
  const key=String(item.venue_code||'').padStart(2,'0');
  const row=groups.get(key)||{races:0,heads:0,candidates:0,hits:0,resultOdds:[]};
  row.races++;row.heads+=Number(item.head_hit===true);row.candidates+=Number(item.head_candidate_hit===true);row.hits+=Number(item.rideside_hit===true);
  const resultOdds=actualTrifecta(item);if(resultOdds)row.resultOdds.push(resultOdds.odds);
  groups.set(key,row);
 });
 const heading=document.createElement('h3');heading.textContent='競艇場別成績';heading.style.margin='8px 0';heading.id='auditVenueStats';root.append(heading);
 const venueStatsNote=document.createElement('p');venueStatsNote.className='muted';venueStatsNote.style.cssText='font-size:11px;margin:0 0 8px';venueStatsNote.textContent='ここに表示される場数は、結果照合済みデータがある競艇場の数です。自動巡回の開催場数（例：11/24）とは別の集計です。';root.append(venueStatsNote);
 const venueGrid=document.createElement('div');
 venueGrid.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;width:100%;max-width:100%;margin:8px 0 12px';
 [...groups.entries()].sort((a,b)=>Number(a[0])-Number(b[0])).forEach(([code,v])=>{
  const card=document.createElement('article');
  card.style.cssText='min-width:0;padding:9px 8px;border:1px solid #cbd8e8;border-radius:10px;background:#ffffff;color:#172033;box-shadow:0 1px 2px rgba(15,23,42,.06)';
  const name=document.createElement('div');
  name.textContent=venueMap[Number(code)]||('場'+code);
  name.style.cssText='font-size:14px;font-weight:850;line-height:1.3;color:#17345f;margin-bottom:6px';
  const line1=document.createElement('div');
  line1.textContent='照合 '+v.races+'件';
  line1.style.cssText='font-size:11px;font-weight:700;line-height:1.5;color:#334155';
  const line2=document.createElement('div');
  line2.textContent='頭1位 '+rate(v.heads,v.races)+' ／ 候補 '+rate(v.candidates,v.races);
  line2.style.cssText='font-size:10px;font-weight:650;line-height:1.5;color:#334155;overflow-wrap:anywhere';
  const hit=document.createElement('div');
  hit.textContent='3連単 '+v.hits+'件（'+rate(v.hits,v.races)+'）';
  hit.style.cssText='font-size:11px;font-weight:850;line-height:1.5;color:#176b3a;margin-top:3px';
  const average=v.resultOdds.length?(v.resultOdds.reduce((sum,x)=>sum+x,0)/v.resultOdds.length).toFixed(1)+'倍（'+v.resultOdds.length+'件）':'未取得';
  const odds=document.createElement('div');
  odds.textContent='結果オッズ '+average;
  odds.style.cssText='font-size:10px;font-weight:650;line-height:1.5;color:#475569;overflow-wrap:anywhere';
  card.append(name,line1,line2,hit,odds);
  venueGrid.append(card);
 });
 if(!groups.size){
  const empty=document.createElement('div');
  empty.textContent='この日の照合済みレースはまだありません。';
  empty.style.cssText='grid-column:1/-1;padding:14px;text-align:center;color:#475569;background:#fff;border:1px solid #dbe3ef;border-radius:10px';
  venueGrid.append(empty);
 }
 const venueStatsDetails=document.createElement('details');
 venueStatsDetails.style.cssText='margin:0 0 12px;border:1px solid #dbe3ef;border-radius:12px;background:#f8fafc;padding:9px 11px';
 const venueStatsSummary=document.createElement('summary');
 venueStatsSummary.textContent='競艇場別成績を表示（'+groups.size+'場）';
 venueStatsSummary.style.cssText='cursor:pointer;font-weight:800;color:#244477;padding:3px 0';
 venueStatsDetails.append(venueStatsSummary,venueGrid);
 root.append(venueStatsDetails);
 const featureHeading=document.createElement('h3');featureHeading.id='auditFailureDetail';featureHeading.textContent='03-08｜AI予想の詳しい分析';featureHeading.style.margin='16px 0 8px';root.append(featureHeading);
 const featurePanel=document.createElement('div');featurePanel.style.cssText='padding:12px;border:1px solid #dbe3ef;border-radius:12px;background:#f8fafc;margin-bottom:14px';
 const featureLines=typeof featureSignalLines==='function'?featureSignalLines(items):['分析関数を利用できません。'];
 const missedHeadItems=items.filter(item=>item.state==='evaluated'&&item.head_candidate_hit===false&&Array.isArray(item.actual_order)&&item.actual_order.length>0);
 const missedWinnerCounts={};
 missedHeadItems.forEach(item=>{const winner=String(item.actual_order[0]);missedWinnerCounts[winner]=(missedWinnerCounts[winner]||0)+1;});
 featureLines.push('','【全場・頭候補を外したレース】','頭候補外で1着になったレース：'+missedHeadItems.length+'件');
 const missedWinnerSummary=Object.entries(missedWinnerCounts).sort((a,b)=>b[1]-a[1]).map(([boat,count])=>boat+'号艇 '+count+'回');
 featureLines.push('実際の1着艇：'+(missedWinnerSummary.length?missedWinnerSummary.join('／'):'まだありません'));
 missedHeadItems.forEach(item=>{
  const venueName=venueNames[Number(item.venue_code)]||('場'+item.venue_code);
  const combo=item.actual_order.slice(0,3).join('-');
  featureLines.push(venueName+' '+item.race_no+'R｜頭候補 '+(item.predicted_heads||[]).join(',')+'号艇｜実際の1着 '+item.actual_order[0]+'号艇｜3連単 '+combo);
 });
 // 03-08：保存済み・照合済みデータだけを使う敗因候補の読み取り専用集計。
 // 複数要因は重複計上し、因果関係やAIの自動調整を意味しない。
 const failureRows=items.filter(item=>item.state==='evaluated'&&item.rideside_hit!==true&&Array.isArray(item.actual_order)&&item.actual_order.length>=3);
 const failureCounts={head:0,ticket:0,exhibition:0,st:0,racer:0,motor:0,course:0,entry:0};
 const metricSpecs=[['exhibition_time',false,'exhibition'],['start_timing',false,'st'],['racer_win_rate',true,'racer'],['motor_win_rate',true,'motor'],['course_win_rate',true,'course'],['entry_course_top3_rate',true,'entry']];
 for(const item of failureRows){
  const winner=Number(item.actual_order[0]);
  const heads=(Array.isArray(item.predicted_heads)?item.predicted_heads:[]).map(Number);
  const evidence=item.feature_evidence||{};
  const winnerRow=evidence[String(winner)];
  const overallRank=Number(winnerRow&&winnerRow.overall_rank);
  const boatRows=Object.entries(evidence).map(([boat,row])=>({boat:Number(boat),rank:Number(row&&row.overall_rank),features:row&&row.features||{}})).filter(row=>row.boat>=1&&row.boat<=6);
  if(!heads.includes(winner))failureCounts.head++;
  const actualCombo=item.actual_order.slice(0,3).join('-');
  const savedTickets=Array.isArray(item.predicted_tickets)?item.predicted_tickets:[];
  const exactTicket=savedTickets.some(ticket=>{
   const value=typeof ticket==='string'?ticket:(ticket&&(ticket.ticket||ticket.combination||ticket.combo));
   return String(value||'').replace(/\s/g,'')===actualCombo;
  });
  if(heads.includes(winner)&&!exactTicket)failureCounts.ticket++;
  for(const [key,higher,bucket] of metricSpecs){
   const valid=boatRows.filter(row=>row.features[key]!==null&&row.features[key]!==undefined&&Number.isFinite(Number(row.features[key]))&&!(key==='start_timing'&&Number(row.features[key])<0));
   if(valid.length<4)continue;
   valid.sort((a,b)=>(higher?-1:1)*(Number(a.features[key])-Number(b.features[key])));
   const metricRank=valid.findIndex(row=>row.boat===winner)+1;
   if(metricRank>0&&metricRank<=2&&Number.isFinite(overallRank)&&overallRank>2)failureCounts[bucket]++;
  }
 }
 featureLines.push('','【03-08 敗因候補の自動分類｜照合済み不的中 '+failureRows.length+'レース】',
  '03-08-01 頭候補の選定漏れ：'+failureCounts.head+'件',
  '03-08-02 買い目の組み立て候補：頭候補には入ったが実着順3連単が保存買い目にない '+failureCounts.ticket+'件',
  '03-08-03 展示タイム評価のズレ：上位2艇を総合順位3位以下にした '+failureCounts.exhibition+'件',
  '03-08-04 ST評価のズレ：上位2艇を総合順位3位以下にした '+failureCounts.st+'件',
  '03-08-05 選手勝率評価のズレ：上位2艇を総合順位3位以下にした '+failureCounts.racer+'件',
  '03-08-06 モーター勝率評価のズレ：上位2艇を総合順位3位以下にした '+failureCounts.motor+'件',
  '03-08-07 コース勝率評価のズレ：上位2艇を総合順位3位以下にした '+failureCounts.course+'件',
  '03-08-08 進入コース評価のズレ：上位2艇を総合順位3位以下にした '+failureCounts.entry+'件',
  '※各項目は重複する原因候補です。予想時点の保存データが不足する項目は集計せず、AIの重み・保存済み予想・DBデータは変更しません。');
 // 03-08を検証画面の上部に独立表示し、長い画面を探し回らなくても見つけられるようにする。
 const failureQuickCard=document.createElement('section');
 failureQuickCard.id='auditFailureAnalysis';
 failureQuickCard.style.cssText='margin:10px 0 14px;padding:14px;border:2px solid #4b91c7;border-radius:14px;background:linear-gradient(145deg,#102f4a,#123b58);color:#f4f9ff;box-shadow:0 4px 14px rgba(0,0,0,.18)';
 const failureQuickTitle=document.createElement('div');
 failureQuickTitle.textContent='03-08｜AI予想の敗因分析';
 failureQuickTitle.style.cssText='font-size:17px;font-weight:900;line-height:1.35;color:#fff;margin-bottom:5px';
 const failureQuickIntro=document.createElement('div');
 failureQuickIntro.textContent='不的中レースを調べて、予想のどこにズレがあったかを8項目に分けて表示します。';
 failureQuickIntro.style.cssText='font-size:12px;line-height:1.55;color:#d7e9f8;margin-bottom:10px';
 const failureQuickTotal=document.createElement('div');
 failureQuickTotal.textContent='分析対象：'+failureRows.length+'レース（結果照合済み・不的中）';
 failureQuickTotal.style.cssText='font-size:13px;font-weight:850;color:#fff;background:#214c6b;border-radius:9px;padding:9px 10px;margin-bottom:9px';
 const failureQuickGrid=document.createElement('div');
 failureQuickGrid.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px';
 const failureQuickItems=[
  ['03-08-01','頭候補の選び方',failureCounts.head,'実際の1着艇がAIの頭候補に入っていなかった'],
  ['03-08-02','買い目の組み立て',failureCounts.ticket,'頭候補は合っていたが実際の3連単が買い目にない'],
  ['03-08-03','展示タイム',failureCounts.exhibition,'展示上位艇をAIが低く評価していた'],
  ['03-08-04','ST評価',failureCounts.st,'ST上位艇をAIが低く評価していた'],
  ['03-08-05','選手勝率',failureCounts.racer,'選手勝率上位艇をAIが低く評価していた'],
  ['03-08-06','モーター勝率',failureCounts.motor,'モーター勝率上位艇をAIが低く評価していた'],
  ['03-08-07','コース勝率',failureCounts.course,'コース勝率上位艇をAIが低く評価していた'],
  ['03-08-08','進入コース',failureCounts.entry,'進入コース成績上位艇をAIが低く評価していた']
 ];
 failureQuickItems.forEach(([number,label,count,description])=>{
  const tile=document.createElement('div');
  tile.style.cssText='min-width:0;padding:9px;border:1px solid #527b98;border-radius:10px;background:#0b263d';
  const tag=document.createElement('div');tag.textContent=number;tag.style.cssText='font-size:10px;font-weight:900;color:#9fd4ff;letter-spacing:.3px';
  const name=document.createElement('div');name.textContent=label;name.style.cssText='font-size:12px;font-weight:850;color:#fff;margin:3px 0';
  const value=document.createElement('div');value.textContent=count+'件';value.style.cssText='font-size:21px;font-weight:900;color:#fff;line-height:1.2;margin:3px 0';
  const desc=document.createElement('div');desc.textContent=description;desc.style.cssText='font-size:10px;line-height:1.45;color:#d1e2ef';
  tile.append(tag,name,value,desc);failureQuickGrid.append(tile);
 });
 const failureQuickNote=document.createElement('div');
 failureQuickNote.textContent='※同じレースが複数項目に数えられる場合があります。件数は原因の断定ではなく、見直す候補です。データ不足の項目は集計されません。';
 failureQuickNote.style.cssText='font-size:10px;line-height:1.5;color:#c7dced;margin-top:9px';
 const failureQuickButton=document.createElement('button');
 failureQuickButton.type='button';failureQuickButton.textContent='詳しい分析・該当レースを見る ↓';
 failureQuickButton.style.cssText='width:100%;margin-top:10px;padding:12px;border:0;border-radius:10px;background:#75c5ff;color:#08243b;font-size:13px;font-weight:900';
 failureQuickButton.addEventListener('click',()=>document.getElementById('auditFailureDetail')?.scrollIntoView({behavior:'smooth',block:'start'}));
 failureQuickCard.append(failureQuickTitle,failureQuickIntro,failureQuickTotal,failureQuickGrid,failureQuickNote,failureQuickButton);
 root.insertBefore(failureQuickCard,progressPanel.nextSibling);

 const featureDetails=document.createElement('details');featureDetails.open=true;featureDetails.style.cssText='width:100%';
 const featureSummary=document.createElement('summary');featureSummary.textContent='分析結果を表示・非表示';featureSummary.style.cssText='cursor:pointer;font-size:14px;font-weight:850;color:#17345f;padding:4px 2px 9px;line-height:1.4';
 const featureContent=document.createElement('div');featureContent.style.cssText='display:grid;gap:11px;margin-top:2px';
 const addSectionTitle=(label)=>{const el=document.createElement('div');el.textContent=label;el.style.cssText='font-size:13px;font-weight:850;color:#17345f;padding:7px 9px;background:#e8eff8;border-radius:8px';featureContent.append(el)};
 addSectionTitle('勝ち艇の特徴比較');
 const metricGrid=document.createElement('div');metricGrid.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px';
 featureLines.slice(1,8).filter(Boolean).forEach(line=>{
  const m=line.match(/^(.+?)：勝ち艇 (.+?)／他艇平均 (.+?)（(.+?)レース）$/);
  const card=document.createElement('div');card.style.cssText='min-width:0;padding:8px;border:1px solid #d7e1ee;border-radius:9px;background:#fff';
  const label=document.createElement('div');label.textContent=m?m[1]:line.split('：')[0];label.style.cssText='font-size:11px;font-weight:750;color:#64748b';
  const value=document.createElement('strong');value.textContent=m?m[2]:'データ不足';value.style.cssText='display:block;margin-top:3px;font-size:15px;line-height:1.25;color:#17345f';
  const sub=document.createElement('div');sub.textContent=m?'他艇平均 '+m[3]+' ・ '+m[4]+'レース':'';sub.style.cssText='margin-top:3px;font-size:10px;line-height:1.35;color:#64748b';
  card.append(label,value,sub);metricGrid.append(card);
 });
 featureContent.append(metricGrid);
 addSectionTitle('競艇場別・得意不得意');
 const venueFeatureGrid=document.createElement('div');venueFeatureGrid.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px';
 for(let i=0;i<featureLines.length;i++){
  const line=String(featureLines[i]||'');
  if(!/^場\d{2}：/.test(line))continue;
  const extra=String(featureLines[i+1]||'');
  const venueCode=line.match(/^場(\d{2})：/);const code=venueCode?(venueNames[Number(venueCode[1])]||('場'+venueCode[1])):'競艇場';
  const caution=line.match(/【[^】]+】/)?.[0]||'';
  const card=document.createElement('section');card.style.cssText='min-width:0;padding:8px;border:1px solid #d7e1ee;border-radius:9px;background:#fff;display:grid;gap:5px';
  const title=document.createElement('strong');title.textContent=code+' '+caution;title.style.cssText='font-size:12px;line-height:1.3;color:#17345f';
  const main=document.createElement('div');main.textContent=line.replace(/^場\d{2}：照合 /,'照合 ').replace(/【[^】]+】/,'').replace(/／/g,' ・ ');main.style.cssText='font-size:10px;line-height:1.5;color:#26364b;overflow-wrap:anywhere';
  const sub=document.createElement('div');sub.textContent=extra.trim();sub.style.cssText='padding-top:4px;border-top:1px solid #edf1f6;font-size:10px;line-height:1.5;color:#526176;overflow-wrap:anywhere';
  card.append(title,main,sub);venueFeatureGrid.append(card);
 }
 featureContent.append(venueFeatureGrid);
 const comparison=featureLines.filter(line=>line.startsWith('【現時点の比較】')||line.startsWith('3連単成績が')||line.startsWith('※'));
 if(comparison.length){const note=document.createElement('div');note.textContent=comparison.map(line=>String(line).replace(/\n/g,'\n')).join('\n');note.style.cssText='white-space:pre-wrap;padding:8px;border-radius:8px;background:#eef3f9;font-size:10px;line-height:1.5;color:#64748b';featureContent.append(note)}
 const missDetails=document.createElement('details');missDetails.style.cssText='border:1px solid #d7e1ee;border-radius:10px;background:#fff;padding:9px';
 const missSummary=document.createElement('summary');missSummary.textContent='頭候補を外したレースを見る　'+missedHeadItems.length+'件';missSummary.style.cssText='font-size:13px;font-weight:850;color:#17345f;cursor:pointer;line-height:1.45';
 const missBody=document.createElement('div');missBody.style.cssText='display:grid;gap:8px;margin-top:9px';
 const missWinners=document.createElement('div');missWinners.style.cssText='padding:8px 9px;border-radius:8px;background:#eef3f9;font-size:11px;line-height:1.5;color:#334155';
 missWinners.textContent='頭候補外の1着：'+missedHeadItems.length+'件 ／ 1着艇内訳 '+(missedWinnerSummary.length?missedWinnerSummary.join('・'):'なし');
 missBody.append(missWinners);
 const missGrid=document.createElement('div');missGrid.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px';
 const missPager=document.createElement('div');missPager.style.cssText='display:flex;grid-column:1/-1;align-items:center;justify-content:space-between;gap:8px;margin-top:2px';
 const missPageSize=20;let missPage=0;
 const renderMissPage=()=>{
  missGrid.replaceChildren();
  missedHeadItems.slice(missPage*missPageSize,(missPage+1)*missPageSize).forEach(item=>{
   const card=document.createElement('div');card.style.cssText='min-width:0;padding:8px;border:1px solid #dbe3ef;border-radius:8px;background:#f8fafc;display:grid;gap:4px';
   const venue=document.createElement('strong');venue.textContent=(venueNames[Number(item.venue_code)]||('場'+item.venue_code))+' '+item.race_no+'R';venue.style.cssText='font-size:12px;line-height:1.3;color:#17345f';
   const winner=document.createElement('div');winner.textContent='実際の1着 '+item.actual_order[0]+'号艇';winner.style.cssText='font-size:12px;font-weight:850;color:#9a4d00';
   const heads=document.createElement('div');heads.textContent='頭候補 '+(Array.isArray(item.predicted_heads)?item.predicted_heads.join('・')+'号艇':'未記録');heads.style.cssText='font-size:10px;line-height:1.35;color:#526176;overflow-wrap:anywhere';
   const combo=document.createElement('div');combo.textContent='3連単 '+item.actual_order.slice(0,3).join('-');combo.style.cssText='font-size:11px;font-weight:800;color:#334155';
   card.append(venue,winner,heads,combo);missGrid.append(card);
  });
  missPager.replaceChildren();
  const pages=Math.max(1,Math.ceil(missedHeadItems.length/missPageSize));
  const pageButton=(label,disabled,handler)=>{const b=document.createElement('button');b.type='button';b.textContent=label;b.disabled=disabled;b.style.cssText='padding:7px 12px;border:1px solid #d7e1ee;border-radius:8px;background:#fff;color:#17345f;font-size:11px;font-weight:750';b.addEventListener('click',handler);return b;};
  const label=document.createElement('span');label.textContent=(missPage+1)+' / '+pages+'ページ　'+missedHeadItems.length+'件';label.style.cssText='font-size:11px;color:#64748b';
  missPager.append(pageButton('前へ',missPage===0,()=>{missPage--;renderMissPage();}),label,pageButton('次へ',missPage>=pages-1,()=>{missPage++;renderMissPage();}));
  missPager.hidden=missedHeadItems.length<=missPageSize;
 };
 renderMissPage();missBody.append(missGrid,missPager);missDetails.append(missSummary,missBody);featureContent.append(missDetails);
 featureDetails.append(featureSummary,featureContent);featurePanel.append(featureDetails);
 featurePanel.style.setProperty('background','#f8fafc','important');featurePanel.style.setProperty('color','#172033','important');featureSummary.style.setProperty('color','#17345f','important');
 const featureNote=document.createElement('p');featureNote.textContent='照合済みレースに保存された6艇の予想時点データを比較します。展示タイム・STなどの入力が不足する場合は集計対象外です。少数データは参考値であり、AIの重みは自動変更しません。';featureNote.style.cssText='font-size:12px;color:#64748b;line-height:1.5;margin:10px 0 0';featurePanel.append(featureNote);root.append(featurePanel);
 const aiHitRows=evaluated.map(item=>({item,payout:actualTrifecta(item)})).filter(x=>x.item.rideside_hit===true);
 const hitHeading=document.createElement('h3');hitHeading.textContent='AI予想 的中一覧';hitHeading.style.margin='16px 0 8px';hitHeading.id='auditHits';root.append(hitHeading);
 const hitNote=document.createElement('p');hitNote.textContent='的中レースだけをまとめています。2列表示で20件ずつ確認できます。';hitNote.style.cssText='font-size:12px;color:#64748b;margin:0 0 8px';root.append(hitNote);
 const hitDetails=document.createElement('details');hitDetails.style.cssText='margin:8px 0 14px;border:1px solid #bbebcc;border-radius:12px;background:#f0fdf4;padding:10px 12px';
 const hitSummary=document.createElement('summary');hitSummary.textContent='的中したレースを見る　'+aiHitRows.length+'件';hitSummary.style.cssText='cursor:pointer;font-weight:800;color:#166534;line-height:1.5;padding:3px 0';
 const hitList=document.createElement('div');hitList.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;margin-top:10px;align-items:stretch';
 const hitPager=document.createElement('div');hitPager.style.cssText='grid-column:1/-1;display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:4px';
 const hitPageSize=20;let hitPage=0;
 const renderHitPage=()=>{
  hitList.replaceChildren();
  if(!aiHitRows.length){const empty=document.createElement('div');empty.textContent='この日のAI予想的中はまだありません。';empty.style.cssText='grid-column:1/-1;padding:11px;border-radius:9px;background:#fff;color:#64748b;font-size:13px';hitList.append(empty);}
  aiHitRows.slice(hitPage*hitPageSize,(hitPage+1)*hitPageSize).forEach(({item,payout})=>{
   const card=document.createElement('div');card.style.cssText='display:flex;flex-direction:column;justify-content:space-between;gap:5px;min-width:0;padding:8px;border:1px solid #bbebcc;border-radius:9px;background:#fff';
   const top=document.createElement('div');top.style.cssText='display:flex;align-items:flex-start;justify-content:space-between;gap:3px;min-width:0';
   const title=document.createElement('strong');title.textContent=(venueMap[Number(item.venue_code)]||('場'+item.venue_code))+' '+item.race_no+'R';title.style.cssText='font-size:12px;line-height:1.3;color:#172033;overflow-wrap:anywhere';
   const combo=document.createElement('strong');combo.textContent=payout?.combo||(Array.isArray(item.actual_order)?item.actual_order.slice(0,3).join('-'):'—');combo.style.cssText='font-size:13px;line-height:1.3;color:#166534;white-space:nowrap';
   top.append(title,combo);
   const payoutLine=document.createElement('div');payoutLine.textContent=payout?payout.payout.toLocaleString('ja-JP')+'円 · '+payout.odds.toFixed(1)+'倍':'払戻未取得';payoutLine.style.cssText='font-size:11px;line-height:1.35;font-weight:700;color:#475569';
   const heads=document.createElement('div');heads.textContent='頭候補 '+(Array.isArray(item.predicted_heads)?item.predicted_heads.join('・')+'号艇':'未記録');heads.style.cssText='font-size:10px;line-height:1.35;color:#64748b';
   card.append(top,payoutLine,heads);hitList.append(card);
  });
  hitPager.replaceChildren();const totalPages=Math.max(1,Math.ceil(aiHitRows.length/hitPageSize));
  const makePageButton=(label,disabled,change)=>{const b=document.createElement('button');b.type='button';b.textContent=label;b.disabled=disabled;b.style.cssText='padding:8px 14px;border:1px solid #bbebcc;border-radius:8px;background:#fff;color:#166534;font-weight:700';b.addEventListener('click',change);return b;};
  const prev=makePageButton('前へ',hitPage===0,()=>{hitPage--;renderHitPage();});
  const next=makePageButton('次へ',hitPage>=totalPages-1,()=>{hitPage++;renderHitPage();});
  const pageLabel=document.createElement('span');pageLabel.textContent=(hitPage+1)+' / '+totalPages+'ページ　'+aiHitRows.length+'件';pageLabel.style.cssText='font-size:12px;color:#64748b';
  hitPager.append(prev,pageLabel,next);if(aiHitRows.length>hitPageSize)hitList.append(hitPager);
 };
 hitDetails.append(hitSummary,hitList);root.append(hitDetails);renderHitPage();
 const manboats=evaluated.map(item=>({item,payout:actualTrifecta(item)})).filter(x=>x.payout&&x.payout.payout>=10000).sort((a,b)=>b.payout.payout-a.payout.payout);
 const manboatHeading=document.createElement('h3');manboatHeading.textContent='万舟一覧';manboatHeading.style.margin='16px 0 8px';manboatHeading.id='auditJackpots';root.append(manboatHeading);
 const manboatNote=document.createElement('p');manboatNote.textContent='照合済みレースのうち、3連単払戻金が10,000円以上の結果を表示します。';manboatNote.style.cssText='font-size:12px;color:#64748b;margin:0 0 8px';root.append(manboatNote);
 const aiJackpots=manboats.filter(x=>x.item.rideside_hit===true);
 const allJackpotList=document.createElement('div');allJackpotList.style.cssText='display:grid;gap:7px;margin:10px 0 12px';
 const aiJackpotList=document.createElement('div');aiJackpotList.style.cssText='display:grid;gap:7px;margin:10px 0 12px';
 const renderJackpotCards=(list,rows,emptyText)=>{
  list.replaceChildren();
  list.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;margin-top:10px;align-items:stretch';
  if(!rows.length){const empty=document.createElement('div');empty.textContent=emptyText;empty.style.cssText='grid-column:1/-1;padding:12px;border:1px solid #dbe3ef;border-radius:10px;background:#fff;color:#64748b;font-size:13px';list.append(empty);return;}
  rows.forEach(({item,payout})=>{
   const card=document.createElement('div');card.style.cssText='display:flex;flex-direction:column;gap:5px;min-width:0;padding:8px;border:1px solid #f1d6a5;border-radius:10px;background:#fffaf0';
   const top=document.createElement('div');top.style.cssText='display:flex;align-items:center;justify-content:space-between;gap:4px;min-width:0';
   const title=document.createElement('strong');title.textContent=(venueMap[Number(item.venue_code)]||('場'+item.venue_code))+' '+item.race_no+'R';title.style.cssText='font-size:12px;line-height:1.3;color:#172033;overflow-wrap:anywhere';
   const tag=document.createElement('span');tag.textContent='万舟';tag.style.cssText='flex:0 0 auto;font-size:10px;font-weight:850;color:#9a4d00;background:#ffedc7;border-radius:5px;padding:3px 5px';
   top.append(title,tag);
   const combo=document.createElement('strong');combo.textContent=payout.combo;combo.style.cssText='font-size:14px;line-height:1.3;letter-spacing:.2px;color:#854300';
   const amount=document.createElement('div');amount.textContent=payout.payout.toLocaleString('ja-JP')+'円';amount.style.cssText='font-size:13px;line-height:1.3;font-weight:850;color:#9a4d00';
   const odds=document.createElement('div');odds.textContent=payout.odds.toFixed(1)+'倍'+(payout.popularity?' · '+payout.popularity+'番人気':' · 人気順位未取得');odds.style.cssText='font-size:10px;line-height:1.35;color:#78624b;overflow-wrap:anywhere';
   card.append(top,combo,amount,odds);
   if(item.rideside_hit===true){const aiTag=document.createElement('div');aiTag.textContent='★ AI予想的中';aiTag.style.cssText='margin-top:2px;padding:4px 6px;border-radius:6px;background:#dcfce7;color:#166534;font-size:10px;font-weight:900;text-align:center';card.append(aiTag);}
   list.append(card);
  });
 };
 renderJackpotCards(allJackpotList,manboats,'この日の照合済みレースに万舟はありません。');
 renderJackpotCards(aiJackpotList,aiJackpots,'AI予想で的中した万舟はありません。');
 const manboatDetails=document.createElement('details');manboatDetails.style.cssText='margin:8px 0 14px;border:1px solid #f1d6a5;border-radius:12px;background:#fffaf0;padding:10px 12px';
 const manboatSummary=document.createElement('summary');manboatSummary.textContent='万舟一覧を開く（AI的中 '+aiJackpots.length+'件）';manboatSummary.style.cssText='cursor:pointer;font-weight:800;color:#9a4d00;line-height:1.5';
 const tabs=document.createElement('div');tabs.style.cssText='display:grid;grid-template-columns:1fr 1fr;gap:7px;margin-top:10px';
 const allTab=document.createElement('button');allTab.type='button';allTab.textContent='全万舟 '+manboats.length+'件';allTab.style.cssText='min-height:42px;border:0;border-radius:9px;padding:8px;background:#e8eef8;color:#244477;font-weight:800';
 const aiTab=document.createElement('button');aiTab.type='button';aiTab.textContent='AI的中 '+aiJackpots.length+'件';aiTab.style.cssText='min-height:42px;border:0;border-radius:9px;padding:8px;background:#166534;color:#fff;font-weight:800';
 const allPane=document.createElement('div');allPane.append(allJackpotList);
 const aiPane=document.createElement('div');aiPane.append(aiJackpotList);aiPane.hidden=false;allPane.hidden=true;
 const showAllJackpots=()=>{allPane.hidden=false;aiPane.hidden=true;allTab.style.background='#244477';allTab.style.color='#fff';aiTab.style.background='#e8eef8';aiTab.style.color='#244477';};
 const showAiJackpots=()=>{allPane.hidden=true;aiPane.hidden=false;aiTab.style.background='#166534';aiTab.style.color='#fff';allTab.style.background='#e8eef8';allTab.style.color='#244477';};
 allTab.addEventListener('click',showAllJackpots);aiTab.addEventListener('click',showAiJackpots);
 tabs.append(allTab,aiTab);manboatDetails.append(manboatSummary,tabs,allPane,aiPane);root.append(manboatDetails);
 const pendingItems=items.filter(item=>item.state!=='evaluated'&&item.state!=='not_started'&&item.state!=='cancelled');
 const pendingHeading=document.createElement('h3');pendingHeading.textContent='未照合レース一覧（'+pendingItems.length+'件）';pendingHeading.style.margin='16px 0 8px';pendingHeading.id='auditPending';root.append(pendingHeading);
 const pendingNote=document.createElement('p');pendingNote.textContent='結果待ち・結果未取得・保存済み照合待ちを分けて表示します。開催前のレースは除外しています。未照合は不的中として扱いません。';pendingNote.style.cssText='font-size:12px;color:#64748b;line-height:1.5;margin:0 0 8px';root.append(pendingNote);
 const pendingDetails=document.createElement('details');
 pendingDetails.style.cssText='margin:8px 0 12px;border:1px solid #dbe3ef;border-radius:12px;background:#f8fafc;padding:10px 12px';
 const pendingSummary=document.createElement('summary');
 pendingSummary.textContent='未照合レースを表示（'+pendingItems.length+'件）';
 pendingSummary.style.cssText='cursor:pointer;font-weight:800;color:#244477;line-height:1.5';
 const pendingList=document.createElement('div');pendingList.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;margin:10px 0 4px;align-items:stretch';
 const pendingStateLabel={cancelled:'中止（集計対象外）',waiting_result:'結果待ち',result_unavailable:'結果未取得',result_saved_waiting:'保存済み・照合待ち',result_unrecognized:'結果確認中',race_status_unknown:'開催状況確認中',schedule_unknown:'時刻未取得',on_sale:'発売中',in_race:'レース中'};
 const pendingPageSize=20;let pendingPage=0;
 const pendingPager=document.createElement('div');pendingPager.style.cssText='grid-column:1/-1;display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:4px';
 const renderPendingBatch=()=>{
  pendingList.replaceChildren();
  const batch=pendingItems.slice(pendingPage*pendingPageSize,(pendingPage+1)*pendingPageSize);
  batch.forEach(item=>{
   const card=document.createElement('div');card.style.cssText='display:flex;flex-direction:column;gap:5px;min-width:0;padding:8px;border:1px solid #dbe3ef;border-radius:10px;background:#fff';
   const top=document.createElement('div');top.style.cssText='display:flex;align-items:flex-start;justify-content:space-between;gap:4px;min-width:0';
   const title=document.createElement('strong');title.textContent=(venueMap[Number(item.venue_code)]||('場'+item.venue_code))+' '+item.race_no+'R';title.style.cssText='font-size:12px;line-height:1.3;color:#172033;overflow-wrap:anywhere';
   const state=document.createElement('span');state.textContent=pendingStateLabel[item.state]||item.state||'未確定';state.style.cssText='flex:0 0 auto;font-size:10px;line-height:1.25;font-weight:850;color:'+(item.state==='result_saved_waiting'?'#9a5b13':'#b45309')+';background:#fff2d9;border-radius:5px;padding:3px 5px;max-width:100%;overflow-wrap:anywhere';
   top.append(title,state);
   const detail=document.createElement('div');detail.textContent='頭候補 '+(Array.isArray(item.predicted_heads)?item.predicted_heads.join(','):'—')+'号艇';detail.style.cssText='font-size:11px;line-height:1.35;color:#64748b';
   const source=document.createElement('div');source.textContent=item.actual_order&&item.actual_order.length?'実着 '+item.actual_order.join('-')+' ／ 照合待ち':'実着順 未取得'+(item.result_source?' · '+item.result_source:'');source.style.cssText='font-size:10px;line-height:1.35;color:#64748b;overflow-wrap:anywhere';
   card.append(top,detail,source);
   const manualBox=document.createElement('details');
   manualBox.style.cssText='margin-top:5px;padding:7px;border:1px solid #e6c98f;border-radius:8px;background:#fffaf0';
   const manualSummary=document.createElement('summary');
   manualSummary.textContent='公式結果を手動登録';
   manualSummary.style.cssText='cursor:pointer;font-size:11px;font-weight:850;color:#8a4b08';
   const manualNote=document.createElement('p');
   manualNote.textContent='BOATRACE/BOATERSで確定結果を確認して入力してください。頭候補は実着順ではありません。';
   manualNote.style.cssText='font-size:10px;line-height:1.4;color:#785b36;margin:6px 0';
   const manualCombo=document.createElement('input');manualCombo.type='text';manualCombo.inputMode='numeric';manualCombo.autocomplete='off';manualCombo.placeholder='3連単の確定着順 例 1-2-3';manualCombo.maxLength=5;
   const manualPayout=document.createElement('input');manualPayout.type='number';manualPayout.inputMode='numeric';manualPayout.min='1';manualPayout.step='1';manualPayout.placeholder='払戻金（100円あたり・円）';
   const manualPopularity=document.createElement('input');manualPopularity.type='number';manualPopularity.inputMode='numeric';manualPopularity.min='1';manualPopularity.max='120';manualPopularity.step='1';manualPopularity.placeholder='人気順位（1〜120）';
   [manualCombo,manualPayout,manualPopularity].forEach(input=>{input.style.cssText='box-sizing:border-box;width:100%;min-height:38px;margin:4px 0;padding:8px;border:1px solid #cbd5e1;border-radius:7px;background:#fff;color:#172033;font-size:13px'});
   const manualSave=document.createElement('button');manualSave.type='button';manualSave.textContent='確認して結果を保存・照合';manualSave.style.cssText='width:100%;min-height:40px;margin-top:5px;padding:8px;border:0;border-radius:8px;background:#8a4b08;color:#fff;font-size:12px;font-weight:850';
   const manualStatus=document.createElement('div');manualStatus.setAttribute('role','status');manualStatus.style.cssText='font-size:11px;line-height:1.4;color:#475569;margin-top:5px';
   manualSave.addEventListener('click',async()=>{
    const combo=manualCombo.value.trim().replace(/[－−ー]/g,'-').replace(/\s+/g,'');
    const payout=Number(manualPayout.value),popularity=Number(manualPopularity.value);
    if(!/^([1-6])-([1-6])-([1-6])$/.test(combo)||new Set(combo.split('-')).size!==3){manualStatus.textContent='3連単の確定着順を「1-2-3」の形式で入力してください。';return;}
    if(!Number.isInteger(payout)||payout<=0||!Number.isInteger(popularity)||popularity<1||popularity>120){manualStatus.textContent='払戻金と人気順位を正しく入力してください。';return;}
    if(!confirm((venueMap[Number(item.venue_code)]||('場'+item.venue_code))+' '+item.race_no+'R の確定結果 '+combo+'／'+payout.toLocaleString('ja-JP')+'円／'+popularity+'番人気 を保存します。公式結果を確認済みですか？'))return;
    manualSave.disabled=true;manualSave.textContent='保存・照合中…';manualStatus.textContent='公式結果を保存しています…';
    try{
     const raceDate=String(item.race_date||'').replace(/-/g,'');
     if(!/^\d{8}$/.test(raceDate))throw new Error('対象日を特定できません。日付を確認してください。');
     const response=await fetch('/api/result/safari-import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({date:raceDate,venue:Number(item.venue_code),race_no:Number(item.race_no),combination:combo,payout,popularity})});
     const data=await response.json();
     if(!response.ok||!data.result_saved)throw new Error(data.detail||'結果を保存できませんでした。');
     manualStatus.textContent='結果を保存しました。照合状況を再読込します…';
     manualSave.textContent='保存済み';
     if(typeof window.loadPredictionAudit==='function')await window.loadPredictionAudit();
     else manualStatus.textContent='結果は保存済みです。画面を更新して照合状況を確認してください。';
    }catch(error){manualStatus.textContent='登録エラー：'+(error.message||String(error));manualSave.disabled=false;manualSave.textContent='確認して結果を保存・照合';}
   });
   manualBox.append(manualSummary,manualNote,manualCombo,manualPayout,manualPopularity,manualSave,manualStatus);
   card.append(manualBox);pendingList.append(card);
  });
  pendingPager.replaceChildren();
  const totalPages=Math.max(1,Math.ceil(pendingItems.length/pendingPageSize));
  const pageLabel=document.createElement('span');pageLabel.textContent=(pendingPage+1)+' / '+totalPages+'ページ';pageLabel.style.cssText='font-size:12px;color:#64748b';
  const makePendingPageButton=(label,disabled,change)=>{const button=document.createElement('button');button.type='button';button.textContent=label;button.disabled=disabled;button.style.cssText='padding:8px 12px;border:1px solid #cbd5e1;border-radius:8px;background:#e8eef8;color:#244477;font-weight:800';button.addEventListener('click',()=>{change();renderPendingBatch()});return button};
  pendingPager.append(makePendingPageButton('前へ',pendingPage===0,()=>pendingPage--),pageLabel,makePendingPageButton('次へ',pendingPage>=totalPages-1,()=>pendingPage++));
  pendingPager.hidden=pendingItems.length<=pendingPageSize;
  morePendingButton.hidden=true;
  if(!pendingPager.hidden)pendingList.append(pendingPager);
 };
 const morePendingButton=document.createElement('button');morePendingButton.type='button';morePendingButton.style.cssText='width:100%;margin-top:8px;padding:11px;border:1px solid #cbd5e1;border-radius:9px;background:#e8eef8;color:#244477;font-weight:800';
 morePendingButton.addEventListener('click',renderPendingBatch);
 if(!pendingItems.length){const empty=document.createElement('div');empty.textContent='未照合レースはありません。';empty.style.cssText='padding:12px;border:1px solid #bbdfc7;border-radius:10px;background:#f0fdf4;color:#166534;font-size:13px';pendingList.append(empty);morePendingButton.hidden=true;}
 else renderPendingBatch();
 pendingDetails.append(pendingSummary,pendingList);
 root.append(pendingDetails);
 const detailHeading=document.createElement('h3');detailHeading.textContent='競艇場別・全レース照合状況';detailHeading.style.margin='14px 0 8px';detailHeading.id='auditVenueStatus';root.append(detailHeading);
 const list=document.createElement('div');list.className='audit-venue-list';
 const venueGroups=new Map();
 items.sort((a,b)=>Number(a.venue_code)-Number(b.venue_code)||Number(a.race_no)-Number(b.race_no)).forEach(item=>{
  const key=String(item.venue_code);
  if(!venueGroups.has(key))venueGroups.set(key,[]);
  venueGroups.get(key).push(item);
 });
 venueGroups.forEach((venueItems,venueCode)=>{
  const venueGroup=document.createElement('details');venueGroup.className='audit-venue-group';
  const venueSummary=document.createElement('summary');venueSummary.className='audit-venue-summary';
  const venueTitle=document.createElement('strong');venueTitle.className='audit-venue-title';venueTitle.textContent=venueMap[Number(venueCode)]||('場'+venueCode);
  const venueCount=document.createElement('span');venueCount.className='audit-venue-count';venueCount.textContent=venueItems.length+'レース';
  const venueHits=venueItems.filter(x=>x.state==='evaluated'&&x.rideside_hit===true).length;
  const venueEvaluated=venueItems.filter(x=>x.state==='evaluated').length;
  const venueResult=document.createElement('span');venueResult.className='audit-venue-result';venueResult.textContent=venueEvaluated?('的中 '+venueHits+'/'+venueEvaluated):'結果待ち';
  const venueChevron=document.createElement('span');venueChevron.className='audit-venue-chevron';venueChevron.textContent='›';
  venueSummary.append(venueTitle,venueCount,venueResult,venueChevron);venueGroup.append(venueSummary);
  const raceList=document.createElement('div');raceList.className='audit-race-list audit-race-list-nested';
  venueItems.forEach(item=>{
   const payout=actualTrifecta(item);
   const statusText=item.state==='evaluated'?(item.rideside_hit===true?'3連単的中':'照合済み・不的中'):(item.state==='not_started'?'開催前':item.state==='waiting_result'?'結果待ち':item.state==='result_saved_waiting'?'照合待ち':'未確定');
   const hit=item.state==='evaluated'&&item.rideside_hit===true;
   const row=document.createElement('details');row.className='audit-race-row'+(hit?' is-hit':'');
   const summary=document.createElement('summary');summary.className='audit-race-summary';
   const title=document.createElement('strong');title.className='audit-race-title';title.textContent=item.race_no+'R';
   const heads=document.createElement('span');heads.className='audit-race-heads';heads.textContent='頭 '+(Array.isArray(item.predicted_heads)?item.predicted_heads.join(','):'—');
   const status=document.createElement('span');status.className='audit-race-status '+(hit?'hit':item.state==='evaluated'?'miss':'pending');status.textContent=statusText;
   const chevron=document.createElement('span');chevron.className='audit-race-chevron';chevron.textContent='›';
   summary.append(title,heads,status,chevron);row.append(summary);
   const body=document.createElement('div');body.className='audit-race-detail';
   const actual=document.createElement('div');actual.textContent='実着：'+(item.actual_order?item.actual_order.join('-'):'結果待ち');
   const payoutLine=document.createElement('div');payoutLine.textContent=payout?'3連単：'+payout.combo+' ／ '+payout.odds.toFixed(1)+'倍（'+payout.payout.toLocaleString('ja-JP')+'円/100円）'+(payout.popularity?' ／ '+payout.popularity+'番人気':' ／ 人気順位未取得'):'払戻：未取得';
   body.append(actual,payoutLine);
   if(payout&&!payout.popularity){
    const popularityButton=document.createElement('button');popularityButton.type='button';popularityButton.textContent='BOATERSで人気順位を確認';popularityButton.className='audit-popularity-button';
    popularityButton.addEventListener('click',()=>{const date=String(item.race_date||selectedDate).replaceAll('-','');const slugMap={1:'kiryu',2:'toda',3:'edogawa',4:'heiwajima',5:'tamagawa',6:'hamanako',7:'gamagori',8:'tokoname',9:'tsu',10:'mikuni',11:'biwako',12:'suminoe',13:'amagasaki',14:'naruto',15:'marugame',16:'kojima',17:'miyajima',18:'tokuyama',19:'shimonoseki',20:'wakamatsu',21:'ashiya',22:'fukuoka',23:'karatsu',24:'omura'};const slug=slugMap[Number(item.venue_code)];if(!slug){alert('競艇場を特定できません。');return;}const url='https://boaters-boatrace.com/race/'+slug+'/'+date.slice(0,4)+'-'+date.slice(4,6)+'-'+date.slice(6,8)+'/'+Number(item.race_no)+'R/race-result';window.location.href=url;});
    body.append(popularityButton);
   }
   row.append(body);raceList.append(row);
  });
  venueGroup.append(raceList);list.append(venueGroup);
 });
 root.append(list);
 const note=document.createElement('p');note.textContent='集計対象：'+selectedDate+'。的中率は結果照合済みのレースだけを分母にしています。実購入の回収率とは別のAI予想成績です。';note.style.cssText='font-size:12px;color:#64748b;margin:10px 0';root.append(note);
}
const autoPredictionStatusRequests=new Map();
async function getAutoPredictionStatusData(date=''){
 const day=String(date||localDateString()).replaceAll('-','');
 const key=day;
 if(autoPredictionStatusRequests.has(key))return autoPredictionStatusRequests.get(key);
 const request=(async()=>{
  const response=await fetch('/api/auto-prediction/status?date='+encodeURIComponent(day),{cache:'no-store'});
  const data=await response.json().catch(()=>({}));
  if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
  return data;
 })();
 autoPredictionStatusRequests.set(key,request);
 try{return await request;}finally{if(autoPredictionStatusRequests.get(key)===request)autoPredictionStatusRequests.delete(key);}
}
async function refreshAutoPredictionStatus(){
 const el=document.getElementById('autoPredictionStatus');if(!el)return;
 const autoStatusVenueNames={1:'桐生',2:'戸田',3:'江戸川',4:'平和島',5:'多摩川',6:'浜名湖',7:'蒲郡',8:'常滑',9:'津',10:'三国',11:'びわこ',12:'住之江',13:'尼崎',14:'鳴門',15:'丸亀',16:'児島',17:'宮島',18:'徳山',19:'下関',20:'若松',21:'芦屋',22:'福岡',23:'唐津',24:'大村'};
 const autoStatusVenueLabel=(value)=>{
  const code=Number(String(value??'').trim());
  return autoStatusVenueNames[code]||('会場コード'+String(value??'不明'));
 };
 el.style.setProperty('color','#eaf2ff','important');
 el.style.setProperty('background','#07182b','important');
 el.style.setProperty('border-radius','10px','important');
 el.textContent='サーバーの自動AI予想保存状況を確認中…';
 try{
  const statusDate=(document.getElementById('auditDate')?.value||localDateString()).replaceAll('-','');
  const d=await getAutoPredictionStatusData(statusDate);
  let modelWait=null,modelWaitError='';
  try{
   const waitResponse=await fetch('/api/verification/model-race/waiting-status',{cache:'no-store',headers:{Accept:'application/json'}});
   if(!waitResponse.ok)throw new Error('HTTP '+waitResponse.status);
   modelWait=await waitResponse.json();
  }catch(waitError){modelWaitError=waitError?.message||String(waitError);}
  const daily=d.daily_database_counts||{};
   const coverage=d.daily_data_coverage||{};
  const time=value=>value?new Date(value).toLocaleString('ja-JP',{timeZone:'Asia/Tokyo'}):'未取得';
  const errors=Array.isArray(d.errors)?d.errors:[];
  const venues=Array.isArray(d.venue_progress)?d.venue_progress:[];
  const totalVenues=Number(d.venues_total)||0;
  const checkedVenues=Number(d.venues_checked)||0;
  const progress=totalVenues>0?Math.max(0,Math.min(100,Math.round(checkedVenues/totalVenues*100))):0;
  const progressPercent=document.getElementById('autoProgressPercent');
  const progressBar=document.getElementById('autoProgressBar');
  const progressSummary=document.getElementById('autoProgressSummary');
  const progressCounts=document.getElementById('autoProgressCounts');
  if(progressPercent)progressPercent.textContent=totalVenues>0?progress+'%':'—%';
  if(progressBar)progressBar.style.width=progress+'%';
  if(progressSummary)progressSummary.textContent=totalVenues>0
    ?(d.running?'巡回中：':'最終巡回：')+checkedVenues+' / '+totalVenues+' 開催場を確認'
    :'開催場情報を待っています。';
  if(progressCounts)progressCounts.textContent='今回新規 '+(d.predictions_saved||0)+'件 ／ DB保存 '+(daily.predictions_saved??'—')+'件 ／ 結果照合 '+(daily.evaluated??'—')+'件 ／ 未照合 '+(daily.awaiting_evaluation??'—')+'件';
  const lines=[
   '【4モデル独立保存・5分ごとの不足確認】',
   ...(modelWait?[
    '確認worker：'+(modelWait.date?(modelWait.running?'稼働中':'停止・待機'):'起動確認中（初回確認待ち）'),
    '対象日：'+(modelWait.date||'未取得'),
    '最終確認：'+time(modelWait.last_check),
    '今回確認：'+(modelWait.checked??0)+'レース',
    '今回保存：'+(modelWait.saved??0)+'レース',
    '未保存対象：'+(modelWait.remaining??0)+'レース',
    '展示・ST未公開待ち：'+(modelWait.waiting_preview??0)+'レース',
    '公式コース履歴不足：'+(modelWait.waiting_history??0)+'レース'
   ]:['4モデル確認worker：状態取得失敗（'+modelWaitError+'）']),
   '',
   '状態：'+(d.running?'自動AI予想を巡回中':'待機中（次回巡回待ち）'),
   '対象日：'+(d.date||'未取得'),
   '最終巡回：'+time(d.last_scan_at),
   '確認した開催場：'+(d.venues_checked||0)+'場（終了 '+(d.closed_venues_included||0)+'場を含む）',
   '全レース台帳：'+(d.race_items_seen||0)+'レース（終了・締切後も含む）',
   '締切前・予想取得対象：'+(d.scheduled_races_found||0)+'レース',
   'AI予想を新規保存：'+(d.predictions_saved||0)+'レース',
   '保存済みのため重複回避：'+(d.already_saved||0)+'レース',
   '展示・出走データ待ち：'+(d.waiting_preview||0)+'レース',
   '締切経過（台帳には記録）：'+(d.past_deadline_races_recorded||0)+'レース',
   '締切時刻不明（台帳には記録）：'+(d.missing_deadline_races||0)+'レース',
   '結果取得済みレース：'+(d.completed_races_seen||0)+'レース',
   '今回の結果取得・自動照合：'+(d.results_fetched||0)+'レース',
   'DB上の当日保存予想：'+(daily.predictions_saved??'未取得')+'レース（自動保存 '+(daily.auto_predictions_saved??'未取得')+'）',
   'DB上の当日結果保存：'+(daily.results_saved??'未取得')+'レース',
   'DB上の当日結果照合：'+(daily.evaluated??'未取得')+'レース／未照合 '+(daily.awaiting_evaluation??'未取得')+'レース',
   '当日RIDE SIDE 3連単：'+(daily.rideside_hits??'未取得')+'件（'+(daily.rideside_hit_rate==null?'—':daily.rideside_hit_rate+'%')+'）',
    '',
    '【予想・結果・オッズの紐付け監査】',
    '監査状態：'+(coverage.enabled===true?'取得成功':coverage.error?'取得エラー':'監査データ未取得'),
    ...(coverage.error?['監査エラー詳細：'+coverage.error]:[]),
    '予想保存：'+(coverage.predictions??'未取得')+'レース（自動 '+(coverage.auto_predictions??'未取得')+'）',
    '結果保存：'+(coverage.results??'未取得')+'レース／予想なし結果 '+(coverage.results_without_prediction??'未取得')+'レース',
    '予想あり・結果なし：'+(coverage.predictions_without_result??'未取得')+'レース',
    '結果あり・未照合：'+(coverage.results_without_evaluation??'未取得')+'レース',
    'オッズ保存スナップショット：'+(coverage.odds_snapshots??'未取得')+'レース',
    'オッズ取得成功：'+(coverage.odds_success??'未取得')+'／取得試行 '+(coverage.odds_attempted??'未取得')+'回',
    'T-10分：成功 '+(coverage.odds_t10_success??'未取得')+'／試行 '+(coverage.odds_t10_attempted??'未取得')+'回',
    'T-5分：成功 '+(coverage.odds_t5_success??'未取得')+'／試行 '+(coverage.odds_t5_attempted??'未取得')+'回',
    ...((coverage.odds_failures||[]).length?['【直近のオッズ取得失敗】',...coverage.odds_failures.slice(0,5).map(x=>autoStatusVenueLabel(x.venue_code)+' '+x.race_no+'R：'+x.source+'／'+(x.error||'原因不明')+'（'+(x.odds_count||0)+'/120点）')]:[]),
   '最終結果確認：'+time(d.last_result_check_at),
   '',
   '【会場別の進捗】'
  ];
  if(venues.length){
   venues.forEach(v=>{
    const label=(v.name&&v.name!=='場'+v.venue)?v.name:autoStatusVenueLabel(v.venue);
    lines.push(label+'：対象 '+(v.races||0)+'R／新規保存 '+(v.saved||0)+'／保存済 '+(v.already_saved||0)+'／展示待ち '+(v.waiting_preview||0)+'／結果確定 '+(v.result_skipped||0));
   });
  }else{
   lines.push('会場別データは巡回完了後に表示されます。');
  }
  if(errors.length)lines.push('','【直近のエラー】',...errors.slice(-5));
  else lines.push('','エラー：なし');
  el.textContent=lines.join('\n');
 }catch(error){el.textContent='自動AI予想状況を取得できません：'+String(error)}
}
function renderAnalysisBars(id,items,labelOf,valueOf,metaOf){
 const root=document.getElementById(id);if(!root)return;
 root.replaceChildren();
 if(!items||!items.length){const empty=document.createElement('div');empty.className='analysis-empty';empty.textContent='集計対象データがありません。';root.appendChild(empty);return;}
 items.forEach(item=>{
  const value=Number(valueOf(item));
  const row=document.createElement('div');row.className='analysis-bar-row';
  const name=document.createElement('div');name.className='analysis-bar-name';name.textContent=labelOf(item);
  const track=document.createElement('div');track.className='analysis-bar-track';
  const fill=document.createElement('div');fill.className='analysis-bar-fill';fill.style.width=(Number.isFinite(value)?Math.max(0,Math.min(100,value)):0)+'%';
  track.appendChild(fill);
  const number=document.createElement('div');number.className='analysis-bar-value';number.textContent=Number.isFinite(value)?value.toFixed(1)+'%':'—';
  row.append(name,track,number);
  const meta=document.createElement('div');meta.className='analysis-bar-meta';meta.textContent=metaOf(item);
  row.appendChild(meta);root.appendChild(row);
 });
}
function renderAiAnalysisCharts(data){
 const venueNames={1:'桐生',2:'戸田',3:'江戸川',4:'平和島',5:'多摩川',6:'浜名湖',7:'蒲郡',8:'常滑',9:'津',10:'三国',11:'びわこ',12:'住之江',13:'尼崎',14:'鳴門',15:'丸亀',16:'児島',17:'宮島',18:'徳山',19:'下関',20:'若松',21:'芦屋',22:'福岡',23:'唐津',24:'大村'};
 const allVenues=(data.venue_stats||[]).filter(v=>Number.isFinite(Number(v.rideside_hit_rate))&&Number(v.evaluated_races)>0);
 const sortByRate=(a,b)=>Number(b.rideside_hit_rate)-Number(a.rideside_hit_rate)||Number(b.evaluated_races)-Number(a.evaluated_races);
 const strong=allVenues.filter(v=>Number(v.evaluated_races)>=30).sort(sortByRate);
 const middle=allVenues.filter(v=>Number(v.evaluated_races)>=10&&Number(v.evaluated_races)<30).sort(sortByRate);
 const small=allVenues.filter(v=>Number(v.evaluated_races)<10).sort(sortByRate);
 const venueLabel=v=>venueNames[Number(v.venue_code)]||('場'+v.venue_code);
 const venueMeta=v=>'3連単 '+v.rideside_hits+'/'+v.evaluated_races+'件 ・ 頭候補 '+Number(v.head_candidate_hit_rate||0).toFixed(1)+'%';
 renderAnalysisBars('analysisVenueStrongChart',strong,venueLabel,v=>v.rideside_hit_rate,venueMeta);
 renderAnalysisBars('analysisVenueMidChart',middle,venueLabel,v=>v.rideside_hit_rate,venueMeta);
 renderAnalysisBars('analysisVenueSmallChart',small,venueLabel,v=>v.rideside_hit_rate,v=>venueMeta(v)+' ・ 少数サンプル／参考値');
 const boats=(data.head_stats||[]).slice().sort((a,b)=>Number(a.boat)-Number(b.boat));
 renderAnalysisBars('analysisBoatChart',boats,v=>v.boat+'号艇',v=>v.hit_rate,v=>'候補選出 '+v.selected_races+'回 ・ 1着 '+v.wins+'回'+(Number(v.selected_races)<10?' ・ 少数サンプル':''));
 const tiers=(data.stake_tier_stats||[]).filter(v=>Number.isFinite(Number(v.rideside_hit_rate)));
 renderAnalysisBars('analysisOddsChart',tiers,v=>v.tier,v=>v.rideside_hit_rate,v=>'的中 '+v.rideside_hits+'/'+v.evaluated_races+'件 ・ 平均合成オッズ '+(v.average_combined_odds==null?'—':v.average_combined_odds+'倍'));
}

async function loadScenarioEvaluation(){
 const status=document.getElementById('scenarioEvalStatus');
 const summary=document.getElementById('scenarioEvalSummary');
 const history=document.getElementById('scenarioEvalHistory');
 const dateValue=document.getElementById('scenarioEvalDate')?.value||'';
 if(status)status.textContent='展開別予想・結果を集計中…';
 if(summary)summary.textContent='';
 if(history)history.textContent='履歴を読み込み中…';
 try{
  const qs=dateValue?'?date='+encodeURIComponent(dateValue.replaceAll('-','')):'';
  const normalizedDate=dateValue.replace(/[\/-]/g,'');
  const historyQs=dateValue?'?date='+encodeURIComponent(normalizedDate)+'&limit=125':'?limit=125';
  const requests=[
   ['/api/scenario-evaluation/summary'+qs,'summary'],
   ['/api/scenario-evaluation/history'+historyQs,'history'],
   ['/api/scenario-evaluation/pending'+qs,'pending'],
   ['/api/scenario-evaluation/conditions'+qs,'conditions']
  ];
  let completed=0;
  const paintProgress=(message)=>{
   const percent=Math.round(completed/requests.length*100);
   if(status)status.innerHTML='<div style="display:flex;justify-content:space-between;gap:8px;align-items:center"><strong>'+message+'</strong><b style="font-size:18px;color:#8fc7e8">'+percent+'%</b></div><div role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="'+percent+'" style="height:9px;margin-top:8px;border-radius:99px;background:rgba(150,170,195,.25);overflow:hidden"><div style="height:100%;width:'+percent+'%;background:linear-gradient(90deg,#58a6ff,#8fc7e8);border-radius:99px;transition:width .2s"></div></div><small style="display:block;margin-top:5px">'+completed+'/'+requests.length+'項目完了</small>';
  };
  paintProgress('展開別データを読み込み中…');
  // Keep the database-heavy aggregate reads sequential. Running summary,
  // history, pending (up to 2,000 rows), and feature analysis concurrently
  // caused avoidable lock/connection contention on the small staging instance.
  const received={};
  const errors={};
  for(const [url,key] of requests){
   try{
    const response=await fetch(url,{cache:'no-store'});
    const data=await response.json();
    if(!response.ok)throw new Error(data.detail||key+'の取得に失敗しました');
    received[key]=data;
   }catch(error){
    errors[key]=String(error?.message||error||'取得失敗');
   }finally{
    completed++;
    paintProgress('展開別データを順番に読み込み中…');
   }
  }
  const data=received.summary||{enabled:false,error:errors.summary||'集計データを取得できません',scenarios:[]};
  const hdata=received.history||{enabled:false,error:errors.history||'履歴を取得できません',races:[]};
  const pdata=received.pending||{enabled:false,error:errors.pending||'未照合一覧を取得できません',races:[]};
  const cdata=received.conditions||{enabled:false,error:errors.conditions||'条件分析を取得できません',conditions:[]};

  if(data.enabled===false){
   if(summary)summary.innerHTML='<p>展開別成績を取得できません：'+String(data.error||'DB利用不可')+'</p>';
   if(history)history.textContent='履歴を取得できません：'+String(hdata.error||'取得失敗');
   if(status)status.textContent='一部または全てのデータ取得に失敗しました。各項目の表示を確認してください。';
  }
  const pct=v=>v==null?'—':Number(v).toFixed(1)+'%';
  const cards=(data.scenarios||[]).map(v=>{const net=Number(v.simulated_payout||0)-Number(v.simulated_stake||0);return '<div class="dashboard-kpi" style="min-width:0"><small>'+v.label+'</small><strong>'+pct(v.hit_rate)+'</strong><p style="margin:5px 0 0;font-size:11px">6点的中 '+v.ticket_hits+'/'+v.races+'件 ・ 決まり手一致 '+(v.method_samples?pct(v.method_match_rate):'未取得')+'<br>参考回収率 '+pct(v.roi)+'<br>投資 '+Number(v.simulated_stake||0).toLocaleString('ja-JP')+'円 ・ 払戻 '+Number(v.simulated_payout||0).toLocaleString('ja-JP')+'円<br>収支 '+(net>0?'+':'')+net.toLocaleString('ja-JP')+'円</p></div>'}).join('');
  if(summary)summary.innerHTML=data.enabled===false?'<p>展開別成績を取得できません：'+String(data.error||'DB利用不可')+'</p>':(cards||'<p>まだ展開別の結果照合データがありません。</p>');
  const ranking=(data.scenarios||[]).filter(v=>Number(v.races)>=10&&v.roi!=null).slice().sort((a,b)=>Number(b.roi)-Number(a.roi));
  const rankingNode=document.getElementById('scenarioEvalRanking');
  if(rankingNode)rankingNode.innerHTML=ranking.length?ranking.map((v,i)=>'<div class="dashboard-kpi" style="min-width:0"><small>'+(i+1)+'位｜'+v.label+'</small><strong>'+pct(v.roi)+'</strong><p style="margin:5px 0 0;font-size:12px">'+v.races+'レース・的中率 '+pct(v.hit_rate)+'</p></div>').join(''):'<p>ランキングは10レース以上のデータが集まってから表示します。</p>';
  const races=hdata.races||[];
  if(history){
   if(hdata.enabled===false){history.textContent='履歴を取得できません：'+String(hdata.error||'DB利用不可');}
   else if(!races.length){history.textContent='保存済みの展開別予想はまだありません。締切前に予想が保存されると、ここに履歴が追加されます。';}
   else{
    const esc=v=>String(v??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const venueNames={1:'桐生',2:'戸田',3:'江戸川',4:'平和島',5:'多摩川',6:'浜名湖',7:'蒲郡',8:'常滑',9:'津',10:'三国',11:'びわこ',12:'住之江',13:'尼崎',14:'鳴門',15:'丸亀',16:'児島',17:'宮島',18:'徳山',19:'下関',20:'若松',21:'芦屋',22:'福岡',23:'唐津',24:'大村'};
    history.innerHTML=races.map(r=>'<details class="scenario-race"><summary><strong>'+esc(r.date)+'｜'+esc(venueNames[Number(r.venue)]||('場コード '+r.venue))+' '+esc(r.race_no)+'R</strong><span>'+r.scenarios.length+'展開保存</span></summary>'+
     r.scenarios.map(v=>'<div class="scenario-ticket-card"><div class="scenario-ticket-head"><strong>'+esc(v.label)+'｜頭 '+esc(v.head)+'号艇</strong><span class="scenario-ticket-result '+(v.ticket_hit===true?'is-hit':v.ticket_hit===false?'is-miss':'is-pending')+'">'+(v.ticket_hit===null?'結果待ち':v.ticket_hit?'的中':'不的中')+'</span></div><p><b>買い目（6点）</b><br>'+esc((v.tickets||[]).join(' / '))+'</p><p><b>実着順：</b>'+esc((v.actual_order||[]).join('-')||'未取得')+'　<b>決まり手：</b>'+esc(v.actual_decision_method||'未取得')+'</p><p><b>決まり手一致：</b>'+(v.method_match===null?'未取得':v.method_match?'一致':'不一致')+'</p></div>').join('')+'</details>').join('');
   }
  }
  if(status&&Object.keys(errors).length===0&&data.enabled!==false)status.innerHTML='<div style="display:flex;justify-content:space-between;gap:8px;align-items:center"><strong>展開別データの読み込み完了</strong><b style="font-size:18px;color:#8fc7e8">100%</b></div><div role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="100" style="height:9px;margin-top:8px;border-radius:99px;background:rgba(150,170,195,.25);overflow:hidden"><div style="height:100%;width:100%;background:linear-gradient(90deg,#58a6ff,#8fc7e8);border-radius:99px"></div></div><small style="display:block;margin-top:5px">4/4項目完了</small><p style="margin:9px 0 0">全保存予想 '+Number(data.prediction_races??races.length)+'レース（展開記録 '+Number(data.prediction_rows||0)+'件）／結果照合 '+Number(data.evaluated_races||0)+'レース（照合記録 '+Number(data.evaluation_rows||0)+'件）。孤立した照合記録 '+Number(data.orphan_evaluation_rows||0)+'件。履歴表示は最大125レースです。回収率は各展開6点×100円の参考シミュレーションです。</p>';
  const pendingNode=document.getElementById('scenarioEvalPending');
  if(pendingNode){
   const pending=(pdata.races||[]).filter(r=>!normalizedDate||String(r.date||'').replace(/[\/-]/g,'')===normalizedDate);
   const venueNames={1:'桐生',2:'戸田',3:'江戸川',4:'平和島',5:'多摩川',6:'浜名湖',7:'蒲郡',8:'常滑',9:'津',10:'三国',11:'びわこ',12:'住之江',13:'尼崎',14:'鳴門',15:'丸亀',16:'児島',17:'宮島',18:'徳山',19:'下関',20:'若松',21:'芦屋',22:'福岡',23:'唐津',24:'大村'};
   const scenarioNames={escape:'逃げ',sashi:'差し',makuri:'まくり',makuri_sashi:'まくり差し'};
   const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
   pendingNode.innerHTML=(!pdata.enabled||errors.pending)?'未照合一覧を取得できません：'+esc(pdata.error||errors.pending||'DB利用不可'):
    pending.length?'<strong>未照合レース '+pending.length+'件</strong><ul style="margin:6px 0 0;padding-left:20px">'+pending.map(r=>'<li>'+esc(r.date)+'｜'+esc(venueNames[Number(r.venue)]||r.venue)+' '+esc(r.race_no)+'R：'+esc((r.pending_scenarios||[]).map(k=>scenarioNames[k]||k).join('・'))+'（'+(r.result_saved?'結果データ保存済み・再照合候補':'結果データ未保存')+'）</li>').join('')+'</ul><button type="button" class="secondary" style="margin-top:10px" onclick="reconcilePendingScenarioRaces()">保存済み結果で未照合を再照合</button>':
    '未照合レースはありません。全ての保存展開が照合済みです。';
  }
  const conditionNode=document.getElementById('scenarioConditionAnalysis');
  if(conditionNode){
   if(!cdata.enabled||errors.conditions){conditionNode.innerHTML='<h4>条件別・展開成績分析</h4><p>分析データを取得できません：'+String(cdata.error||errors.conditions||'DB利用不可')+'</p>';}
   else{
    const escText=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const all=(cdata.conditions||[]).flatMap(g=>(g.scenarios||[]).map(v=>({...v,condition:g.title+'：'+g.value,groupTitle:g.title})));
    const tier=n=>Number(n)<10?'参考値・10件未満':Number(n)<30?'少数・30件未満':Number(n)<50?'暫定・50件未満':'比較候補・50件以上';
    const tierColor=n=>Number(n)<10?'#d7a45b':Number(n)<30?'#9eb7d6':'#83cfa8';
     const rankingBlock=(title,items,min)=>{const ranked=(items||[]).filter(v=>Number(v.races)>=min&&v.roi!=null).sort((a,b)=>Number(b.roi)-Number(a.roi)||Number(b.races)-Number(a.races)).slice(0,5);return '<details class="kr-scenario-subfold" style="margin:7px 0;padding:8px 10px;background:rgba(80,120,160,.12);border-radius:10px"><summary style="cursor:pointer;font-weight:800">'+title+'（'+min+'件以上・'+ranked.length+'条件）</summary>'+(ranked.length?ranked.map((v,i)=>'<div style="display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:start;gap:8px;padding:7px 0;border-bottom:1px solid rgba(150,170,195,.18)"><span style="min-width:0;overflow-wrap:anywhere">'+(i+1)+'. '+escText(v.label)+(v.condition?'｜'+escText(v.condition):'')+'<small style="display:block;color:#aabbd0">'+v.races+'件・'+v.hit_rate+'%的中'+(Number(v.races)<10?'・参考値':Number(v.races)<30?'・少数':Number(v.races)<50?'・暫定':'・比較候補')+'</small></span><b style="white-space:nowrap;font-size:clamp(14px,4vw,18px)">'+v.roi+'%</b></div>').join(''):'<p class="muted">条件を満たすデータがまだありません。</p>')+'</details>';};
    const overallRank=(cdata.scenario_overall||[]).slice().sort((a,b)=>Number(b.roi)-Number(a.roi));
     const blocks=(cdata.conditions||[]).map(group=>'<details class="kr-scenario-subfold" style="margin:6px 0;padding:8px 10px;background:rgba(80,120,160,.12);border-radius:10px"><summary style="cursor:pointer;font-weight:800">'+escText(group.title)+'：'+escText(group.value)+'（'+Math.max(0,...(group.scenarios||[]).map(v=>Number(v.races)||0))+'レース）</summary><div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;margin-top:7px">'+group.scenarios.map(v=>'<div style="padding:8px;background:rgba(40,75,110,.5);border-radius:8px;min-width:0"><b>'+escText(v.label)+'</b><br><strong>'+v.hit_rate+'%</strong> 的中率<br><span style="font-size:12px">回収 '+v.roi+'%<br>'+v.hits+'/'+v.races+'件<br>収支 '+Number(v.net).toLocaleString('ja-JP')+'円</span><small style="display:block;margin-top:5px;color:'+tierColor(v.races)+'">'+tier(v.races)+'</small></div>').join('')+'</div></details>').join('');
    const months=cdata.monthly_comparison||[];
     const monthlyBlock=months.length?'<details class="kr-scenario-subfold" style="margin:7px 0;padding:8px 10px;background:rgba(80,120,160,.12);border-radius:10px"><summary style="cursor:pointer;font-weight:800">月別の再現性チェック｜展開別（'+new Set(months.map(v=>v.month)).size+'か月）</summary><p class="muted" style="font-size:12px">保存済みの照合データがある月だけ表示します。月別10件未満は参考値です。</p>'+months.slice().sort((a,b)=>a.month.localeCompare(b.month)||String(a.key).localeCompare(String(b.key))).map(v=>'<div style="display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:8px;padding:7px 0;border-bottom:1px solid rgba(150,170,195,.18)"><span>'+escText(v.month.slice(0,4)+'/'+v.month.slice(4))+'｜'+escText(v.label)+'<small style="display:block;color:#aabbd0">'+v.hits+'/'+v.races+'件・的中 '+v.hit_rate+'%・'+(Number(v.races)<10?'参考値':Number(v.races)<30?'少数':'集計')+'</small></span><b style="white-space:nowrap">'+v.roi+'%</b></div>').join('')+'</details>':'';
    const monthlyComposite=cdata.monthly_composite_comparison||[];
     const monthlyCompositeBlock=monthlyComposite.length?'<details class="kr-scenario-subfold" style="margin:7px 0;padding:8px 10px;background:rgba(80,120,160,.12);border-radius:10px"><summary style="cursor:pointer;font-weight:800">月別の再現性チェック｜複合条件（'+new Set(monthlyComposite.map(v=>v.month)).size+'か月）</summary><p class="muted" style="font-size:12px">月ごとの比較。10件未満は参考値です。</p>'+monthlyComposite.slice().sort((a,b)=>a.month.localeCompare(b.month)||String(a.condition).localeCompare(String(b.condition))||String(a.key).localeCompare(String(b.key))).map(v=>'<div style="display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:8px;padding:7px 0;border-bottom:1px solid rgba(150,170,195,.18)"><span>'+escText(v.month.slice(0,4)+'/'+v.month.slice(4))+'｜'+escText(v.label)+'<small style="display:block;color:#aabbd0">'+escText(v.condition)+'<br>'+v.hits+'/'+v.races+'件・的中 '+v.hit_rate+'%・'+(Number(v.races)<10?'参考値':Number(v.races)<30?'少数':'集計')+'</small></span><b style="white-space:nowrap">'+v.roi+'%</b></div>').join('')+'</details>':'';

    const coverage=cdata.feature_coverage||{};
    const diag='API診断：照合行 '+Number(cdata.evaluation_rows||0)+'件／分析対象 '+Number(cdata.races_with_evidence||0)+'レース／条件グループ '+Number(cdata.condition_groups||0)+'件／展示 '+Number(coverage['展示タイム']||0)+'レース・ST '+Number(coverage['ST']||0)+'レース／勝率 '+Number(coverage['選手勝率']||0)+'レース・進入 '+Number(coverage['進入コース']||0)+'レース・合成オッズ '+Number(coverage['合成オッズ']||0)+'レース／展開キー '+(Array.isArray(cdata.scenario_keys)?cdata.scenario_keys.map(escText).join('・'):'未返却');
    const composite=Array.isArray(cdata.composite_conditions)&&cdata.composite_conditions.length?cdata.composite_conditions:all.filter(v=>String(v.groupTitle||'').includes('複合条件')||String(v.condition||'').includes('展示×ST×合成オッズ')).map(v=>({...v,condition:String(v.condition||'').replace(/^複合条件（展示×ST×合成オッズ）：?/,'')}));
     conditionNode.innerHTML='<h4 style="margin:0 0 6px">条件別・展開成績分析</h4><p class="muted">対象 '+Number(cdata.races_with_evidence||0)+'レース／展開記録 '+Number(cdata.evaluation_rows||0)+'件。結果照合済みデータのみ集計。各展開6点×100円、未照合は除外。</p><div style="margin:8px 0;padding:9px 10px;border:1px solid rgba(150,170,195,.3);border-radius:10px"><strong>サンプル数の目安</strong><p class="muted" style="font-size:12px;margin:4px 0 0">10件未満：参考値／10〜29件：少数／30〜49件：暫定／50件以上：比較候補</p></div>'+rankingBlock('展開別総合回収率ランキング',overallRank,10)+rankingBlock('複合条件ランキング（参考・10件以上）',composite,10)+'<p class="muted" style="font-size:11px">複合条件は展示順位・ST順位・合成オッズがすべて保存されたレースのみ対象。</p>'+monthlyBlock+monthlyCompositeBlock+'<details class="kr-scenario-subfold" style="margin:7px 0;padding:8px 10px;background:rgba(80,120,160,.12);border-radius:10px"><summary style="cursor:pointer;font-weight:800">条件別の詳しい成績（'+(cdata.conditions||[]).length+'条件）を表示</summary>'+(blocks||'<p>条件別に比較できる保存データがまだありません。</p>')+'</details><p class="muted" style="font-size:11px;border-top:1px solid #7b91ad;margin-top:10px;padding-top:8px">'+diag+'</p>';
   }
  }
 }catch(error){
  if(status)status.textContent='展開別データを取得できません：'+String(error.message||error);
  if(history)history.textContent='履歴を読み込めませんでした。';
 }
}

async function reconcilePendingScenarioRaces(){
 const node=document.getElementById('scenarioEvalPending');
 if(node)node.insertAdjacentHTML('beforeend','<p>保存済み結果を使って再照合中…</p>');
 try{
  const selectedDate=document.getElementById('scenarioEvalDate')?.value||localDateString();
  const dateKey=String(selectedDate).replaceAll('/','').replaceAll('-','');
  if(!/^\d{8}$/.test(dateKey))throw new Error('検証対象日を選択してください。');
  const response=await fetch('/api/scenario-evaluation/reconcile-pending?date='+encodeURIComponent(dateKey),{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  const data=await response.json();
  if(!response.ok||data.enabled===false)throw new Error(data.error||data.scenario_result?.error||data.race_result?.error||'再照合に失敗しました');
  if(node)node.insertAdjacentHTML('beforeend','<p><strong>再照合完了：</strong>'+dateKey+'｜展開 '+Number(data.processed_races||0)+'レース／'+Number(data.evaluated_rows||0)+'件を更新。スキップ '+Number(data.skipped||0)+'件。レース予想照合 '+Number(data.race_result?.evaluated||0)+'件。</p>');
  await loadScenarioEvaluation();
 }catch(error){
  if(node)node.insertAdjacentHTML('beforeend','<p>再照合エラー：'+String(error.message||error)+'</p>');
 }
}

async function loadFourModelDuelForCurrentPeriod(){
 const requestId=(window.fourModelDuelRequestId||0)+1;
 window.fourModelDuelRequestId=requestId;
  const duelPanel=document.getElementById('aiDuelPerformance');
  const learningPanel=document.getElementById('aiLearningReport');
  let duel=null;
  let duelLoadError=null;
  let periodLabel='累計';
  try{
   const period=window.currentAiAnalysisPeriod||'all';
   const selectedDate=document.getElementById('aiAuditDate')?.value||'';
   const end=/^\d{4}-\d{2}-\d{2}$/.test(selectedDate)?selectedDate:(()=>{const now=new Date();return now.getFullYear()+'-'+String(now.getMonth()+1).padStart(2,'0')+'-'+String(now.getDate()).padStart(2,'0');})();
   const endCompact=end.replaceAll('-','');
   const params=new URLSearchParams();
   if(period==='day'){
    params.set('date_from',endCompact);params.set('date_to',endCompact);periodLabel='選択日 '+end;
   }else if(period==='7d'||period==='30d'){
    const parts=end.split('-').map(Number),start=new Date(parts[0],parts[1]-1,parts[2],12);
    start.setDate(start.getDate()-(period==='7d'?6:29));
    const from=start.getFullYear()+String(start.getMonth()+1).padStart(2,'0')+String(start.getDate()).padStart(2,'0');
    params.set('date_from',from);params.set('date_to',endCompact);
    periodLabel=(period==='7d'?'直近7日 ':'直近30日 ')+from+'〜'+endCompact;
   }else{
    periodLabel='累計';
   }
   const query=params.toString();
   // Keep the four-model report independent from the legacy odds diagnostics.
   // A failure in /api/verification/ai-duel must not blank valid four-model data.
   const [duelResult, oddsResult]=await Promise.allSettled([
    fetch('/api/verification/four-model-duel'+(query?'?'+query:''),{cache:'no-store'}).then(async response=>({response,payload:await response.json()})),
    fetch('/api/verification/ai-duel',{cache:'no-store'}).then(async response=>({response,payload:await response.json()}))
   ]);
   if(requestId!==window.fourModelDuelRequestId)return;
   if(duelResult.status!=='fulfilled')throw duelResult.reason;
   const {response:duelResponse,payload}=duelResult.value;
   if(!duelResponse.ok||payload.enabled===false||payload.error)throw new Error(payload.detail||payload.error||'4モデル比較を取得できません');
   let oddsPayload=null;
   let oddsLoadError=null;
   if(oddsResult.status==='fulfilled'){
    const {response:oddsResponse,payload:loadedOdds}=oddsResult.value;
    if(oddsResponse.ok&&loadedOdds.enabled!==false&&!loadedOdds.error)oddsPayload=loadedOdds;
    else oddsLoadError=new Error(loadedOdds.detail||loadedOdds.error||'締切前オッズ比較を取得できません');
   }else oddsLoadError=oddsResult.reason;
   // The four-model endpoint owns date-filtered four-model metrics. The legacy
   // AI-duel endpoint owns captured T-5/T-10 odds diagnostics and simulations.
   duel={...payload,odds_simulation:oddsPayload?.odds_simulation,three_model_comparison:oddsPayload?.three_model_comparison,odds_load_error:oddsLoadError?.message||null};
  }catch(error){
   if(requestId!==window.fourModelDuelRequestId)return;
   duelLoadError=error;
   const message='4モデル比較を取得できません：'+(error?.message||String(error));
   if(duelPanel)duelPanel.textContent=message;
   if(learningPanel)learningPanel.textContent=message;
   const simPanel=document.getElementById('aiDuelTicketSimulation');
   const oddsPanel=document.getElementById('aiDuelOddsSimulation');
   if(simPanel)simPanel.textContent=message;
   if(oddsPanel)oddsPanel.textContent=message;
  }
  if(duelPanel&&duel){
   try{
    const rate=v=>v==null?'—':Number(v).toFixed(1)+'%';
    const four=duel.four_model_comparison||{}, models=four.models||{};
    const n=Number(four.evaluated_races||0);
    const model=(label,v)=>'<div style="box-sizing:border-box;border:1px solid #b8c8dc;border-radius:12px;padding:14px;min-width:0;width:100%;background:#ffffff;color:#14243a;font-size:15px;line-height:1.65"><strong style="display:block;color:#10243d;font-size:17px;margin-bottom:8px">'+label+'</strong><p style="margin:6px 0;color:#263b55">頭1位的中：<b style="color:#10243d">'+Number(v?.head_hits||0)+'/'+n+'（'+rate(v?.head_hit_rate)+'）</b></p><p style="margin:6px 0;color:#263b55">1着艇が上位3艇：<b style="color:#10243d">'+Number(v?.winner_in_top3||0)+'/'+n+'（'+rate(v?.winner_in_top3_rate)+'）</b></p><p style="margin:6px 0;color:#263b55">上位3艇の順序一致：<b style="color:#10243d">'+Number(v?.exact_top3_order||0)+'/'+n+'（'+rate(v?.exact_top3_order_rate)+'）</b></p></div>';
    duelPanel.innerHTML='<p style="color:#14243a;font-size:16px"><strong>'+periodLabel+'｜4モデル共通照合済み '+n+' レース</strong></p><div style="display:grid;grid-template-columns:minmax(0,1fr);gap:10px">'+model('新AI v2｜独立予想',models.new_ai_v2)+model('従来AI｜独立予想',models.legacy_ai)+model('RIDE SIDE｜独立予想',models.rideside)+model('KRESTIVA｜キャラクター独立予想',models.krestiva_character)+'</div><p style="color:#42546b;font-size:13px;line-height:1.6">4モデル共通データ不足・順位不正：'+Number(four.excluded_invalid_rows||0)+'レース。'+(four.note||'')+'</p>';
   }catch(duelError){duelPanel.textContent='対決成績を取得できません：'+(duelError?.message||String(duelError));}
  }
  if(learningPanel&&duel){
   try{
    const pct=v=>v==null?'—':Number(v).toFixed(1)+'%';
    const four=duel.four_model_comparison||{};
    const models=four.models||{};
    const count=Number(four.evaluated_races||0);
    const modelRows=[
     ['新AI v2',models.new_ai_v2],
     ['従来AI',models.legacy_ai],
     ['RIDE SIDE',models.rideside],
     ['KRESTIVA',models.krestiva_character]
    ];
    const rows=modelRows.map(([label,m])=>{
     const v=m||{};
     return '<tr><td>'+label+'</td><td>'+Number(v.head_hits||0)+'/'+count+'</td><td>'+pct(v.head_hit_rate)+'</td><td>'+Number(v.winner_in_top3||0)+'/'+count+'</td><td>'+pct(v.winner_in_top3_rate)+'</td></tr>';
    }).join('');
    const ranked=modelRows.filter(([,m])=>m&&m.head_hit_rate!=null).sort((a,b)=>Number(b[1].head_hit_rate)-Number(a[1].head_hit_rate));
    let insight='4モデル共通の照合データがありません。保存・結果照合状況を確認してください。';
    if(count>0){
     insight=count<30?'共通照合が30レース未満のため参考値です。モデルの優劣判断や本番重み変更は行いません。':
      '頭1位的中率の最上位は'+ranked[0][0]+'（'+pct(ranked[0][1].head_hit_rate)+'）です。上位3艇率・買い目回収率も併せて継続検証し、現時点では本番の重み付けを自動変更しません。';
    }
    learningPanel.innerHTML='<p><strong>'+periodLabel+'｜4モデル共通照合 '+count+' レース</strong></p><div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-size:13px"><thead><tr><th>モデル</th><th>頭1位的中</th><th>頭的中率</th><th>1着が上位3</th><th>上位3率</th></tr></thead><tbody>'+rows+'</tbody></table></div><h4>自動改善レポート</h4><p>'+insight+'</p><p class="muted">共通データ不足・順位不正：'+Number(four.excluded_invalid_rows||0)+'レース。過去データの診断であり、モデルの自動再学習や本番重み変更は行いません。</p>';
    const simPanel=document.getElementById('aiDuelTicketSimulation');
    if(simPanel){
     const sim=duel.four_model_ticket_simulation||{}, n=Number(sim.evaluated_races||0), models=sim.models||{};
     const yen=v=>'¥'+Number(v||0).toLocaleString('ja-JP');
     const model=(label,v)=>'<div style="border:1px solid #dbe3ef;border-radius:10px;padding:10px;background:#fff;color:#14243a"><strong>'+label+'</strong><p>的中：'+Number(v?.hits||0)+'/'+n+'（'+pct(v?.hit_rate)+'）</p><p>購入：'+yen(v?.stake)+'</p><p>払戻：'+yen(v?.payout)+'</p><p>収支：'+yen(v?.net)+'</p><p>回収率：'+pct(v?.roi)+'</p><p>トリガミ：'+Number(v?.torigami||0)+'件（'+pct(v?.torigami_rate)+'）</p></div>';
     simPanel.innerHTML='<h4>5,000円｜4モデル独立買い目シミュレーション</h4><p><strong>'+periodLabel+'｜買い目・公式払戻まで揃った対象 '+n+' レース</strong>（順位評価 '+Number((duel.four_model_comparison||{}).evaluated_races||0)+' レースとは別集計）（4モデルの自動保存予測・結果取込前データと公式3連単払戻が揃った共通レース）</p><div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:8px">'+model('新AI v2・28点',models.new_ai_v2||{})+model('従来AI・28点',models.legacy_ai||{})+model('RIDE SIDE・28点',models.rideside||{})+model('KRESTIVA・24点',models.krestiva_character||{})+'</div><p class="muted">'+(sim.allocation_rule||'')+' 除外：'+Number(sim.excluded_missing_tickets_or_payout||0)+'レース。公式払戻を使った理論比較であり、実購入結果ではありません。</p>';
    }

    const oddsPanel=document.getElementById('aiDuelOddsSimulation');
    if(oddsPanel&&duel.odds_load_error){
     oddsPanel.textContent='締切前オッズ比較のみ取得できません：'+duel.odds_load_error+'（4モデル比較・改善レポートは表示しています）';
    }else if(oddsPanel){
     const sim=duel.odds_simulation||{}, n=Number(sim.evaluated_races||0);
     const yen=v=>'¥'+Number(v||0).toLocaleString('ja-JP');
     const model=(label,v)=>'<div style="border:1px solid #dbe3ef;border-radius:10px;padding:10px"><strong>'+label+'</strong><p>的中：'+Number(v.hits||0)+'/'+n+'（'+pct(v.hit_rate)+'）</p><p>購入：'+yen(v.stake)+'</p><p>想定払戻：'+yen(v.payout)+'</p><p>想定収支：'+yen(v.net)+'</p><p>想定回収率：'+pct(v.roi)+'</p><p>トリガミ：'+Number(v.torigami||0)+'件（'+pct(v.torigami_rate)+'）</p></div>';
     const d=sim.diagnostics||{};
     const four=duel.four_model_comparison||{};
     const diagRows=[
      ['保存履歴レコード',d.history_rows],
      ['履歴のあるレース数',d.history_races],
      ['T-5分スナップショット（明示／推定）',Number(d.explicit_t5||0)+'／'+Number(d.inferred_t5||0)],
      ['T-10分スナップショット（明示／推定）',Number(d.explicit_t10||0)+'／'+Number(d.inferred_t10||0)],
      ['シミュレーション採用レース',sim.evaluated_races],
      ['うちT-5分採用',sim.used_t5],
      ['うちT-10分採用',sim.used_t10],
      ['締切前だがT-5/T-10対象外',d.outside_window_before_deadline],
      ['締切後に取得された履歴',d.post_deadline_snapshots],
      ['締切時刻情報不足',d.timing_unknown],
      ['予想・結果照合がなく比較対象外',d.history_races_without_evaluated_prediction],
      ['スケジュール照会待ち',d.schedule_lookup_pending],
      ['公式スケジュール照会失敗',d.schedule_lookup_failed],
      ['締切時刻が公式予定にない',d.schedule_deadline_missing],
      ['レース番号が公式予定にない',d.schedule_race_missing],
      ['旧形式・分類理由なし',d.legacy_missing_metadata],
      ['有効なオッズスナップショット',d.valid_snapshots],
      ['対象レースに履歴なし',d.races_without_snapshot],
      ['28点分のオッズ不足',d.insufficient_ticket_odds],
      ['買い目データ不足',d.missing_ticket_sets],
      ['不正・不足オッズデータ',d.invalid_odds_payload],
      ['4モデル共通照合レース',four.evaluated_races],
      ['4モデル取得元レコード',four.source_rows],
      ['4モデル順位・結果の検査除外',four.excluded_invalid_rows]
     ];
     const diagnostic='<details id="aiOddsDiagnostic" style="margin-top:12px!important;border:1px solid #9bb6cf!important;border-radius:12px!important;background:#f4f8fc!important;color:#142b45!important;padding:10px!important;opacity:1!important;filter:none!important"><summary style="font-weight:800!important;cursor:pointer!important;color:#102a43!important;background:#e3eef8!important;border:1px solid #9bb6cf!important;border-radius:8px!important;padding:12px!important;line-height:1.5!important;opacity:1!important">診断件数を表示（0レースの原因）</summary><div style="overflow-x:auto!important;margin-top:10px!important;background:#fff!important;border:1px solid #c5d5e5!important;border-radius:8px!important;padding:6px!important;opacity:1!important"><table style="width:100%!important;font-size:14px!important;line-height:1.6!important;border-collapse:collapse!important;color:#142b45!important;background:#fff!important;opacity:1!important"><tbody>'+diagRows.map(x=>'<tr style="background:#fff!important;color:#142b45!important;opacity:1!important"><td style="padding:8px 6px!important;border-bottom:1px solid #dbe3ef!important;color:#142b45!important;background:#fff!important;opacity:1!important">'+x[0]+'</td><td style="padding:8px 6px!important;text-align:right!important;border-bottom:1px solid #dbe3ef!important;color:#102a43!important;background:#fff!important;font-weight:800!important;opacity:1!important">'+(x[1]??0)+'</td></tr>').join('')+'</tbody></table></div></details>';
     oddsPanel.innerHTML='<h4>締切前オッズ使用｜5,000円・28点／上位6点の資金配分比較</h4><p><strong>'+periodLabel+'｜比較対象 '+n+' レース</strong>（T-5分 '+Number(sim.used_t5||0)+'／T-10分 '+Number(sim.used_t10||0)+'）</p><div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:8px">'+model('現行AI・28点',sim.current||{})+model('実験AI・28点',sim.course_model||{})+model('改善実験AI・上位6点',sim.focused_model||{})+'</div><p class="muted">'+(sim.allocation_rule||'')+' 改善実験AIはコース情報モデルの順位順で上位6点に絞り、残額を逆オッズ比で配分します。除外：オッズ不足 '+Number(sim.excluded_missing_odds||0)+'レース。払戻は取得時オッズ×配分額による理論値で、確定払戻・実購入結果ではありません。</p>'+diagnostic;
    }

   }catch(err){learningPanel.textContent='改善レポートを取得できません：'+(err?.message||String(err));}
  }

}
window.loadFourModelDuelForCurrentPeriod=loadFourModelDuelForCurrentPeriod;
async function loadAiAnalysis(){
 const ids=['analysisPredictions','analysisEvaluated','analysisCandidateRate','analysisRideRate'];
 const details=document.getElementById('aiAnalysisDetails');
 const button=document.getElementById('aiAnalysisRefresh');
 const status=document.getElementById('aiAnalysisRefreshStatus');
 if(status)status.textContent='集計処理を開始しました。';
 if(!details){if(status)status.textContent='表示領域が見つかりません。ページを再読み込みしてください。';return;}
 details.textContent='保存済み予想・結果を集計中…';
 if(button){button.disabled=true;button.textContent='集計中…';}
 let performanceTimeout=null;
 try{
  const controller=new AbortController();
  performanceTimeout=setTimeout(()=>controller.abort(),25000);
  const response=await fetch('/api/history/performance',{cache:'no-store',signal:controller.signal});
  clearTimeout(performanceTimeout);performanceTimeout=null;
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||'集計に失敗しました');
  const pct=value=>value==null?'—':Number(value).toFixed(1)+'%';
  const set=(id,value)=>{const el=document.getElementById(id);if(el)el.textContent=value;};
  set('analysisPredictions',Number(data.predictions_saved||0).toLocaleString('ja-JP')+'レース');
  set('analysisEvaluated',Number(data.evaluated_races||0).toLocaleString('ja-JP')+'レース');
  set('analysisCandidateRate',pct(data.head_candidate_hit_rate));
  set('analysisRideRate',pct(data.rideside_hit_rate));
  details.textContent='全期間の基本成績を取得しました。詳細・グラフ・モデル比較は別処理で更新しています。';
  if(status)status.textContent='全期間成績を取得しました。';
  if(button){button.disabled=false;button.textContent='成績を更新';}
  const lines=[
   '【全期間・保存済みAI予想】',
   'AI予想保存：'+Number(data.predictions_saved||0)+'レース',
   '結果照合：'+Number(data.evaluated_races||0)+'レース',
   'AI順位1位の頭的中：'+Number(data.head_hits||0)+'件（'+pct(data.head_hit_rate)+'）',
   '選択頭候補内：'+Number(data.head_candidate_hits||0)+'件（'+pct(data.head_candidate_hit_rate)+'）',
   'RIDE SIDE 3連単的中：'+Number(data.rideside_hits||0)+'件（'+pct(data.rideside_hit_rate)+'）',
   '',
   '【競艇場別】',
   ...(data.venue_stats||[]).map(v=>'場'+String(v.venue_code).padStart(2,'0')+'：照合 '+v.evaluated_races+'件／頭1位 '+v.head_hits+'件（'+pct(v.head_hit_rate)+'）／頭候補 '+v.head_candidate_hits+'件（'+pct(v.head_candidate_hit_rate)+'）／3連単 '+v.rideside_hits+'件（'+pct(v.rideside_hit_rate)+'）'),
   '',
   '【頭候補の艇番別】',
   ...(data.head_stats||[]).map(h=>h.boat+'号艇：候補選出 '+h.selected_races+'回／1着 '+h.wins+'回（'+pct(h.hit_rate)+'）'),
   '',
   '【合成オッズ区分別】',
   ...(data.stake_tier_stats||[]).map(t=>t.tier+'：'+t.rideside_hits+'/'+t.evaluated_races+'件（'+pct(t.rideside_hit_rate)+'）／平均合成オッズ '+(t.average_combined_odds==null?'—':t.average_combined_odds+'倍')),
   '',
   '※的中率は照合済みレースのみが対象です。実購入の回収率・収支とは別指標です。'
  ];
  details.textContent=lines.join('\n');
  renderAiAnalysisCharts(data);
  loadScenarioEvaluation().catch(error=>{const panel=document.getElementById('aiDuelPerformance');if(panel)panel.textContent='シナリオ評価の更新に失敗しました：'+(error?.message||String(error));});
  await loadFourModelDuelForCurrentPeriod();
  loadAiAnalysisFunds(data).catch(error=>{const panel=document.getElementById('analysisSimPeriodSplit');if(panel)panel.textContent='資金配分分析の更新に失敗しました：'+(error?.message||String(error));});
 }catch(error){
  const message=(error?.name==='AbortError'?'全期間成績の取得が25秒でタイムアウトしました。再度更新してください。':'AI分析を取得できません：'+(error?.message||String(error)));
  details.textContent=message;
  if(status)status.textContent=message;
 }finally{
  if(performanceTimeout)clearTimeout(performanceTimeout);
  if(button){button.disabled=false;button.textContent='成績を更新';}
 }
}
// 07-02: explicit direct handler for iOS Safari.
window.loadAiAnalysis=loadAiAnalysis;
window.krestivaRefreshAnalysis=function(event){
 if(event){event.preventDefault();event.stopPropagation();}
 const button=document.getElementById('aiAnalysisRefresh');
 const status=document.getElementById('aiAnalysisRefreshStatus');
 if(button&&button.dataset.krBusy==='1')return false;
 if(button){button.dataset.krBusy='1';button.disabled=true;button.textContent='集計中…';}
 if(status)status.textContent='取得を開始しました。全期間成績を読み込んでいます…';
 Promise.resolve().then(()=>loadAiAnalysis()).catch(error=>{
  if(status)status.textContent='取得エラー：'+(error?.message||String(error));
 }).finally(()=>{
  if(button){button.dataset.krBusy='0';button.disabled=false;button.textContent='成績を更新';}
 });
 return false;
};
async function refreshAiVirtualSimulationForCurrentPeriod(){
 const requestId=(window.aiVirtualSimulationRequestId||0)+1;
 window.aiVirtualSimulationRequestId=requestId;
 const period=window.currentAiAnalysisPeriod||'day';
 const selectedDate=document.getElementById('aiAuditDate')?.value||'';
 const end=/^\d{4}-\d{2}-\d{2}$/.test(selectedDate)?selectedDate:(()=>{const now=new Date();return now.getFullYear()+'-'+String(now.getMonth()+1).padStart(2,'0')+'-'+String(now.getDate()).padStart(2,'0');})();
 const params=new URLSearchParams();
 let periodLabel='累計';
 const compact=end.replaceAll('-','');
 if(period==='day'){params.set('date_from',compact);params.set('date_to',compact);periodLabel='選択日 '+end;}
 else if(period==='7d'||period==='30d'){
  const parts=end.split('-').map(Number),start=new Date(parts[0],parts[1]-1,parts[2],12);
  start.setDate(start.getDate()-(period==='7d'?6:29));
  const from=start.getFullYear()+String(start.getMonth()+1).padStart(2,'0')+String(start.getDate()).padStart(2,'0');
  params.set('date_from',from);params.set('date_to',compact);
  periodLabel=(period==='7d'?'直近7日 ':'直近30日 ')+from+'〜'+compact;
 }
 const query=params.toString();
 const simResponse=await fetch('/api/verification/simulation-5000'+(query?'?'+query:''),{cache:'no-store'});
 const sim=await simResponse.json();
 if(requestId!==window.aiVirtualSimulationRequestId)return;
 if(!simResponse.ok||sim.enabled===false)throw new Error(sim.detail||sim.error||'5,000円仮想検証を取得できません');
 window.lastAiVirtualSimulationPeriodLabel=periodLabel;
 const set=(id,value)=>{const el=document.getElementById(id);if(el)el.textContent=value;};
 const yen=value=>Number(value||0).toLocaleString('ja-JP')+'円';
 const pct=value=>value==null?'—':Number(value).toFixed(1)+'%';
 set('analysisSimRaces',Number(sim.simulated_races||0).toLocaleString('ja-JP')+'レース');
 set('analysisSimHits',Number(sim.hits||0)+'／'+Number(sim.misses||0));
 set('analysisSimStake',yen(sim.stake));
 set('analysisSimPayout',yen(sim.payout));
 set('analysisSimNet',(Number(sim.net)>=0?'+':'')+yen(sim.net));
 set('analysisSimRoi',pct(sim.roi));
 set('analysisSimHitRate',pct(sim.hit_rate));
 set('analysisSimPending',Number(sim.evaluated_without_simulation||0).toLocaleString('ja-JP')+'レース');
 const heading=document.querySelector('#analysisAllocation h3');
 if(heading)heading.textContent='AI仮想検証（'+periodLabel+'｜1レース5,000円・28点均等配分）';
 const splitEl=document.getElementById('analysisSimPeriodSplit');
 if(splitEl){
  const split=sim.period_split||{};
  const line=v=>v?v.label+'：'+v.start_date+'〜'+v.end_date+'／'+v.races+'レース／回収率 '+pct(v.roi)+'／収支 '+(Number(v.net)>=0?'+':'')+yen(v.net)+'／的中 '+v.hits+'/'+v.races:'データ不足';
  splitEl.textContent=line(split.early)+'\n'+line(split.late)+'\\n\\n'+(sim.period_split_note||'');
 }
 const venueNames={1:'桐生',2:'戸田',3:'江戸川',4:'平和島',5:'多摩川',6:'浜名湖',7:'蒲郡',8:'常滑',9:'津',10:'三国',11:'びわこ',12:'住之江',13:'尼崎',14:'鳴門',15:'丸亀',16:'児島',17:'宮島',18:'徳山',19:'下関',20:'若松',21:'芦屋',22:'福岡',23:'唐津',24:'大村'};
 const simVenues=(sim.venue_stats||[]).slice().sort((a,b)=>(b.roi??-Infinity)-(a.roi??-Infinity));
 const simVenueEl=document.getElementById('analysisSimVenue');
 if(simVenueEl)simVenueEl.textContent=simVenues.length?simVenues.map(v=>(venueNames[Number(v.venue_code)]||('場'+v.venue_code))+'：回収率 '+pct(v.roi)+'／収支 '+(Number(v.net)>=0?'+':'')+yen(v.net)+'／的中 '+v.hits+'/'+v.races).join('\n'):'対象レースがまだありません。';
 const simMonths=(sim.month_stats||[]).slice().sort((a,b)=>String(b.month).localeCompare(String(a.month)));
 const simMonthEl=document.getElementById('analysisSimMonthly');
 if(simMonthEl)simMonthEl.textContent=simMonths.length?simMonths.map(v=>v.month.slice(0,4)+'年'+Number(v.month.slice(4,6))+'月：回収率 '+pct(v.roi)+'／収支 '+(Number(v.net)>=0?'+':'')+yen(v.net)+'／的中 '+v.hits+'/'+v.races+'／購入 '+yen(v.stake)).join('\n'):'月別の仮想検証データがまだありません。';
 if(simMonthEl&&Number(sim.evaluated_without_simulation||0)>0)simMonthEl.textContent+='\\n\\n28点の買い目不足・シミュレーション未保存：'+Number(sim.evaluated_without_simulation)+'レース（回収率の分母から除外）';
 return sim;
}
window.refreshAiVirtualSimulationForCurrentPeriod=refreshAiVirtualSimulationForCurrentPeriod;
async function loadAiAnalysisFunds(predictionData){
 const set=(id,value)=>{const el=document.getElementById(id);if(el)el.textContent=value;};
 const yen=value=>Number(value||0).toLocaleString('ja-JP')+'円';
 const pct=value=>value==null?'—':Number(value).toFixed(1)+'%';
 const venueNames={1:'桐生',2:'戸田',3:'江戸川',4:'平和島',5:'多摩川',6:'浜名湖',7:'蒲郡',8:'常滑',9:'津',10:'三国',11:'びわこ',12:'住之江',13:'尼崎',14:'鳴門',15:'丸亀',16:'児島',17:'宮島',18:'徳山',19:'下関',20:'若松',21:'芦屋',22:'福岡',23:'唐津',24:'大村'};
 const simVenueEl=document.getElementById('analysisSimVenue');
 const simMonthEl=document.getElementById('analysisSimMonthly');
 await refreshAiVirtualSimulationForCurrentPeriod();
 const venueEl=document.getElementById('analysisFundVenue');
 const monthlyEl=document.getElementById('analysisMonthlyReport');
 if(venueEl)venueEl.textContent='実購入の収支を集計中…';
 if(monthlyEl)monthlyEl.textContent='月別の改善状況を集計中…';
 try{
  const response=await fetch('/api/funds/performance',{cache:'no-store'});
  const fund=await response.json();
  if(!response.ok)throw new Error(fund.detail||'実購入収支を取得できません');
  set('analysisFundSettled',Number(fund.settled_records||0).toLocaleString('ja-JP')+'レース');
  set('analysisFundStake',yen(fund.stake));
  set('analysisFundPayout',yen(fund.payout));
  set('analysisFundRoi',pct(fund.roi));
  const venues=(fund.venue_stats||[]).slice().sort((a,b)=>(b.roi??-Infinity)-(a.roi??-Infinity));
  if(venueEl)venueEl.textContent=venues.length?venues.map(v=>(venueNames[Number(v.venue_code)]||('場'+v.venue_code))+'：回収率 '+pct(v.roi)+'／収支 '+(Number(v.net)>=0?'+':'')+yen(v.net)+'／精算 '+v.records+'レース').join('\n'):'実購入の精算済みデータがまだありません。購入記録と確定払戻を保存すると表示されます。';
  const aiMonths=(predictionData.monthly_evaluation_stats||[]).slice().sort((a,b)=>String(b.month).localeCompare(String(a.month)));
  const fundMonths=(fund.month_stats||[]).slice().sort((a,b)=>String(b.month).localeCompare(String(a.month)));
  const fm=new Map(fundMonths.map(x=>[String(x.month),x]));
  const rows=aiMonths.map(x=>({month:String(x.month),ai:x,fund:fm.get(String(x.month))||null}));
  if(monthlyEl){
   if(!rows.length)monthlyEl.textContent='月別の結果照合データがまだありません。';
   else{
    const lines=rows.map(x=>{
     const a=x.ai,f=x.fund;
     return x.month.slice(0,4)+'年'+Number(x.month.slice(4,6))+'月：\n  AI RIDE SIDE '+a.rideside_hits+'/'+a.evaluated_races+'件（'+pct(a.rideside_hit_rate)+'）／頭候補 '+pct(a.head_candidate_hit_rate)+'\n  実購入 '+(f?'回収率 '+pct(f.roi)+'・収支 '+(Number(f.net)>=0?'+':'')+yen(f.net)+'・'+f.records+'レース':'精算済み記録なし');
    });
    const eligible=rows.filter(x=>x.fund&&Number(x.fund.records)>0);
    let comparison='\n\n改善比較：比較できる実購入月がまだ2か月ありません。';
    if(eligible.length>=2){
     const newer=eligible[0],older=eligible[1],delta=Number(newer.fund.roi)-Number(older.fund.roi);
     comparison='\n\n直近2か月の実購入回収率：'+older.month+' '+pct(older.fund.roi)+' → '+newer.month+' '+pct(newer.fund.roi)+'（'+(delta>0?'+':'')+delta.toFixed(1)+'ポイント）。'+(delta>0?'前月より上昇':delta<0?'前月より低下':'前月と同水準')+'。';
    }
    monthlyEl.textContent=lines.join('\n\n')+comparison+'\n\n※AI的中率と実購入回収率は別指標です。月ごとの照合件数・精算件数も合わせて判断してください。';
   }
  }
 }catch(error){
  if(venueEl)venueEl.textContent='実購入収支を取得できません：'+(error?.message||String(error));
  if(monthlyEl)monthlyEl.textContent='月別レポートを取得できません。';
 }
}

function _analysisProgress(el,label,detail){
 if(!el)return {finish(){},stop(){}};
 el.innerHTML='<div style="font-weight:700;display:flex;justify-content:space-between;gap:8px"><span>'+label+'</span><span data-pct>0%</span></div><div style="height:10px;background:#e2e8f0;border-radius:99px;overflow:hidden;margin:8px 0"><div data-bar style="height:100%;width:0%;background:#2563eb;border-radius:99px;transition:width .35s"></div></div><div data-detail style="font-size:12px;color:#64748b">'+detail+'</div><div style="font-size:10px;color:#94a3b8;margin-top:4px">※処理工程の目安表示です。実際の完了件数とは異なります。</div>';
 const pct=el.querySelector('[data-pct]'),bar=el.querySelector('[data-bar]'),msg=el.querySelector('[data-detail]');
 const stages=[12,24,38,52,67,79,89,95];let n=0;
 const timer=setInterval(()=>{n=Math.min(n+1,stages.length);const v=stages[n-1]||95;pct.textContent=v+'%';bar.style.width=v+'%';msg.textContent=['DBへ接続','保存予想を集計','照合結果を集計','競艇場別に集計','頭候補別に集計','オッズ区分を集計','月別データを整理','表示データを整形'][n-1]||detail;},650);
 return {finish(){clearInterval(timer);pct.textContent='100%';bar.style.width='100%';msg.textContent='読み込み完了';},stop(){clearInterval(timer);}};
}
async function loadAllTimePredictionPerformance(){
 const el=document.getElementById('allTimePredictionPerformance');
 if(!el)return;
 const cached=_analysisCache.allTime;
 if(cached&&Date.now()-cached.at<60000){el.textContent=cached.text;return;}
 const progress=_analysisProgress(el,'累計分析を読み込み中','過去に保存された全レースを集計しています…');
 try{
  const response=await fetch('/api/history/performance',{cache:'no-store'});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||'集計に失敗しました');
  const pct=value=>value==null?'—':Number(value).toFixed(1)+'%';
  const lines=[
   '【全期間・保存済みAI予想の累計成績】',
   'AI予想保存：'+Number(data.predictions_saved||0)+'レース',
   '結果照合：'+Number(data.evaluated_races||0)+'レース',
   'AI順位1位の頭的中：'+Number(data.head_hits||0)+'件（'+pct(data.head_hit_rate)+'）',
   '選択頭候補内：'+Number(data.head_candidate_hits||0)+'件（'+pct(data.head_candidate_hit_rate)+'）',
   'RIDE SIDE 3連単的中：'+Number(data.rideside_hits||0)+'件（'+pct(data.rideside_hit_rate)+'）',
   '',
   '【競艇場別】',
   ...(data.venue_stats||[]).map(v=>'場'+String(v.venue_code).padStart(2,'0')+'：照合 '+v.evaluated_races+'件／頭1位 '+v.head_hits+'件（'+pct(v.head_hit_rate)+'）／頭候補 '+v.head_candidate_hits+'件（'+pct(v.head_candidate_hit_rate)+'）／3連単 '+v.rideside_hits+'件（'+pct(v.rideside_hit_rate)+'）'),
   '',
   '【頭候補の艇番別】',
   ...(data.head_stats||[]).map(h=>h.boat+'号艇：候補選出 '+h.selected_races+'回／1着 '+h.wins+'回（'+pct(h.hit_rate)+'）'),
   '',
   '【合成オッズ区分別】',
   ...(data.stake_tier_stats||[]).map(t=>t.tier+'：'+t.rideside_hits+'/'+t.evaluated_races+'件（'+pct(t.rideside_hit_rate)+'）／平均合成オッズ '+(t.average_combined_odds==null?'—':t.average_combined_odds+'倍')),
   '',
   '※この集計はDBに保存された全期間の予想・照合結果です。日別画面の結果とは対象期間が異なります。',
   '※的中率は照合済みレースのみを分母にしています。仮想回収率・実購入収支とは別指標です。',
   '※少数レースの競艇場・艇番別成績は参考値です。'
  ];
  progress.finish();
  el.textContent=lines.join('\n');
  _analysisCache.allTime={at:Date.now(),text:el.textContent};
 }catch(error){progress.stop();el.textContent='累計分析を取得できません：'+(error?.message||String(error));}
}
function renderCourseShadowComparisonCards(data,duel,date){
 const host=document.getElementById('courseShadowComparisonVisual');
 if(!host)return;
 const pct=v=>v==null?'—':Number(v).toFixed(1)+'%';
 const yen=v=>'¥'+Number(v||0).toLocaleString('ja-JP');
 const signedYen=v=>(Number(v||0)>=0?'+':'−')+yen(Math.abs(Number(v||0)));
  const metric=(label,value,sub='')=>'<div style="padding:11px 12px;background:#fff;border:1px solid rgba(100,116,139,.28);border-radius:12px;min-width:0;min-height:76px;box-sizing:border-box;color:#334155"><div style="font-size:12px;line-height:1.4;color:#475569!important">'+label+'</div><strong style="display:block!important;font-size:21px!important;line-height:1.35!important;overflow-wrap:anywhere;margin-top:2px;color:#0f172a!important;-webkit-text-fill-color:#0f172a!important;opacity:1!important">'+value+'</strong>'+(sub?'<small style="display:block;font-size:11px;line-height:1.4;color:#475569!important;margin-top:2px">'+sub+'</small>':'')+'</div>';
 const current=data.current||{},experimental=data.experimental||{};
 const dailyN=Number(data.eligible_shadow_races||0);
 const dailyCard=(label,color,bg,v)=>'<section style="border:1px solid '+color+';border-radius:15px;padding:14px;background:'+bg+';min-width:0;box-sizing:border-box"><div style="font-weight:850;color:'+color+';font-size:17px;line-height:1.4;margin-bottom:11px">'+label+'</div><div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px">'+metric('頭1位的中',pct(v.head_hit_rate),dailyN+'レース対象')+metric('頭候補内',pct(v.candidate_hit_rate),dailyN+'レース対象')+metric('RIDE SIDE',pct(v.rideside_hit_rate),dailyN+'レース対象')+metric('比較対象',dailyN+'レース')+'</div></section>';
 const focusedDaily=data.focused_model||{};
 const focusedDailyCard='<section style="border:1px solid #15803d;border-radius:15px;padding:14px;background:#f0fdf4;min-width:0;box-sizing:border-box"><div style="font-weight:850;color:#15803d;font-size:17px;line-height:1.4;margin-bottom:6px">改善実験AI｜6点分散型</div><div style="font-size:11px;color:#475569;margin-bottom:9px">緑｜実験AIの上位2頭から各3点。両方の頭候補をカバー</div><div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px">'+metric('6点・3連単的中',pct(focusedDaily.six_ticket_hit_rate),String(focusedDaily.six_ticket_hits||0)+'件')+metric('対象レース',String(focusedDaily.races??dailyN)+'レース')+metric('1位頭が勝った時',pct(focusedDaily.head1_conditional_six_hit_rate),String(focusedDaily.head1_six_hits||0)+'/'+String(focusedDaily.head1_wins||0)+'件')+metric('2位頭が勝った時',pct(focusedDaily.head2_conditional_six_hit_rate),String(focusedDaily.head2_six_hits||0)+'/'+String(focusedDaily.head2_wins||0)+'件')+'</div></section>';
 const official=duel?.ticket_simulation||{}, odds=duel?.odds_simulation||{};
 const sampleN=Number(official.evaluated_races||0);
 const modelCard=(label,color,bg,v,sub)=>'<section style="border:1px solid '+color+';border-radius:14px;padding:11px;background:'+bg+';min-width:0"><div style="font-weight:800;color:'+color+';font-size:14px;margin-bottom:8px">'+label+'</div><div style="font-size:11px;color:#64748b;margin-bottom:7px">'+sub+'</div><div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px">'+metric('的中',sampleN?String(v?.hits||0)+'/'+sampleN:'未集計',sampleN?pct(v?.hit_rate):'公式払戻データ待ち')+metric('回収率',pct(v?.roi))+metric('購入総額',yen(v?.stake))+metric('払戻総額',yen(v?.payout))+metric('収支',signedYen(v?.net))+metric('トリガミ',String(v?.torigami||0)+'件',pct(v?.torigami_rate))+'</div></section>';
 let html='<section style="border:2px solid #16a34a;border-radius:17px;padding:12px;background:linear-gradient(145deg,#f0fdf4,#fff);margin:10px 0 14px"><div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px"><div><div style="font-size:19px;font-weight:900;color:#0f172a">📸 スクショおすすめ｜3モデル比較</div><div style="font-size:12px;color:#475569">このカード全体が比較結果の保存ポイントです</div></div><span style="background:#dcfce7;color:#166534;padding:5px 9px;border-radius:99px;font-size:11px;font-weight:800">保存推奨</span></div><div style="font-size:14px;font-weight:800;color:#0f172a!important;margin:0 0 8px">累計・公式払戻シミュレーション｜払戻照合済み '+sampleN+'レース</div><div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:8px">'+modelCard('現行AI','#2563eb','#eff6ff',official.current,'青｜28点')+modelCard('実験AI','#7c3aed','#f5f3ff',official.course_model,'紫｜28点')+modelCard('改善実験AI','#15803d','#f0fdf4',official.focused_model,'緑｜上位2頭から各3点')+'</div><div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:10px"><button id="savedPayoutBackfillButton" type="button" onclick="startSavedPayoutBackfill()" style="border:0;border-radius:10px;background:#175cd3;color:#fff;padding:11px 14px;font-weight:800">公式払戻データを一括補完（直近30日）</button><span style="font-size:11px;color:#475569">対象日ごとに結果・3連単払戻を再取得します。</span></div><div style="font-size:11px;color:#64748b;margin-top:9px">※各レース5,000円の理論配分。実購入成績ではありません。直近30日以内の払戻取得済みレースだけを集計します。</div></section>';
 const oddsN=Number(odds.evaluated_races||0);
 if(!oddsN){
  html+='<section style="border:1px solid #f87171;border-radius:13px;background:#fff1f2;padding:12px;margin:10px 0"><div style="font-weight:900;color:#b91c1c">⚠ 締切前オッズ比較｜データ不足</div><div style="font-size:13px;color:#7f1d1d;margin-top:5px">比較対象 '+oddsN+'レース｜T-5分 '+Number(odds.used_t5||0)+'件／T-10分 '+Number(odds.used_t10||0)+'件</div><div style="font-size:12px;color:#7f1d1d;margin-top:4px">この欄はオッズ保存が始まるまでスクショ対象外です。</div></section>';
 }else{
  html+='<section style="border:1px solid #f59e0b;border-radius:13px;background:#fffbeb;padding:12px;margin:10px 0"><div style="font-weight:800;color:#92400e">締切前オッズの理論比較｜'+oddsN+'レース（T-5分 '+Number(odds.used_t5||0)+'／T-10分 '+Number(odds.used_t10||0)+'）</div></section>';
 }
 html+='<section style="border:2px solid #60a5fa;border-radius:16px;padding:12px;background:#eff6ff;margin:10px 0"><div style="font-size:18px;font-weight:900;color:#1d4ed8;margin-bottom:4px">📅 選択日レポート｜'+date+'</div><div style="font-size:12px;color:#475569;margin-bottom:9px">この日だけの比較結果。累計成績とは別集計です。</div><div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:12px;align-items:stretch">'+dailyCard('現行AI','#2563eb','#eff6ff',current)+dailyCard('実験AI','#7c3aed','#f5f3ff',experimental)+focusedDailyCard+'</div><div style="margin-top:9px;font-size:12px;color:#475569">保存予想・結果評価 '+Number(data.evaluated_races||0)+'件／同条件比較 '+dailyN+'件／履歴不足除外 '+Number(data.excluded_missing_historical_course_data||0)+'件</div></section>';
 html+='<div style="text-align:center;color:#64748b;font-size:11px;margin:8px 0">詳細な順位変動・不足原因は下の「詳細データ」を確認してください。</div>';
 host.innerHTML=html;
}
async function startSavedPayoutBackfill(){
 const visual=document.getElementById('courseShadowComparisonVisual');
 const button=document.getElementById('savedPayoutBackfillButton');
 if(button){button.disabled=true;button.textContent='払戻データを補完中…';}
 if(visual)visual.insertAdjacentHTML('afterbegin','<div id="savedPayoutBackfillStatus" role="status" style="padding:12px;margin:8px 0;border:1px solid #93c5fd;border-radius:12px;background:#eff6ff;color:#1d4ed8;font-weight:700">保存済み予想の日付を確認しています…</div>');
 const statusEl=()=>document.getElementById('savedPayoutBackfillStatus');
 try{
  const started=await fetch('/api/results/backfill-saved-payouts',{method:'POST',cache:'no-store'});
  const startData=await started.json();
  if(!started.ok)throw new Error(startData.detail||'払戻補完を開始できませんでした');
  const poll=async()=>{
   const response=await fetch('/api/results/backfill-saved-payouts/status',{cache:'no-store'});
   const data=await response.json();
   if(!response.ok)throw new Error(data.detail||'進捗を取得できません');
   const el=statusEl();
   if(el){
    const progress=Number(data.dates_total||0)?Math.round(Number(data.dates_done||0)/Number(data.dates_total)*100):0;
    el.textContent=data.running
     ?'払戻補完中 '+progress+'%｜日付 '+Number(data.dates_done||0)+'/'+Number(data.dates_total||0)+'｜処理日 '+(data.current_date||'準備中')+'｜保存 '+Number(data.saved_races||0)+'レース'
     :'払戻補完完了｜処理日 '+Number(data.dates_done||0)+'/'+Number(data.dates_total||0)+'｜結果保存 '+Number(data.saved_races||0)+'レース｜予想照合 '+Number(data.evaluated_predictions||0)+'レース｜エラー '+(data.errors||[]).length+'件'+(data.error?'｜'+data.error:'');
   }
   if(data.running){window.setTimeout(poll,2500);return;}
   if(button){button.disabled=false;button.textContent='公式払戻データを再補完';}
   if(data.error)throw new Error(data.error);
   await loadCourseShadowComparison();
  };
  await poll();
 }catch(error){
  const el=statusEl();
  if(el)el.textContent='払戻補完エラー：'+(error?.message||String(error));
  if(button){button.disabled=false;button.textContent='公式払戻データを再試行';}
 }
}
async function loadCourseShadowComparison(){
 const el=document.getElementById('courseShadowComparison');
 const visual=document.getElementById('courseShadowComparisonVisual');
 if(!el){alert('比較結果欄が見つかりません。ページを再読み込みしてください。');return;}
 const dateInput=document.getElementById('auditDate');
 let selectedDate=String(dateInput?.value||'').trim();
 if(!selectedDate){
  selectedDate=localDateString();
  if(dateInput)dateInput.value=selectedDate;
 }
 const dateMatch=selectedDate.match(/^(\d{4})-(\d{2})-(\d{2})$/);
 const parsedDate=dateMatch?new Date(Number(dateMatch[1]),Number(dateMatch[2])-1,Number(dateMatch[3])):null;
 if(!dateMatch||!parsedDate||parsedDate.getFullYear()!==Number(dateMatch[1])||parsedDate.getMonth()!==Number(dateMatch[2])-1||parsedDate.getDate()!==Number(dateMatch[3])){
  const message='検証対象日が正しくありません。日付欄を選び直してください。';
  el.textContent=message;
  if(visual)visual.textContent=message;
  return;
 }
 el.textContent='比較を開始しました。サーバーからデータを取得しています…';
 if(visual)visual.innerHTML='<div role="status" style="padding:12px;border:1px solid #93c5fd;border-radius:12px;background:#eff6ff;color:#1d4ed8;font-weight:700">'+selectedDate+' の現行AI・実験AIを比較しています…</div>';
 const dateKey=selectedDate.replaceAll('-','');
 const cacheKey='shadow:'+dateKey,cached=_analysisCache[cacheKey];
 if(cached&&Date.now()-cached.at<60000){el.textContent=cached.text;return;}
 if(visual)visual.innerHTML='<div role="status" style="padding:12px;border:1px solid #93c5fd;border-radius:12px;background:#eff6ff;color:#1d4ed8;font-weight:700">比較データを読み込んでいます…</div>';
 const progress=_analysisProgress(el,'現行AI vs 実験AIを比較中','対象日前の公式Kファイル履歴を読み込んでいます…');
 let compareStage='比較APIのURLを準備中';
 try{
  compareStage='比較ジョブを登録中（対象日 '+dateKey+'）';
  const startResponse=await fetch('/api/history/course-shadow/compare/start?race_date='+encodeURIComponent(dateKey),{method:'POST',cache:'no-store'});
  const startText=await startResponse.text();
  let startData;
  try{startData=JSON.parse(startText);}catch(e){throw new Error('比較ジョブ登録に失敗しました。HTTP '+startResponse.status+' / '+startText.slice(0,160));}
  if(!startResponse.ok)throw new Error(startData.detail||'比較ジョブを開始できませんでした');
  const jobId=startData.job_id;
  if(!jobId)throw new Error('比較ジョブIDが返されませんでした');
  compareStage='バックグラウンド比較を実行中';
  let data=null,jobStatus=null;
  for(let poll=0;poll<400;poll++){
   await new Promise(resolve=>setTimeout(resolve,3000));
   const statusResponse=await fetch('/api/history/course-shadow/compare/status/'+encodeURIComponent(jobId),{cache:'no-store'});
   const statusText=await statusResponse.text();
   try{jobStatus=JSON.parse(statusText);}catch(e){throw new Error('比較状況の取得に失敗しました。HTTP '+statusResponse.status+' / '+statusText.slice(0,160));}
   if(!statusResponse.ok)throw new Error(jobStatus.detail||'比較状況を取得できませんでした');
   if(jobStatus.status==='completed'){data=jobStatus.result;break;}
   if(jobStatus.status==='failed')throw new Error(jobStatus.error||'比較処理に失敗しました');
   if(poll%5===0){
    const message='比較をバックグラウンド実行中… '+Math.min(99,Math.round((poll+1)/400*100))+'%';
    el.textContent=message;
    if(visual)visual.textContent=message;
   }
  }
  if(!data)throw new Error('比較処理が20分以内に完了しませんでした。ジョブID：'+jobId);
  const pct=v=>v==null?'—':Number(v).toFixed(1)+'%';
  const cur=data.current||{},exp=data.experimental||{};
  const delta=(key)=>cur[key+'_hit_rate']==null||exp[key+'_hit_rate']==null?'—':(exp[key+'_hit_rate']-cur[key+'_hit_rate']>0?'+':'')+(exp[key+'_hit_rate']-cur[key+'_hit_rate']).toFixed(1)+'pt';
  // Append the existing all-time AI duel simulations to this date-specific
  // shadow report. Keep their population clearly separated from the selected date.
  const duelLines=[];
  let duelData=null;
  try{
   const duelResponse=await fetch('/api/verification/ai-duel',{cache:'no-store'});
   const duel=await duelResponse.json();
   duelData=duel;
   if(!duelResponse.ok||duel.enabled===false)throw new Error(duel.error||'累計対決データを取得できません');
   const yen=v=>'¥'+Number(v||0).toLocaleString('ja-JP');
   const simRow=(label,v,n)=>label+'：的中 '+Number(v?.hits||0)+'/'+n+'（'+pct(v?.hit_rate)+'）／購入 '+yen(v?.stake)+'／払戻 '+yen(v?.payout)+'／収支 '+(Number(v?.net)>=0?'+':'')+yen(v?.net)+'／回収率 '+pct(v?.roi)+'／トリガミ '+Number(v?.torigami||0)+'件';
   const official=duel.ticket_simulation||{};
   const odds=duel.odds_simulation||{};
   duelLines.push(
    '',
    '【累計・買い目収支比較（全期間／選択日とは別集計）】',
    '公式払戻・5,000円／28点：比較 '+Number(official.evaluated_races||0)+'レース',
    simRow('現行AI',official.current||{},Number(official.evaluated_races||0)),
    simRow('実験AI（コース情報モデル）',official.course_model||{},Number(official.evaluated_races||0)),
    simRow('改善実験AI（上位6点）',official.focused_model||{},Number(official.evaluated_races||0)),
    '締切前オッズ・5,000円：比較 '+Number(odds.evaluated_races||0)+'レース（T-5分 '+Number(odds.used_t5||0)+'／T-10分 '+Number(odds.used_t10||0)+'）',
    simRow('現行AI',odds.current||{},Number(odds.evaluated_races||0)),
    simRow('実験AI（コース情報モデル）',odds.course_model||{},Number(odds.evaluated_races||0)),
    simRow('改善実験AI（上位6点）',odds.focused_model||{},Number(odds.evaluated_races||0)),
    '改善実験AIは実験AIの上位2頭からRIDE SIDE各3点を選択。6点の優先順は頭候補ごとに交互。',
    '配分：'+(odds.allocation_rule||official.allocation_rule||'保存済みの比較条件を使用'),
    '※公式払戻シミュレーションと締切前オッズシミュレーションは理論値です。実購入の収支ではありません。'
   );
  }catch(duelError){
   duelLines.push('','【累計・買い目収支比較】取得できません：'+(duelError?.message||String(duelError)));
  }
  const lines=[
   '【'+selectedDate+' 現行AI vs 実験AI】',
   '保存予想・結果の評価対象：'+Number(data.evaluated_races||0)+'レース',
   '同条件で比較できたレース：'+Number(data.eligible_shadow_races||0)+'レース',
   '過去の進入コース別データ不足で除外：'+Number(data.excluded_missing_historical_course_data||0)+'レース',
   '',
   '【選手番号の取得元】',
   '保存済み予想スナップショット：'+Number(data.racer_number_sources?.saved_prediction_snapshot||0)+'艇',
   '過去公式Kファイルの選手名一致：'+Number(data.racer_number_sources?.unique_official_name_match||0)+'艇',
   '同日公式Kファイル：'+Number(data.racer_number_sources?.same_day_official_k||0)+'艇',
   '',
   '【不足原因（艇単位の件数）】',
   '公式選手番号を照合できない：'+Number(data.missing_boat_reasons?.missing_official_racer_id||0)+'艇',
   '保存済み進入コースがない：'+Number(data.missing_boat_reasons?.missing_saved_entry_course||0)+'艇',
   '対象日前の同コース出走が3走未満：'+Number(data.missing_boat_reasons?.prior_starts_below_3||0)+'艇',
   '',
   '【不足サンプル】（最大60艇）',
   ...(data.missing_boat_samples||[]).slice(0,60).map(x=>'場'+x.venue_code+' '+x.race_no+'R '+x.boat_no+'号艇：選手'+(x.racer_number??'不明')+'／進入'+(x.entry_course??'不明')+'／過去'+x.prior_starts+'走／'+({missing_official_racer_id:'選手番号なし',missing_saved_entry_course:'進入コースなし',prior_starts_below_3:'3走未満'}[x.reason]||x.reason)),
   '',
   '項目　　　現行AI　　　実験AI　　　差',
   '頭1位的中　'+pct(cur.head_hit_rate)+'　'+pct(exp.head_hit_rate)+'　'+delta('head'),
   '頭候補内　 '+pct(cur.candidate_hit_rate)+'　'+pct(exp.candidate_hit_rate)+'　'+delta('candidate'),
   'RIDE SIDE　'+pct(cur.rideside_hit_rate)+'　'+pct(exp.rideside_hit_rate)+'　'+delta('rideside'),
   '',
   '【順位変動診断】',
   '6艇の順位が変化：'+Number(data.ranking_diagnostics?.races_with_any_rank_change||0)+'レース（'+(data.ranking_diagnostics?.rank_change_rate??'—')+'%）',
   '1位が入れ替わった：'+Number(data.ranking_diagnostics?.first_place_changed||0)+'レース（'+(data.ranking_diagnostics?.first_place_change_rate??'—')+'%）',
   '上位2艇の組み合わせが変化：'+Number(data.ranking_diagnostics?.top_two_members_changed||0)+'レース（'+(data.ranking_diagnostics?.top_two_change_rate??'—')+'%）',
   '',
   '【片方だけ的中した件数】',
   '頭1位：現行AIのみ '+Number(data.ranking_diagnostics?.current_only_head_hit||0)+'／実験AIのみ '+Number(data.ranking_diagnostics?.experimental_only_head_hit||0),
   '頭候補内：現行AIのみ '+Number(data.ranking_diagnostics?.current_only_candidate_hit||0)+'／実験AIのみ '+Number(data.ranking_diagnostics?.experimental_only_candidate_hit||0),
   'RIDE SIDE：現行AIのみ '+Number(data.ranking_diagnostics?.current_only_rideside_hit||0)+'／実験AIのみ '+Number(data.ranking_diagnostics?.experimental_only_rideside_hit||0),
   '',
   '【順位変動レース一覧】（最大60レース）',
   ...(data.rank_change_samples||[]).map(x=>'場'+x.venue_code+' '+x.race_no+'R：現行 '+x.current_order.join('-')+' → 実験 '+x.experimental_order.join('-')+'／結果 '+x.actual_order.join('-')+'／'+(x.first_place_changed?'1位変更':'1位同じ')+'／'+(x.top_two_members_changed?'上位2艇変更':'上位2艇同じ')),
   ...duelLines,
   '',
   '【比較条件】',
   data.method||'対象レースより前の公式Kファイル履歴を使用。',
   data.note||'同じ保存済み6艇データで比較。',
   '※実験AIはシャドー検証のみ。現行AIの予想・買い目・保存成績は変更していません。',
   '※対象日前の進入コース別データが3走未満のレースは比較対象外です。'
  ];
  progress.finish();
  el.textContent=lines.join('\n');
  renderCourseShadowComparisonCards(data,duelData,selectedDate);
  _analysisCache[cacheKey]={at:Date.now(),text:el.textContent};
 }catch(error){
  progress.stop();
  const detail='比較エラー：'+(error?.message||String(error))+'（発生段階：'+compareStage+'）';
  el.textContent=detail;
  if(visual)visual.textContent=detail;
 } 
}


function renderFundBacktestCumulativeChart(items){
 const panel=document.getElementById('fundBtChartPanel'),host=document.getElementById('fundBtCumulativeChart'),summary=document.getElementById('fundBtChartSummary');
 if(!panel||!host||!summary)return;
 const rows=(Array.isArray(items)?items:[]).filter(x=>Number.isFinite(Number(x.flat_profit))).slice().sort((a,b)=>String(a.date||'').localeCompare(String(b.date||''))||Number(a.venue||0)-Number(b.venue||0)||Number(a.race_no||0)-Number(b.race_no||0));
 if(!rows.length){panel.style.display='none';return;}
 let flat=0,be=0;const pts=rows.map((r,i)=>{flat+=Number(r.flat_profit||0);if(r.break_even_feasible&&r.break_even_profit!=null)be+=Number(r.break_even_profit||0);return {i,flat,be};});
 const vals=pts.flatMap(p=>[p.flat,p.be]).concat([0]);let min=Math.min(...vals),max=Math.max(...vals);if(min===max){min-=1000;max+=1000;}const pad=(max-min)*.12;min-=pad;max+=pad;
 const W=760,H=320,L=70,R=18,T=20,B=38,iw=W-L-R,ih=H-T-B,x=i=>L+(pts.length<=1?iw/2:i/(pts.length-1)*iw),y=v=>T+(max-v)/(max-min)*ih;
 const path=k=>pts.map((p,i)=>(i?'L':'M')+x(i).toFixed(1)+','+y(p[k]).toFixed(1)).join(' ');
 const grid=Array.from({length:6},(_,i)=>min+(max-min)*i/5).map(v=>'<line x1="'+L+'" y1="'+y(v)+'" x2="'+(W-R)+'" y2="'+y(v)+'" stroke="#29445e" stroke-dasharray="4 5"/><text x="'+(L-8)+'" y="'+(y(v)+4)+'" fill="#a9bfd4" font-size="11" text-anchor="end">'+Math.round(v).toLocaleString('ja-JP')+'</text>').join('');
 const labels='<text x="'+L+'" y="'+(H-10)+'" fill="#a9bfd4" font-size="11">'+(rows[0].date||'')+'</text><text x="'+(W-R)+'" y="'+(H-10)+'" fill="#a9bfd4" font-size="11" text-anchor="end">'+(rows[rows.length-1].date||'')+'</text>';
 host.innerHTML='<svg viewBox="0 0 '+W+' '+H+'" style="display:block;width:100%;height:auto" xmlns="http://www.w3.org/2000/svg"><rect width="'+W+'" height="'+H+'" fill="#0b1e32"/>'+grid+'<line x1="'+L+'" y1="'+y(0)+'" x2="'+(W-R)+'" y2="'+y(0)+'" stroke="#f4f7fb" stroke-width="1.6"/><path d="'+path('flat')+'" fill="none" stroke="#ff5b62" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"/><path d="'+path('be')+'" fill="none" stroke="#42d7b0" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"/>'+labels+'</svg>';
 const yen=n=>Math.round(n).toLocaleString('ja-JP')+'円',last=pts[pts.length-1];summary.textContent='対象 '+rows.length+'レース｜均等配分 累積 '+yen(last.flat)+'｜トリガミ回避配分 累積 '+yen(last.be)+'（配分成立レースのみ。成立しないレースは投資0円として線を維持）';panel.style.display='block';
}
async function runFundAllocationBacktest(){
 const start=document.getElementById('fundBtStart')?.value||'';
 const end=document.getElementById('fundBtEnd')?.value||'';
 const budget=Number(document.getElementById('fundBtBudget')?.value||5000);
 const out=document.getElementById('fundBtStatus');
 const button=document.getElementById('fundBtRunButton');
 if(!start||!end||start>end){out.textContent='開始日と終了日を正しく指定してください。';return;}
 if(!Number.isInteger(budget)||budget<100||budget>100000){out.textContent='予算は100〜100,000円の範囲で指定してください。';return;}
 button.disabled=true;
 button.classList.add('is-running');
 let btProgress=3;
 const btStartedAt=Date.now();
 button.textContent='検証中… '+btProgress+'%';
 out.textContent='保存済みの買い目・オッズ・結果を照合しています…\n進捗表示は処理時間から算出した目安です（サーバーの実処理率ではありません）。';
 const btProgressTimer=setInterval(()=>{
  const elapsed=Date.now()-btStartedAt;
  btProgress=Math.min(95,3+Math.floor(elapsed/60000*92));
  button.textContent='検証中… '+btProgress+'%';
 },500);
 let btPhase='開始処理';
 const oldChart=document.getElementById('fundBtChartPanel');
 const oldDetail=document.getElementById('fundBtRaceDetails');
 if(oldChart)oldChart.style.display='none';
 if(oldDetail)oldDetail.remove();
 try{
  btPhase='リクエスト条件作成';
  const qs=new URLSearchParams({start_date:start.replaceAll('-',''),end_date:end.replaceAll('-',''),budget:String(budget)});
  btPhase='API通信';
  const response=await fetch('/api/history/fund-allocation-backtest?'+qs.toString(),{cache:'no-store',headers:{'Accept':'application/json'}});
  btPhase='レスポンス読込';
  const responseText=await response.text();
  const contentType=response.headers.get('content-type')||'不明';
  let data;
  try{data=JSON.parse(responseText);}catch(parseError){
   const excerpt=String(responseText||'').replace(/\\s+/g,' ').slice(0,240);
   throw new Error('HTTP '+response.status+'／Content-Type '+contentType+'／JSON解析失敗：'+excerpt);
  }
  if(!response.ok)throw new Error('HTTP '+response.status+'：'+(data.detail||'検証に失敗しました'));
  btPhase='結果表示';
  const yen=n=>Number(n||0).toLocaleString('ja-JP')+'円';
  const pct=n=>n==null?'—':Number(n).toFixed(1)+'%';
  const names={1:'桐生',2:'戸田',3:'江戸川',4:'平和島',5:'多摩川',6:'浜名湖',7:'蒲郡',8:'常滑',9:'津',10:'三国',11:'びわこ',12:'住之江',13:'尼崎',14:'鳴門',15:'丸亀',16:'児島',17:'宮島',18:'徳山',19:'下関',20:'若松',21:'芦屋',22:'福岡',23:'唐津',24:'大村'};
  const flat=data.flat||{},be=data.break_even||{};
  const comparisonLabels={
   point:{'14':'14点','18':'18点','28':'28点'},
   head:{top_ai_head_rideside14:'AI頭1位固定',top2_exhibition_st_odds_rideside14:'AI上位2艇＋展示ST＋オッズ',course1_vs_ai_head_rideside14:'1コース vs AI頭'},
   selection:{current_first14:'現行先頭14点',ai_priority:'AI優先14点',odds_adjusted:'オッズ調整14点'},
   weight:{ai40_odds60:'AI40%：オッズ60%',ai50_odds50:'AI50%：オッズ50%',ai60_odds40:'AI60%：オッズ40%'}
  };
  const rankLines=(title,source,labels,kind='standard')=>{
   const rows=Object.entries(source||{}).map(([key,value])=>({key,label:labels[key]||key,value,be:value?.break_even||{},flat:value?.flat||{}}))
    .sort((a,b)=>(Number(b.be.roi)||-1)-(Number(a.be.roi)||-1));
   if(!rows.length)return [];
   return [title,...rows.map((row,index)=>{
    const b=row.be, f=row.flat;
    const extra=kind==='head'?'｜頭的中率 '+pct(b.head_hit_rate):'';
    const count=kind==='point'?'｜除外 '+Number(row.value.excluded||0):'';
    return (index+1)+'. '+row.label+'｜回避ROI '+pct(b.roi)+'｜均等ROI '+pct(f.roi)+
      '｜対象 '+Number(b.races||0)+'R｜的中 '+Number(b.hits||0)+
      '｜トリガミ '+Number(b.tragami||0)+'（'+pct(b.tragami_rate)+'）'+extra+count;
   }), ''];
  };
  const comparisonLines=[
   ...rankLines('【点数別ランキング：回避配分ROI順】',data.point_comparison,comparisonLabels.point,'point'),
   ...rankLines('【頭候補方式ランキング：回避配分ROI順】',data.head_axis_comparison,comparisonLabels.head,'head'),
   ...rankLines('【14点の選び方ランキング：回避配分ROI順】',data.selection_comparison,comparisonLabels.selection),
   ...rankLines('【AI・オッズ重みランキング：回避配分ROI順】',data.weight_comparison,comparisonLabels.weight)
  ];
  const segmentTitles={venue:'場別',head:'AI頭候補別',winning_odds:'決着3連単オッズ帯別（結果分類）',exhibition_rank:'AI1位艇の展示評価別'};
  const segmentLines=['【条件別ROI診断：1レース予算内・均等配分】',
   ...Object.entries(data.segment_analysis||{}).flatMap(([kind,rows])=>{
    const sorted=(rows||[]).slice().sort((x,y)=>(Number(y.roi)||-1)-(Number(x.roi)||-1));
    return [segmentTitles[kind]||kind,...sorted.map(x=>
      x.label+'｜ROI '+pct(x.roi)+'｜対象 '+x.races+'R｜的中 '+x.hits+'｜収支 '+yen(x.profit)+
      (x.sample_reliable?'':'｜サンプル少')
    )];
   }),
   '※場別・頭候補別・展示評価別は全レース1レース予算内の均等配分で比較。決着オッズ帯は結果確定後の分類で事前予測条件ではありません。30R未満は参考値。',
   ''
  ];

  const raceDetailLines=(data.items||[]).map(x=>{
   const venue=names[Number(x.venue)]||('場'+x.venue);
   const capture=x.capture||{};
   const ticketLines=(x.break_even_tickets||[]).map(t=>'  '+t.ticket+'｜'+Number(t.odds).toFixed(1)+'倍｜'+yen(t.stake)+'購入｜払戻 '+yen(t.gross_return));
   return x.date+' '+venue+' '+x.race_no+'R｜'+x.status+
    '｜均等 '+yen(x.flat_profit)+
    '｜回避配分 '+(x.break_even_profit==null?'対象外':yen(x.break_even_profit))+
    '｜最低払戻 '+yen(x.minimum_payout)+
    (x.break_even_feasible?'｜予算内成立':'｜予算内で全点保証不可')+
    '\\n  オッズ取得元：'+(capture.source||'不明')+'｜区分：'+(capture.phase||'不明')+'｜取得時刻：'+(capture.captured_at||'不明')+
    (ticketLines.length?'\\n  【回避配分の買い目別内訳】\\n'+ticketLines.join('\n'):'');
  });
  const summaryLines=[
   '【トリガミ検証・結果概要】',
   '期間：'+start+' ～ '+end+' ／ 予算 '+yen(data.budget)+'／レース',
   '保存AI予想＋結果：'+data.races_found+'R｜検証可能：'+data.tested+'R｜オッズ不足：'+data.missing_odds+'R',
   '',
   '【均等配分】投資 '+yen(flat.stake)+'｜払戻 '+yen(flat.estimated_return),
   '収支 '+yen(flat.profit)+'｜回収率 '+pct(flat.roi)+'｜的中 '+flat.hits+'｜トリガミ '+flat.tragami,
   '',
   '【トリガミ回避配分】投資 '+yen(be.stake)+'｜払戻 '+yen(be.estimated_return),
   '収支 '+yen(be.profit)+'｜回収率 '+pct(be.roi)+'｜的中 '+be.hits+'｜トリガミ '+be.tragami,
   '配分成立 '+Number(be.races||0)+'R｜予算内で成立せず '+Number(be.excluded_unallocatable||data.unallocatable||0)+'R',
   '',
   '【判定】トリガミ件数だけでなく、除外レース数と収支も合わせて評価してください。',
   '払戻は保存オッズによる推定値です。公式確定払戻・実購入実績ではありません。'
  ];
  out.textContent=summaryLines.join('\n');
  let detail=document.getElementById('fundBtRaceDetails');
  if(!detail){
   detail=document.createElement('details');
   detail.id='fundBtRaceDetails';
   detail.style.cssText='margin-top:10px;padding:12px;border:1px solid #456584;border-radius:12px;background:#091a2b;color:#eaf4ff';
   const summary=document.createElement('summary');
   summary.textContent='比較ランキング・条件別診断・レース別詳細を開く';
   summary.style.cssText='cursor:pointer;font-weight:800;padding:6px 2px';
   const pre=document.createElement('pre');
   pre.id='fundBtRaceDetailsText';
   pre.style.cssText='white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;line-height:1.6;max-height:65vh;overflow:auto;margin-top:10px';
   detail.append(summary,pre);
   out.insertAdjacentElement('afterend',detail);
  }
  const apifyDiag=data.apify_diagnostics||{};
  const apifyDiagnosticLines=[
   '【Apifyオッズ読込診断】',
   '保存レース数：'+Number(apifyDiag.stored_rows||0),
   '予想・結果と一致：'+Number(apifyDiag.matching_prediction_result_races||0),
   '120点そろった保存データ：'+Number(apifyDiag.usable_120_point_rows||0),
   '今回の検証で実際に採用：'+Number(apifyDiag.selected_for_backtest||0),
   apifyDiag.note||'',
   ''
  ];
  const sourceDiag=data.odds_source_diagnostics||{};
  const apifyCompare=data.apify_comparison||{};
  const sourceDiagnosticLines=[
   '【オッズ採用元の内訳】',
   '通常オッズ履歴を採用：'+Number(sourceDiag.snapshot_used||0),
   'Apifyを採用：'+Number(sourceDiag.apify_used||0),
   '通常オッズを優先（Apify比較可能）：'+Number(sourceDiag.snapshot_available_apify_not_selected||0),
   '買い目全点のオッズ不足：'+Number(sourceDiag.no_complete_source||0),
   '',
   '【同一レース・同一買い目・同一予算でのオッズ比較（均等配分）】',
   '比較対象：Apify '+Number(apifyCompare.races||0)+'R ／ 通常オッズ '+Number((data.snapshot_comparison||{}).races||0)+'R',
   '通常オッズ｜的中 '+Number((data.snapshot_comparison||{}).hits||0)+'R｜トリガミ '+Number((data.snapshot_comparison||{}).torigami||0)+'R｜ROI '+(Number((data.snapshot_comparison||{}).stake||0)>0?(Number((data.snapshot_comparison||{}).estimated_return||0)/Number((data.snapshot_comparison||{}).stake||1)*100).toFixed(1):'0.0')+'%｜収支 '+Number((data.snapshot_comparison||{}).profit||0).toLocaleString()+'円',
   'Apify｜的中 '+Number(apifyCompare.hits||0)+'R｜トリガミ '+Number(apifyCompare.torigami||0)+'R｜ROI '+(Number(apifyCompare.stake||0)>0?(Number(apifyCompare.estimated_return||0)/Number(apifyCompare.stake||1)*100).toFixed(1):'0.0')+'%｜収支 '+Number(apifyCompare.profit||0).toLocaleString()+'円',
   '※同じレース・買い目・予算で比較。推定払戻であり公式払戻ではありません。',
   ''
  ];
  const thresholdData=data.matched_odds_threshold_comparison||{};
  const thresholdLines=['【30R・50R・100Rの累積比較】'];
  for(const target of ['30','50','100']){
   const pair=thresholdData[target]||{};
   const snap=pair.snapshot||{}, ap=pair.apify||{};
   const fmt=(x)=>Number(x||0).toLocaleString();
   const status=(x)=>Number(x.races||0)+'/'+target+'R'+(x.target_reached?'（到達）':'（データ蓄積中）');
   thresholdLines.push(target+'R基準｜比較対象 '+status(snap));
   thresholdLines.push('通常オッズ：ROI '+Number(snap.roi||0).toFixed(1)+'%｜収支 '+fmt(snap.profit)+'円｜的中 '+Number(snap.hits||0)+'｜トリガミ '+Number(snap.torigami||0)+'（的中内 '+Number(snap.torigami_rate||0).toFixed(1)+'%）');
   thresholdLines.push('Apify：ROI '+Number(ap.roi||0).toFixed(1)+'%｜収支 '+fmt(ap.profit)+'円｜的中 '+Number(ap.hits||0)+'｜トリガミ '+Number(ap.torigami||0)+'（的中内 '+Number(ap.torigami_rate||0).toFixed(1)+'%）');
  }
  thresholdLines.push(data.matched_odds_comparison_note||'');
  thresholdLines.push('');
  const diagnostics=[
   ...apifyDiagnosticLines,
   ...sourceDiagnosticLines,
   ...thresholdLines,
   ...comparisonLines,
   ...segmentLines,
   '',
   '【レース別詳細】',
   ...raceDetailLines
  ];
  detail.querySelector('summary').textContent='比較ランキング・条件別診断・レース別詳細を開く（'+raceDetailLines.length+'R）';
  detail.querySelector('pre').textContent=diagnostics.join('\n')||'詳細データはありません。';
   renderFundBacktestCumulativeChart(data.items||[]);
 }catch(error){out.textContent='検証エラー（'+btPhase+'）：'+(error?.message||String(error));}
 finally{
  clearInterval(btProgressTimer);
  button.disabled=false;button.classList.remove('is-running');
  button.textContent='過去データで配分検証';
 }
}
(function initFundBacktestDates(){
 const end=document.getElementById('fundBtEnd'),start=document.getElementById('fundBtStart');
 if(!end||!start)return;
 const today=localDateString?localDateString():new Date().toISOString().slice(0,10);
 end.value=today;
 const d=new Date(today+'T12:00:00');d.setDate(d.getDate()-29);
 start.value=d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
})();

async function rebuildHistoricalBacktest(){
  const el=document.getElementById('historicalBacktestStatus');
  const selectedDate=document.getElementById('auditDate')?.value||'2026-12-10';
  if(!/^\d{4}-\d{2}-\d{2}$/.test(selectedDate)){el.textContent='検証対象日を選択してください。';return;}
  const dateKey=selectedDate.replaceAll('-','');
  if(!confirm(selectedDate+'の未保存レースを参考バックテストとして再計算します。正式な事前予想の成績には混ぜません。よろしいですか？'))return;
  el.textContent='参考再計算をサーバーに依頼しています…';
  try{
    const startResponse=await fetch('/api/history/backtest/rebuild?race_date='+encodeURIComponent(dateKey),{method:'POST',cache:'no-store'});
    const started=await startResponse.json();
    if(!startResponse.ok)throw new Error(started.detail||'開始に失敗しました');
    const pct=v=>v==null?'—':Number(v).toFixed(1)+'%';
    for(let attempt=0;attempt<360;attempt++){
      await new Promise(resolve=>setTimeout(resolve,2000));
      const response=await fetch('/api/history/backtest/status?ts='+Date.now(),{cache:'no-store'});
      const status=await response.json();
      if(!response.ok)throw new Error('進捗の取得に失敗しました');
      if(status.error)throw new Error(status.error);
      if(status.date!==dateKey)throw new Error('実行中の日付が一致しません。再読み込みして確認してください。');
      if(status.running){
        const total=Number(status.total||0),done=Number(status.processed||0);
        el.textContent='参考再計算中… '+done+' / '+(total||'準備中')+' レース\n画面を閉じずに待っていてね。';
        continue;
      }
      const data=status.result;
      if(!data)throw new Error('計算結果が返ってきませんでした');
      const lines=[
        '【'+selectedDate+' 参考バックテスト】',
        '開催場：'+data.venues+'場／対象レース：'+data.scheduled_races+'レース',
        '正式保存済みのため対象外：'+data.already_official_saved+'レース',
        '参考再計算完了：'+data.recomputed+'レース',
        '展示・ST不足：'+data.insufficient_preview+'レース',
        '結果データ不足：'+data.result_missing+'レース',
        '取得エラー：'+data.errors+'件',
        '',
        '【参考成績（正式成績・累計には含めません）】',
        '再計算済み：'+data.backtest_total+'レース',
        'AI順位1位の頭的中：'+data.head_hits+'件（'+pct(data.head_hit_rate)+'）',
        '選択頭候補内：'+data.head_candidate_hits+'件（'+pct(data.head_candidate_hit_rate)+'）',
        'RIDE SIDE 3連単：'+data.rideside_hits+'件（'+pct(data.rideside_hit_rate)+'）',
        '',
        '【レース別】',
        ...(data.items||[]).map(x=>'場'+String(x.venue_code||'').padStart(2,'0')+' '+(x.race_no?x.race_no+'R':'')+'｜'+x.status+
          (x.predicted_heads?'｜頭候補 '+x.predicted_heads.join(','):'')+
          (x.actual_order?'｜実着順 '+x.actual_order.join('-'):'')+
          (x.rideside_hit===true?'｜3連単的中':x.rideside_hit===false?'｜3連単不的中':'')+
          (x.error?'｜'+x.error:''))
      ];
      el.textContent=lines.join('\n');
      return;
    }
    throw new Error('処理に時間がかかっています。進捗はサーバー側で継続中の可能性があります。少し待ってから状況確認してください。');
  }catch(error){el.textContent='参考再計算エラー：'+(error?.message||String(error));}
}
async function renderFailureAnalysisDashboard(data){
 const items=Array.isArray(data.items)?data.items:[];
 const counts={head:0,ticket:0,exhibition:0,st:0,racer:0,motor:0,course:0,entry:0};
 const metricSpecs=[['exhibition_time',false,'exhibition'],['start_timing',false,'st'],['racer_win_rate',true,'racer'],['motor_win_rate',true,'motor'],['course_win_rate',true,'course'],['entry_course_top3_rate',true,'entry']];
 const winnerBoats={},headChoices={},venueMisses={},winnerRanks={},courseWinnerBoats={},courseWinnerRanks={};
 const courseFlagged=[];
 for(const item of items){
  const winner=Number(item.actual_order?.[0]),heads=(item.predicted_heads||[]).map(Number),evidence=item.feature_evidence||{},winnerRow=evidence[String(winner)],overallRank=Number(winnerRow?.overall_rank);
  const boatRows=Object.entries(evidence).map(([boat,row])=>({boat:Number(boat),rank:Number(row?.overall_rank),features:row?.features||{}})).filter(row=>row.boat>=1&&row.boat<=6);
  if(!heads.includes(winner)){counts.head++;winnerBoats[winner]=(winnerBoats[winner]||0)+1;venueMisses[item.venue_code]=(venueMisses[item.venue_code]||0)+1;if(Number.isFinite(overallRank))winnerRanks[overallRank]=(winnerRanks[overallRank]||0)+1;}
  heads.forEach(boat=>headChoices[boat]=(headChoices[boat]||0)+1);
  const actualCombo=(item.actual_order||[]).slice(0,3).join('-'),tickets=Array.isArray(item.predicted_tickets)?item.predicted_tickets:[];
  const exact=tickets.some(ticket=>{const v=typeof ticket==='string'?ticket:(ticket&&(ticket.ticket||ticket.combination||ticket.combo));return String(v||'').replace(/\s/g,'')===actualCombo;});
  if(heads.includes(winner)&&!exact)counts.ticket++;
  let courseRank=null;
  for(const [key,higher,bucket] of metricSpecs){
   const valid=boatRows.filter(row=>row.features[key]!==null&&row.features[key]!==undefined&&Number.isFinite(Number(row.features[key]))&&!(key==='start_timing'&&Number(row.features[key])<0));
   if(valid.length<4)continue;
   valid.sort((a,b)=>(higher?-1:1)*(Number(a.features[key])-Number(b.features[key])));
   const rank=valid.findIndex(row=>row.boat===winner)+1;
   if(key==='course_win_rate')courseRank=rank;
   if(rank>0&&rank<=2&&Number.isFinite(overallRank)&&overallRank>2)counts[bucket]++;
  }
  if(courseRank!==null&&courseRank<=2&&Number.isFinite(overallRank)&&overallRank>2){courseFlagged.push(item);courseWinnerBoats[winner]=(courseWinnerBoats[winner]||0)+1;courseWinnerRanks[overallRank]=(courseWinnerRanks[overallRank]||0)+1;}
 }
 const card=document.createElement('section');card.id='auditFailureAnalysis';
 card.style.cssText='margin:12px 0;padding:16px;border:2px solid #4b91c7;border-radius:14px;background:#102f4a;color:#f4f9ff';
 const heading=document.createElement('h3');heading.textContent='03-08｜AI予想の敗因分析（全期間）';heading.style.cssText='margin:0 0 8px;font-size:18px;color:#fff';
 const intro=document.createElement('p');intro.textContent='保存済みの全期間データから、結果照合済みの不的中レースを分析しています。';intro.style.cssText='font-size:13px;line-height:1.6;color:#d7e9f8;margin:0 0 12px';
 const total=document.createElement('div');total.textContent='分析対象：'+items.length+'レース ／ 照合済み全体：'+Number(data.total_evaluated||0)+'レース';total.style.cssText='padding:10px;background:#214c6b;border-radius:9px;font-weight:900;margin-bottom:10px';
 const grid=document.createElement('div');grid.style.cssText='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px';
 const labels=[['03-08-01','頭候補の選び方','実際の1着艇がAIの頭候補に入っていなかった',counts.head],['03-08-02','買い目の組み立て','頭候補には入ったが実際の3連単が買い目にない',counts.ticket],['03-08-03','展示タイム','展示上位艇をAIが低く評価していた',counts.exhibition],['03-08-04','ST評価','ST上位艇をAIが低く評価していた',counts.st],['03-08-05','選手勝率','選手勝率上位艇をAIが低く評価していた',counts.racer],['03-08-06','モーター勝率','モーター勝率上位艇をAIが低く評価していた',counts.motor],['03-08-07','コース勝率','コース勝率上位艇をAIが低く評価していた',counts.course],['03-08-08','進入コース','進入コース成績上位艇をAIが低く評価していた',counts.entry]];
 for(const [num,label,desc,count] of labels){const tile=document.createElement('div');tile.style.cssText='min-width:0;padding:10px;border:1px solid #527b98;border-radius:10px;background:#0b263d';const n=document.createElement('div');n.textContent=num;n.style.cssText='font-size:11px;font-weight:900;color:#9fd4ff';const l=document.createElement('strong');l.textContent=label;l.style.cssText='display:block;margin:5px 0;color:#fff';const v=document.createElement('div');v.textContent=count+'件';v.style.cssText='font-size:23px;font-weight:900;color:#fff';const d=document.createElement('div');d.textContent=desc;d.style.cssText='font-size:11px;line-height:1.5;color:#d1e2ef';tile.append(n,l,v,d);grid.append(tile);}
 const note=document.createElement('p');note.textContent='※複数の原因候補に同じレースが含まれる場合があります。件数は因果関係の断定ではありません。';note.style.cssText='font-size:11px;line-height:1.5;color:#c7dced;margin:10px 0';
 const details=document.createElement('details');details.open=true;const summary=document.createElement('summary');summary.textContent='03-08-01｜頭候補を外したレースの共通点';summary.style.cssText='cursor:pointer;font-weight:900;padding:11px;background:#214c6b;border-radius:8px';
 const detailBody=document.createElement('div');detailBody.style.cssText='padding:10px 2px;font-size:12px;line-height:1.7;color:#e0eef9';
 const rankText=Object.entries(winnerRanks).sort((a,b)=>Number(a[0])-Number(b[0])).map(([rank,n])=>'AI総合 '+rank+'位：'+n+'件').join('／')||'順位データなし';
 const boatText=Object.entries(winnerBoats).sort((a,b)=>b[1]-a[1]).map(([boat,n])=>boat+'号艇 '+n+'件').join('／')||'データなし';
 const headText=Object.entries(headChoices).sort((a,b)=>b[1]-a[1]).map(([boat,n])=>boat+'号艇 '+n+'回').join('／')||'データなし';
 const venueText=Object.entries(venueMisses).sort((a,b)=>b[1]-a[1]).slice(0,8).map(([venue,n])=>'場'+venue+' '+n+'件').join('／')||'データなし';
 const row=(label,value)=>{const p=document.createElement('p');p.style.cssText='margin:6px 0';const b=document.createElement('strong');b.textContent=label+'：';p.append(b,document.createTextNode(value));detailBody.append(p);};
 row('頭候補から漏れた実際の1着艇',boatText);row('漏れた艇のAI総合順位',rankText);row('不的中レースで保存された頭候補の出現',headText);row('頭候補漏れが多い競艇場（上位8場）',venueText);
 const courseSummary=document.createElement('div');courseSummary.style.cssText='margin-top:12px;padding:12px;border:1px solid #75a9ce;border-radius:10px;background:#0b263d';
 const courseTitle=document.createElement('strong');courseTitle.textContent='03-08-07｜コース勝率の見落とし '+counts.course+'件';
 const courseP=document.createElement('p');courseP.style.cssText='font-size:12px;line-height:1.6;margin:7px 0';courseP.textContent='コース勝率で上位2位だった実際の1着艇が、AI総合順位では3位以下だったケース。実際の1着艇：'+(Object.entries(courseWinnerBoats).sort((a,b)=>b[1]-a[1]).map(([boat,n])=>boat+'号艇 '+n+'件').join('／')||'データなし')+'。AI総合順位：'+(Object.entries(courseWinnerRanks).sort((a,b)=>Number(a[0])-Number(b[0])).map(([rank,n])=>rank+'位 '+n+'件').join('／')||'データなし')+'。';
 courseSummary.append(courseTitle,courseP);
 details.append(summary,detailBody,courseSummary);

 const weightSimulationPanel=document.createElement('section');
 weightSimulationPanel.id='newAiWeightSimulation';
 weightSimulationPanel.style.cssText='margin:14px 0;padding:14px;border:2px solid #75a9ce;border-radius:12px;background:#0b263d;color:#f4f9ff';
 const weightTitle=document.createElement('strong');weightTitle.textContent='03-08-14｜新AI v2 配点変更シミュレーション';weightTitle.style.cssText='display:block;font-size:16px;line-height:1.5;color:#fff;margin-bottom:7px';
 const weightIntro=document.createElement('p');weightIntro.textContent='現行の新AI v2は変更せず、保存済みの独立予想だけを使ってST配点を仮想変更します。確定結果がある同一レースで現行配点と比較します。';weightIntro.style.cssText='font-size:12px;line-height:1.6;color:#d7e9f8;margin:0 0 10px';
 const weightDates=document.createElement('div');weightDates.style.cssText='display:grid;grid-template-columns:minmax(0,1fr);gap:10px;width:100%;min-width:0;box-sizing:border-box';
 const makeWeightDate=(label,id)=>{const wrap=document.createElement('label');wrap.textContent=label;wrap.style.cssText='font-size:12px;color:#e4edf8;min-width:0';const input=document.createElement('input');input.type='date';input.id=id;input.style.cssText='display:block;width:100%;max-width:100%;min-width:0;box-sizing:border-box;margin-top:4px;padding:10px;border-radius:8px;border:1px solid #527b98;background:#f8fafc;color:#172033;color-scheme:light';wrap.append(input);return wrap;};
 weightDates.append(makeWeightDate('開始日','newAiWeightDateFrom'),makeWeightDate('終了日','newAiWeightDateTo'));
 const weightLabel=document.createElement('label');weightLabel.textContent='仮想ST配点（全体に対する割合）';weightLabel.style.cssText='display:block;margin-top:10px;font-size:12px;color:#e4edf8';
 const weightSelect=document.createElement('select');weightSelect.id='newAiWeightStPercent';weightSelect.style.cssText='display:block;width:100%;margin-top:4px;padding:10px;border-radius:8px;background:#f8fafc;color:#172033';
 [['10','10%'],['12','12%'],['14','14%'],['14.45','14.45%（現行）'],['16','16%'],['18','18%'],['20','20%'],['22','22%'],['25','25%']].forEach(([value,label])=>{const option=document.createElement('option');option.value=value;option.textContent=label;if(value==='14.45')option.selected=true;weightSelect.append(option);});
 weightLabel.append(weightSelect);
 const weightButton=document.createElement('button');weightButton.type='button';weightButton.id='newAiWeightRunButton';weightButton.textContent='配点変更をシミュレーション';weightButton.style.cssText='width:100%;margin-top:11px;min-height:46px;background:#2865cf;color:#fff;border:0;border-radius:9px;font-weight:900';weightButton.addEventListener('click',()=>window.runNewAiWeightSimulation?.());
 const weightOutput=document.createElement('pre');weightOutput.id='newAiWeightSimulationResult';weightOutput.setAttribute('role','status');weightOutput.setAttribute('aria-live','polite');weightOutput.textContent='期間と仮想ST配点を選び、シミュレーションを実行してください。';weightOutput.style.cssText='white-space:pre-wrap;overflow-wrap:anywhere;margin:11px 0 0;padding:11px;border-radius:9px;background:#f5f7fb;color:#172033;font-size:12px;line-height:1.7';
 const weightNote=document.createElement('p');weightNote.textContent='ST取得率は保存済み独立予想内の6艇データを分母に算出します。取得を試みた全レースに対する保存率とは区別します。ここでは本番配点・予想・DBへの書き込みは行いません。';weightNote.style.cssText='font-size:11px;line-height:1.5;color:#c7dced;margin:9px 0 0';
 weightSimulationPanel.append(weightTitle,weightIntro,weightDates,weightLabel,weightButton,weightOutput,weightNote);
 const modelsPanel=document.createElement('details');modelsPanel.style.cssText='margin-top:10px';const modelsSummary=document.createElement('summary');modelsSummary.textContent='03-08-09｜4モデル共通レース比較を読み込む';modelsSummary.style.cssText='cursor:pointer;font-weight:900;padding:11px;background:#214c6b;border-radius:8px';const modelsBody=document.createElement('div');modelsBody.style.cssText='display:grid;gap:8px;padding-top:10px';modelsBody.textContent='開くと4モデルの共通照合成績を取得します。';modelsPanel.append(modelsSummary,modelsBody);
 modelsPanel.addEventListener('toggle',async()=>{if(!modelsPanel.open||modelsBody.dataset.loaded==='1')return;modelsBody.dataset.loaded='1';modelsBody.textContent='4モデル比較を取得中…';try{const response=await fetch('/api/verification/ai-duel',{cache:'no-store'});const duel=await response.json();if(!response.ok||duel.enabled===false||duel.error)throw new Error(duel.error||duel.detail||'比較データを取得できません');const four=duel.four_model_comparison||{},models=four.models||{},n=Number(four.evaluated_races||0);const pct=v=>v==null?'—':Number(v).toFixed(1)+'%';const defs=[['新AI v2｜独立予想','new_ai_v2'],['従来AI｜独立予想','legacy_ai'],['RIDE SIDE｜独立予想','rideside'],['KRESTIVA｜キャラクター独立予想','krestiva_character']];modelsBody.replaceChildren();const intro=document.createElement('p');intro.textContent='4モデル共通照合済み '+n+' レース。全モデルで同じレースだけを比較します。';modelsBody.append(intro);for(const [label,key] of defs){const v=models[key]||{},box=document.createElement('div');box.style.cssText='padding:10px;border:1px solid #527b98;border-radius:9px;background:#0b263d';const title=document.createElement('strong');title.textContent=label;const stats=document.createElement('p');stats.style.cssText='margin:6px 0;font-size:12px;line-height:1.6';stats.textContent='頭1位的中 '+Number(v.head_hits||0)+'件（'+pct(v.head_hit_rate)+'）／1着艇が上位3艇 '+Number(v.winner_in_top3||0)+'件（'+pct(v.winner_in_top3_rate)+'）／上位3艇の順序一致 '+Number(v.exact_top3_order||0)+'件（'+pct(v.exact_top3_order_rate)+'）';box.append(title,stats);modelsBody.append(box);}
const diag=four.new_ai_v2_failure_analysis||{};
const diagBox=document.createElement('div');diagBox.style.cssText='padding:12px;border:2px solid #75a9ce;border-radius:10px;background:#102f4a';
const diagTitle=document.createElement('strong');diagTitle.textContent='新AI v2｜頭1位を外したレースの深掘り';
const diagSummary=document.createElement('p');diagSummary.style.cssText='font-size:13px;line-height:1.6';diagSummary.textContent='共通 '+Number(diag.sample_count||0)+'レース中、頭1位を外した '+Number(diag.head_miss_races||0)+'件（'+pct(diag.head_miss_rate)+'）。実際の1着が上位3艇にも入らなかったレース：'+Number(diag.winner_not_top3_races||0)+'件。';
const freqText=arr=>(Array.isArray(arr)&&arr.length?arr.map(x=>x.value+'号艇 '+x.count+'件').join('／'):'データなし');
const boatDist=document.createElement('p');boatDist.style.cssText='font-size:12px;line-height:1.6';boatDist.textContent='外した実際の1着艇：'+freqText(diag.winner_boat_distribution);
const rankDist=document.createElement('p');rankDist.style.cssText='font-size:12px;line-height:1.6';rankDist.textContent='新AI v2での実際の1着艇の順位：'+(Array.isArray(diag.winner_ai_rank_distribution)?diag.winner_ai_rank_distribution.map(x=>'AI '+x.value+'位 '+x.count+'件').join('／'):'データなし');
const cross=document.createElement('p');cross.style.cssText='font-size:12px;line-height:1.6';const crossModels=diag.other_model_head_hits_on_new_ai_misses||{};cross.textContent='新AI v2が外した同じレースで各モデルが頭1位を的中：新AI v2 '+Number(crossModels.new_ai_v2||0)+'件／従来AI '+Number(crossModels.legacy_ai||0)+'件／RIDE SIDE '+Number(crossModels.rideside||0)+'件／KRESTIVA '+Number(crossModels.krestiva_character||0)+'件。';
const examples=document.createElement('details');const exTitle=document.createElement('summary');exTitle.textContent='外したレースの実例（最大30件）';exTitle.style.cssText='cursor:pointer;font-weight:800;padding:8px;background:#214c6b;border-radius:8px';const exList=document.createElement('div');exList.style.cssText='font-size:11px;line-height:1.6;max-height:220px;overflow:auto';(diag.examples||[]).forEach(x=>{const row=document.createElement('div');row.style.cssText='padding:6px 0;border-bottom:1px solid #34536b';row.textContent=x.race_date+'｜'+x.venue_code+'場 '+x.race_no+'R｜1着 '+x.winner+'号艇｜新AI頭 '+x.new_ai_v2_head+'（1着艇AI順位 '+x.new_ai_v2_winner_rank+'位）｜従来 '+x.legacy_head+'／RIDE '+x.rideside_head+'／KRESTIVA '+x.krestiva_head;exList.append(row);});examples.append(exTitle,exList);
diagBox.append(diagTitle,diagSummary,boatDist,rankDist,cross,examples);
const addGroupPanel=(id,title,group)=>{
 const panel=document.createElement('details');panel.style.cssText='margin-top:10px;padding:10px;border:1px solid #75a9ce;border-radius:10px;background:#0b263d';
 const sum=document.createElement('summary');sum.textContent=id+'｜'+title+' '+Number(group.count||0)+'件';sum.style.cssText='cursor:pointer;font-weight:900;padding:6px';
 const body=document.createElement('div');body.style.cssText='font-size:12px;line-height:1.65;padding:8px 0';
 const winners=document.createElement('p');winners.textContent='実際の1着艇：'+freqText(group.winner_boat_distribution);
 const ranks=document.createElement('p');ranks.textContent='新AI v2の順位：'+(group.new_ai_v2_rank_distribution||[]).map(x=>'AI '+x.value+'位 '+x.count+'件').join('／');
 const hits=group.other_model_head_hits||{};const modelsP=document.createElement('p');modelsP.textContent='同じレースで頭1位的中：従来AI '+Number(hits.legacy_ai||0)+'件／RIDE SIDE '+Number(hits.rideside||0)+'件／KRESTIVA '+Number(hits.krestiva_character||0)+'件';
 const st=group.st_comparison||{};
 const stBox=document.createElement('div');stBox.style.cssText='margin:8px 0;padding:10px;border:1px solid #70bce9;border-radius:8px;background:#0d2941';
 const stTitle=document.createElement('strong');stTitle.textContent='ST評価の追加診断（保存済みパーセンタイル）';
 const stSummary=document.createElement('p');stSummary.style.cssText='font-size:12px;line-height:1.6';const stDelta=st.average_percentile_delta_winner_minus_head;
 stSummary.textContent='比較可能 '+Number(st.available_pairs||0)+'組｜実際の1着艇がST評価で上 '+Number(st.winner_better||0)+'組｜AI頭1位艇が上 '+Number(st.head_better||0)+'組｜同点 '+Number(st.ties||0)+'組｜比較不可 '+Number(st.missing_pairs||0)+'組。平均差（実際の1着艇－AI頭1位艇）：'+(stDelta==null?'算出不可':(Number(stDelta)>0?'+':'')+Number(stDelta).toFixed(5));
 const rawTitle=document.createElement('strong');rawTitle.textContent='生ST入力値の比較（新規保存分）';
 const rawSummary=document.createElement('p');rawSummary.style.cssText='font-size:12px;line-height:1.6';
 const rawDelta=st.average_raw_delta_winner_minus_head;
 rawSummary.textContent='比較可能 '+Number(st.raw_available_pairs||0)+'組｜実際の1着艇の入力STが速い '+Number(st.raw_winner_better||0)+'組｜AI頭1位艇が速い '+Number(st.raw_head_better||0)+'組｜同値 '+Number(st.raw_ties||0)+'組｜Fを含むため除外 '+Number(st.raw_foul_pairs||0)+'組｜生ST未保存 '+Number(st.raw_missing_pairs||0)+'組｜平均差 '+(rawDelta==null?'算出待ち':Number(rawDelta).toFixed(5));
 const stNote=document.createElement('p');stNote.style.cssText='font-size:11px;color:#c7dced;line-height:1.5';stNote.textContent=st.note||'生STは新規保存分から比較します。';
 stBox.append(stTitle,stSummary,rawTitle,rawSummary,stNote);
 const featureBox=document.createElement('div');featureBox.style.cssText='margin:8px 0;padding:9px;border-radius:8px;background:#102f4a';
 const featureTitle=document.createElement('strong');featureTitle.textContent='新AI v2の採点内訳比較（実際の1着艇－AI頭1位艇）';featureBox.append(featureTitle);
 const featureRows=Array.isArray(group.feature_comparison)?group.feature_comparison:[];
 if(!featureRows.length){const empty=document.createElement('p');empty.textContent='保存済み採点内訳がないため、項目別比較はできません。';featureBox.append(empty);}
 featureRows.forEach(f=>{const line=document.createElement('p');line.style.cssText='font-size:11px;line-height:1.55;margin:6px 0';const sign=Number(f.avg_weighted_delta)>0?'+':'';line.textContent=f.label+'：平均寄与差 '+sign+Number(f.avg_weighted_delta).toFixed(4)+'／比較 '+f.sample_count+'件（実際の1着艇が上 '+f.winner_feature_advantage_count+'件・AI頭1位艇が上 '+f.wrong_head_feature_advantage_count+'件・同点 '+Number(f.feature_tie_count||0)+'件）';featureBox.append(line);});
 const ex=document.createElement('details');const exs=document.createElement('summary');exs.textContent='該当レース例（最大40件）';const exb=document.createElement('div');exb.style.cssText='max-height:220px;overflow:auto';
 (group.examples||[]).forEach(x=>{const r=document.createElement('div');r.style.cssText='padding:6px 0;border-bottom:1px solid #34536b';r.textContent=x.race_date+'｜'+x.venue_code+'場 '+x.race_no+'R｜1着 '+x.winner+'号艇｜新AI頭 '+x.new_ai_v2_head+'（'+x.new_ai_v2_winner_rank+'位）｜従来 '+x.legacy_head+'／RIDE '+x.rideside_head+'／KRESTIVA '+x.krestiva_head;exb.append(r);});
 ex.append(exs,exb);body.append(winners,ranks,modelsP,stBox,featureBox,ex);panel.append(sum,body);return panel;
};
const near=diag.near_miss_rank_2_3||{},deep=diag.deep_miss_rank_4_6||{};
const nearPanel=addGroupPanel('03-08-11','上位3艇内の順位入れ替え分析（AI2・3位）',near);
const deepPanel=addGroupPanel('03-08-12','4～6位に沈んだ原因候補の深掘り',deep);
const distinction=document.createElement('p');distinction.style.cssText='font-size:11px;color:#c7dced;line-height:1.6';distinction.textContent=diag.rank_2_3_vs_4_6_note||'順位帯ごとの比較です。個別要因の因果関係は断定しません。';
const allMiss=diag.all_head_misses||{};
const allMissPanel=addGroupPanel('03-08-13','頭1位不的中全体の改善候補（全順位帯）',allMiss);
const candidateNote=document.createElement('p');candidateNote.style.cssText='font-size:11px;color:#c7dced;line-height:1.6';candidateNote.textContent='改善候補は実際の1着艇とAI頭1位艇の保存済み採点内訳の差です。プラス差が大きい項目は、勝ち艇側がその項目で上回っていた傾向を示します。因果関係や最適配点を示すものではありません。';
modelsBody.append(diagBox,allMissPanel,nearPanel,deepPanel,distinction,candidateNote);
const foot=document.createElement('p');foot.style.cssText='font-size:11px;color:#c7dced';foot.textContent='比較対象外：'+Number(four.excluded_invalid_rows||0)+'件。'+(four.note||'');modelsBody.append(foot);}catch(error){modelsBody.textContent='比較取得エラー：'+(error.message||String(error));modelsBody.dataset.loaded='0';}});
 const validation=document.createElement('details');validation.style.cssText='margin-top:10px';const validationSummary=document.createElement('summary');validationSummary.textContent='03-08-10｜改善前後の検証ルール';validationSummary.style.cssText='cursor:pointer;font-weight:900;padding:11px;background:#214c6b;border-radius:8px';const validationBody=document.createElement('div');validationBody.style.cssText='padding:10px;font-size:12px;line-height:1.7;color:#e0eef9';validationBody.textContent='改善前の基準値：今回の全期間580レース照合・316レース不的中。改善後は、調整に使っていない別期間のレースで比較します。頭1位的中率・頭候補内率・3連単的中率に加え、同一レース・同一買い目・同一予算での回収率とトリガミ率を確認します。改善後データが揃うまでは優劣を判定せず、AIの重みや本番設定は変更しません。';validation.append(validationSummary,validationBody);
 const examples=document.createElement('details');examples.style.cssText='margin-top:10px';const exSummary=document.createElement('summary');exSummary.textContent='不的中レースの確認例（最大30件）';exSummary.style.cssText='cursor:pointer;font-weight:900;padding:11px;background:#214c6b;border-radius:8px';const list=document.createElement('div');list.style.cssText='font-size:12px;line-height:1.6;margin-top:8px;max-height:260px;overflow:auto';items.slice(0,30).forEach(item=>{const r=document.createElement('div');r.textContent=item.race_date+'｜'+item.venue_code+'場 '+item.race_no+'R｜AI頭候補 '+(item.predicted_heads||[]).join(',')+'｜実着順 '+(item.actual_order||[]).join('-');r.style.cssText='padding:7px 0;border-bottom:1px solid #34536b';list.append(r);});examples.append(exSummary,list);
 card.append(heading,intro,total,grid,note,details,weightSimulationPanel,modelsPanel,validation,examples);
 const launcher=document.getElementById('failureAnalysisLauncher'),old=document.getElementById('auditFailureAnalysis');if(old)old.remove();if(launcher)launcher.insertAdjacentElement('afterend',card);else document.getElementById('dailyAuditDashboard')?.prepend(card);return card;
}


async function runNewAiWeightSimulation(){
 const button=document.getElementById('newAiWeightRunButton');
 const output=document.getElementById('newAiWeightSimulationResult');
 const from=document.getElementById('newAiWeightDateFrom')?.value||'';
 const to=document.getElementById('newAiWeightDateTo')?.value||'';
 const weight=document.getElementById('newAiWeightStPercent')?.value||'14.45';
 if(!button||!output)return;
 if(from&&to&&from>to){output.textContent='開始日は終了日以前の日付にしてください。';return;}
 button.disabled=true;button.textContent='集計中…';output.textContent='保存済み新AI v2データと確定結果を読み込んでいます…';
 try{
  const params=new URLSearchParams({st_weight_percent:weight});
  if(from)params.set('date_from',from.replaceAll('-',''));
  if(to)params.set('date_to',to.replaceAll('-',''));
  const response=await fetch('/api/verification/new-ai-weight-simulation?'+params.toString(),{cache:'no-store'});
  const data=await response.json();
  if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
  const fmt=value=>value===null||value===undefined?'—':Number(value).toLocaleString('ja-JP');
  const pct=value=>value===null||value===undefined?'—':Number(value).toFixed(2)+'%';
  const delta=(a,b)=>a===null||b===null||a===undefined||b===undefined?'—':(b-a>=0?'+':'')+(b-a).toFixed(2)+'pt';
  const baseline=data.baseline||{},simulated=data.simulated||{},coverage=data.st_coverage||{};
  output.textContent=
   '対象期間：'+(from||'全期間')+' ～ '+(to||'最新')+'\n'+
   '独立予想保存レース：'+fmt(data.saved_races)+'件\n'+
   'ST取得艇：'+fmt(coverage.boats_with_st)+' / '+fmt(coverage.boat_records)+'艇（'+pct(coverage.boat_coverage_percent)+'）\n'+
   'ST 6艇完備：'+fmt(coverage.complete_six_boat_races)+'レース ／ 一部取得：'+fmt(coverage.partial_st_races)+'レース ／ F情報：'+fmt(coverage.foul_st_boats)+'艇\n\n'+
   '【現行配点】ST '+pct(data.current_st_weight_percent)+'\n'+
   '頭的中率：'+pct(baseline.head_hit_rate)+'（'+fmt(baseline.head_hits)+' / '+fmt(baseline.evaluated)+'）\n'+
   '頭候補内的中率：'+pct(baseline.head_candidate_hit_rate)+'\n\n'+
   '【仮想配点】ST '+pct(data.st_weight_percent)+'\n'+
   '頭的中率：'+pct(simulated.head_hit_rate)+'（'+fmt(simulated.head_hits)+' / '+fmt(simulated.evaluated)+'） '+delta(baseline.head_hit_rate,simulated.head_hit_rate)+'\n'+
   '頭候補内的中率：'+pct(simulated.head_candidate_hit_rate)+' '+delta(baseline.head_candidate_hit_rate,simulated.head_candidate_hit_rate)+'\n\n'+
   '比較対象：現行・仮想とも確定結果がある同一の'+fmt(baseline.evaluated)+'レース\n'+
   '※'+(data.note||'読み取り専用の試算です。');
 }catch(error){output.textContent='シミュレーション失敗：'+(error?.message||String(error));}
 finally{button.disabled=false;button.textContent='配点変更をシミュレーション';}
}
window.runNewAiWeightSimulation=runNewAiWeightSimulation;

async function _loadPredictionAuditSnapshot(){
 const status=document.getElementById('failureAnalysisLauncherStatus');
 if(status)status.textContent='全期間の保存済み予想・結果を取得しています…';
 const response=await fetch('/api/history/failure-analysis',{cache:'no-store',headers:{'Accept':'application/json'}});
 const data=await response.json();
 if(!response.ok||data.available!==true)throw new Error(data.reason||data.detail||'敗因分析データを取得できませんでした。');
 const card=await renderFailureAnalysisDashboard(data);
 if(status)status.textContent='全期間の分析が完了しました。対象 '+data.losing_races+' レースです。';
 return card;
}
/* Publish the 03-08 action immediately after its dependencies are defined.
   This must precede optional notification-panel initialization below. */
window.__krestivaShowFailureAnalysis=async function(){
 const button=document.getElementById('showFailureAnalysisButton');
 const status=document.getElementById('failureAnalysisLauncherStatus');
 if(button){button.disabled=true;button.textContent='03-08 分析データを読み込み中…';}
 if(status)status.textContent='保存済みの検証データを取得しています…';
 try{
  await _loadPredictionAuditSnapshot();
  const card=document.getElementById('auditFailureAnalysis');
  if(card){
   card.scrollIntoView({behavior:'smooth',block:'start'});
   if(status)status.textContent='分析を表示しました。下へスクロールして8項目を確認できます。';
  }else{
   if(status)status.textContent='検証データは取得しましたが、敗因分析パネルが作成されませんでした。03-02の照合結果を確認してください。';
  }
 }catch(error){
  if(status)status.textContent='敗因分析エラー：'+(error?.message||String(error));
  throw error;
 }finally{
  if(button){button.disabled=false;button.textContent='03-08 敗因分析を表示する ↓';}
 }
};

async function runTodayPredictionAudit(){
  const dateInput=document.getElementById('auditDate');
  if(dateInput)dateInput.value=localDateString();
  await loadPredictionAudit();
}
async function loadPredictionAudit(){
  const target=document.getElementById('predictionAuditStatus');
  const button=document.getElementById('auditRefreshButton');
  const selectedDate=document.getElementById('auditDate')?.value||localDateString();
  if(!/^\d{4}-\d{2}-\d{2}$/.test(selectedDate)){
    target.textContent='検証対象日を選択してください。';
    return;
  }
  const dateKey=selectedDate.replaceAll('-','');
  const progressPanel=document.getElementById('auditProgressPanel');
  const progressLabel=document.getElementById('auditProgressLabel');
  const progressPercent=document.getElementById('auditProgressPercent');
  const progressBar=document.getElementById('auditProgressBar');
  const progressDetail=document.getElementById('auditProgressDetail');
  const updateProgress=(percent,label,detail)=>{
    if(progressPanel)progressPanel.style.display='block';
    if(progressLabel)progressLabel.textContent=label;
    if(progressPercent)progressPercent.textContent=percent+'%';
    if(progressBar)progressBar.style.width=percent+'%';
    if(progressDetail)progressDetail.textContent=detail;
  };
  if(button){button.disabled=true;button.textContent='更新中…';}
  updateProgress(5,'検証更新を開始中','既存の保存データは変更せず、結果の照合状況を確認します。');
  target.textContent='検証更新を開始しています…\n既存の保存データは変更せず、結果の照合状況を確認します。';
  let lastRepairStatus=null;
  try{
    const start=await fetch('/api/history/audit/summary?limit=288&race_date='+encodeURIComponent(dateKey)+'&ts='+Date.now(),{cache:'no-store'});
    const started=await start.json();
    if(!start.ok)throw new Error(started.detail||'検証更新を開始できませんでした');

    // Wait for the server-side official-result import and reconciliation to finish.
    // Previously the UI displayed the pre-refresh snapshot immediately and reported 100%,
    // so users never saw the newly evaluated rows after the background task completed.
    let completed=false;
    for(let attempt=0;attempt<360;attempt++){
      await new Promise(resolve=>setTimeout(resolve,1500));
      const statusResponse=await fetch('/api/history/audit/repair/status?race_date='+encodeURIComponent(dateKey)+'&ts='+Date.now(),{cache:'no-store'});
      const status=await statusResponse.json();
      if(!statusResponse.ok)throw new Error(status.detail||'照合の進捗を取得できませんでした');
      if(status.stage==='not_started'||status.stage==='starting')continue;
      if(status.date&&status.date!==dateKey)throw new Error('別の日付の照合が実行されています。対象日を確認してください。');
      lastRepairStatus=status;
      if(status.error||status.stage==='failed')throw new Error(status.error||'公式結果の取得・照合に失敗しました');
      const stageLabel={official_results:'保存済み結果を確認中',official_import:'公式結果を取得中',reconcile:'AI予想と結果を照合中',finished:'照合完了'}[status.stage]||'照合処理中';
      const fetched=Number(status.official_fetched||0);
      const evaluated=Number(status.official_reevaluated||0);
      const percent=status.running?Math.min(95,30+Math.min(60,Math.floor(attempt/2))):100;
      updateProgress(percent,stageLabel,'公式結果 '+fetched+'レース取得／予想 '+evaluated+'件を再評価'+(status.running?'。処理が終わるまで待っています。':'。最新の検証結果を読み込んでいます。'));
      if(!status.running&&status.stage==='finished'){completed=true;break;}
      if(!status.running&&!['official_results','official_import','reconcile'].includes(status.stage)){
        throw new Error('照合が完了していません（状態：'+(status.stage||'不明')+'）');
      }
    }
    if(!completed)throw new Error('照合に時間がかかっています。サーバー側の処理は継続している可能性があります。進捗を再確認してください。');
    await _loadPredictionAuditSnapshot();
    updateProgress(100,'照合結果の表示完了','公式結果 '+Number(lastRepairStatus.official_fetched||0)+'レース取得／予想 '+Number(lastRepairStatus.official_reevaluated||0)+'件を再評価しました。未公開・欠損結果は未照合のままです。');
  }catch(error){
    updateProgress(100,'更新エラー','処理を完了できませんでした。詳細は下のメッセージを確認してください。');
    if(progressBar)progressBar.style.background='#dc2626';
    target.textContent='検証更新エラー：'+(error?.message||String(error));
  }finally{
    if(button){button.disabled=false;button.textContent='指定日の検証状況を更新';}
  }
}
// Expose the audit actions outside this module's private scope for the delegated Safari click handler.
window.runTodayPredictionAudit=runTodayPredictionAudit;
window.loadPredictionAudit=loadPredictionAudit;
window.__krestivaLoadPredictionAuditCore=loadPredictionAudit;
document.getElementById('raceDate').value=localDateString();if(document.getElementById('auditDate')&&!document.getElementById('auditDate').value)document.getElementById('auditDate').value=localDateString();
const startupParams=new URLSearchParams(window.location.search);
const startupTab=startupParams.get('tab');
const startupDate=startupParams.get('date');
const startupVenue=Number(startupParams.get('venue'));
const startupRace=Number(startupParams.get('race'));
const hasStartupRace=!!startupDate&&startupDate.length===10&&startupDate[4]==='-'&&startupDate[7]==='-'&&Number.isInteger(Number(startupDate.slice(0,4)))&&Number(startupDate.slice(5,7))>=1&&Number(startupDate.slice(5,7))<=12&&Number(startupDate.slice(8,10))>=1&&Number(startupDate.slice(8,10))<=31&&startupVenue>=1&&startupVenue<=24&&startupRace>=1&&startupRace<=12;
// Only a complete BOATERS race handoff may open directly on the odds tab.
const startupInitialTab=hasStartupRace?(startupTab==='odds'?'odds':startupTab==='ai'?'ai':'race'):'home';
// A valid handoff URL always wins over a previous localStorage selection.
if(!hasStartupRace)restoreSelectedRaceState();
function applyStartupHandoff(){
 if(!hasStartupRace)return;
 document.getElementById('raceDate').value=startupDate;
 document.getElementById('venue').value=String(startupVenue);
 document.getElementById('race').value=String(startupRace);
 const label=String(startupVenue).padStart(2,'0')+'｜'+(venueNames[startupVenue]||'');
 document.getElementById('venueLabel').textContent='選択中：'+label;
 document.getElementById('venueDisplay').textContent=label;
 selectRace(startupRace);
 updateCurrentRaceBanner();
 renderOddsMemo();
 persistSelectedRaceState();
}
if(hasStartupRace)applyStartupHandoff();
const officialKEndDefault=new Date();officialKEndDefault.setDate(officialKEndDefault.getDate()-1);
const officialKEndInput=document.getElementById('officialKEndDate');
if(officialKEndInput)officialKEndInput.value=officialKEndDefault.getFullYear()+'-'+String(officialKEndDefault.getMonth()+1).padStart(2,'0')+'-'+String(officialKEndDefault.getDate()).padStart(2,'0');
window.__boatAiBootMessage?.("画面を準備しています…");
// Render the app shell first. Network-dependent startup tasks must never hold
// the splash screen open; they continue after the first visible frame.
(async()=>{
 try{
  if(hasStartupRace)applyStartupHandoff();
  switchMainTab(startupInitialTab);
  requestAnimationFrame(()=>window.__krestivaFinishBoot?.("画面を表示しました。レース情報はバックグラウンドで更新しています…"));
  // Defer secondary requests until after the first paint on mobile Safari.
  setTimeout(()=>{
   loadOfficialKHistoryStatus();
  },900);
  const startRaceRefresh=()=>{
   refreshRaceData().catch(error=>{
    window.__boatAiBootMessage?.("レース一覧の更新に失敗しました："+(error.message||error),true);
   });
  };
  // Give mobile Safari time to paint and settle the first screen before network work.
  if("requestIdleCallback" in window){
   requestIdleCallback(startRaceRefresh,{timeout:1400});
  }else{
   setTimeout(startRaceRefresh,900);
  }
 }catch(error){
  window.__boatAiBootMessage?.("画面の初期化エラー："+(error.message||error),true);
  window.__krestivaFinishBoot?.("画面を表示しました。必要な情報は後から更新できます。");
 }
})();
const bulkStatus=document.getElementById("bulkResultsStatus");
if(bulkStatus)bulkStatus.textContent="当日分の終了結果を約5分ごとに自動確認・保存します（この画面を開いている間）。手動ボタンからも更新できます。";
setInterval(()=>{if(document.visibilityState==='visible'&&document.querySelector('[data-panel="race"]')?.hidden===false)refreshRaceProgress();},60000);
// Fetch the current day's published results after the initial screen has settled,
// then refresh periodically only while this tab is visible and today's date is selected.
setTimeout(autoImportFinishedResults,90000);
setInterval(autoImportFinishedResults,5*60*1000);

var KRESTIVA_PUSH_KEY='krestivaPushSubscriptionV1';
function urlBase64ToUint8Array(value){
  const padding='='.repeat((4-value.length%4)%4);
  const raw=atob((value+padding).replace(/-/g,'+').replace(/_/g,'/'));
  return Uint8Array.from(raw,c=>c.charCodeAt(0));
}
function ensureKrestivaPushPanel(){
  const settings=document.querySelector('[data-panel="settings"]');
  if(!settings)return false;
  if(document.getElementById('krestivaPushSettings'))return true;
  const panel=document.createElement('section');
  panel.id='krestivaPushSettings';
  panel.style.cssText='margin:18px 0;padding:16px;border:2px solid #315d8c;border-radius:15px;background:#f2f7ff;color:#172b40';
  panel.innerHTML='<h3 style="margin:0 0 8px;color:#17385e;font-size:19px">🔔 プッシュ通知設定</h3><p style="margin:0 0 12px;color:#405875;font-size:13px;line-height:1.65">展示反映後にAIの頭候補が変わったとき、この端末へ通知します。キー更新後は「通知を再登録」を押してください。</p><div id="pushNotificationStatus" role="status" aria-live="polite" style="padding:11px;margin:0 0 12px;border-radius:10px;background:#fff;border:1px solid #c7d6e8;color:#203653;font-size:13px;line-height:1.6">通知状態を確認しています…</div><div style="display:flex;flex-wrap:wrap;gap:8px"><button type="button" id="enablePushNotifications" onclick="enableKrestivaPushNotifications()" style="flex:1;min-width:150px;background:#1d4f91;color:#fff;border:0;border-radius:10px;padding:12px;font-weight:800">🔄 通知を再登録</button><button type="button" id="testPushNotifications" onclick="testKrestivaPushNotification()" style="flex:1;min-width:150px;background:#16804a;color:#fff;border:0;border-radius:10px;padding:12px;font-weight:800">📨 テスト通知を送信</button><button type="button" id="disablePushNotifications" onclick="disableKrestivaPushNotifications()" style="flex:1;min-width:130px;background:#e8eef6;color:#17385e;border:1px solid #a9bdd6;border-radius:10px;padding:12px;font-weight:800">通知を停止</button></div>';
  const hero=settings.querySelector('.dashboard-hero');
  if(hero)hero.insertAdjacentElement('afterend',panel);else settings.insertBefore(panel,settings.firstChild);
  return true;
}
function updateKrestivaPushUi(){
  ensureKrestivaPushPanel();
  const status=document.getElementById('pushNotificationStatus');
  const enable=document.getElementById('enablePushNotifications');
  const disable=document.getElementById('disablePushNotifications');
  if(!status||!enable||!disable)return;
  if(!('serviceWorker'in navigator)||!('PushManager'in window)){
    status.textContent='このブラウザはプッシュ通知に対応していません。iPhoneではホーム画面に追加して起動してください。';
    enable.disabled=true;disable.hidden=true;return;
  }
  // Do not block the settings UI on iOS Safari's sometimes-stalled
  // getRegistration()/getSubscription() promises. A successful server
  // registration writes this marker, and the test-push endpoint verifies it.
  let registered=false;
  try{registered=localStorage.getItem(KRESTIVA_PUSH_KEY)==='1';}catch(_){}
  if(registered&&('Notification'in window)&&Notification.permission==='granted'){
    status.textContent='✅ この端末は通知登録済みです。テスト通知の到達も確認できます。';
    enable.hidden=false;disable.hidden=false;
  }else if(registered){
    status.textContent='通知登録情報があります。iPhoneの通知許可を確認してください。';
    enable.hidden=false;disable.hidden=false;
  }else{
    status.textContent='通知状態を確認できません。まず「通知を再登録」を押してください。';
    enable.hidden=false;disable.hidden=true;
  }
}
async function enableKrestivaPushNotifications(){
  ensureKrestivaPushPanel();
  const status=document.getElementById('pushNotificationStatus');
  const button=document.getElementById('enablePushNotifications');
  try{
    if(!('serviceWorker'in navigator)||!('PushManager'in window))throw new Error('通知非対応です。iPhoneではホーム画面に追加して起動してください。');
    if(/iPhone|iPad|iPod/.test(navigator.userAgent)&&!window.matchMedia('(display-mode: standalone)').matches&&!navigator.standalone)
      throw new Error('先にSafariの共有ボタン→「ホーム画面に追加」を行い、ホーム画面のKRESTIVA AIから起動してください。');
    if(!window.isSecureContext)throw new Error('HTTPS接続が必要です。');
    const permission=await Notification.requestPermission();
    if(permission!=='granted')throw new Error('通知が許可されませんでした。iPhoneの設定を確認してください。');
    button.disabled=true;button.textContent='再登録中…';
    const keyResponse=await fetch('/api/push/public-key',{cache:'no-store'});
    if(!keyResponse.ok)throw new Error((await keyResponse.json()).detail||'通知サーバーの設定が未完了です。');
    const {publicKey}=await keyResponse.json();
    const registration=await navigator.serviceWorker.register('/sw.js');
    await navigator.serviceWorker.ready;
    const oldSubscription=await registration.pushManager.getSubscription();
    if(oldSubscription){
      const removed=await fetch('/api/push/subscribe',{method:'DELETE',headers:{'Content-Type':'application/json'},body:JSON.stringify({endpoint:oldSubscription.endpoint})});
      if(!removed.ok)throw new Error('古い通知登録をサーバーから解除できませんでした。');
      await oldSubscription.unsubscribe();
    }
    const subscription=await registration.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:urlBase64ToUint8Array(publicKey)});
    const saved=await fetch('/api/push/subscribe',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(subscription)});
    if(!saved.ok){await subscription.unsubscribe();throw new Error((await saved.json()).detail||'新しい通知登録に失敗しました。');}
    localStorage.setItem(KRESTIVA_PUSH_KEY,'1');
    if(status)status.textContent='✅ 新しい公開キーで通知を再登録しました。テスト通知で確認できます。';
    const disable=document.getElementById('disablePushNotifications');
    if(disable)disable.hidden=false;
  }catch(error){
    if(status)status.textContent='再登録エラー：'+(error.message||String(error));
  }finally{button.disabled=false;button.textContent='🔄 通知を再登録';}
}
async function testKrestivaPushNotification(){
  const status=document.getElementById('pushNotificationStatus');
  const button=document.getElementById('testPushNotifications');
  try{
    if(!('serviceWorker'in navigator)||!('PushManager'in window))throw new Error('この端末はプッシュ通知に対応していません。');
    if(Notification.permission!=='granted')throw new Error('先に通知を許可して「通知を再登録」を押してください。');
    const registration=await navigator.serviceWorker.getRegistration('/');
    const subscription=await registration?.pushManager.getSubscription();
    if(!subscription)throw new Error('この端末は未登録です。「通知を再登録」を押してください。');
    if(button){button.disabled=true;button.textContent='送信中…';}
    if(status)status.textContent='テスト通知をサーバーへ送信しています…';
    const response=await fetch('/api/push/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({endpoint:subscription.endpoint}),cache:'no-store'});
    const data=await response.json().catch(()=>({}));
    if(!response.ok)throw new Error(data.detail||'テスト通知の送信に失敗しました。');
    if(status)status.textContent='✅ '+(data.message||'テスト通知を送信しました。iPhoneの通知センターを確認してください。');
  }catch(error){
    if(status)status.textContent='❌ テスト通知エラー：'+(error?.message||String(error));
  }finally{
    if(button){button.disabled=false;button.textContent='📨 テスト通知を送信';}
  }
}
window.testKrestivaPushNotification=testKrestivaPushNotification;

async function disableKrestivaPushNotifications(){
  const status=document.getElementById('pushNotificationStatus');
  try{
    const registration=await navigator.serviceWorker.getRegistration('/');
    const subscription=await registration?.pushManager.getSubscription();
    if(subscription){
      const removed=await fetch('/api/push/subscribe',{method:'DELETE',headers:{'Content-Type':'application/json'},body:JSON.stringify({endpoint:subscription.endpoint})});
      if(!removed.ok)throw new Error('サーバー側の通知登録を解除できませんでした。');
      await subscription.unsubscribe();
    }
    localStorage.removeItem(KRESTIVA_PUSH_KEY);
    if(status)status.textContent='この端末への通知を停止しました。';
    await updateKrestivaPushUi();
  }catch(error){if(status)status.textContent='通知停止に失敗しました：'+(error.message||error);}
}

// Create the notification panel immediately; the settings tab itself may be hidden until selected.
ensureKrestivaPushPanel();

(()=>{
 window.rebuildHistoricalBacktest=rebuildHistoricalBacktest;
 window.loadAllTimePredictionPerformance=loadAllTimePredictionPerformance;
 window.loadCourseShadowComparison=window.loadCourseShadowComparison||loadCourseShadowComparison;
 window.__krestivaShowFailureAnalysis=async()=>{
  const buttons=[...document.querySelectorAll('#auditQuickNav button')];
  const trigger=buttons.find(b=>b.textContent.includes('敗因分析'));
  const setLabel=value=>{if(trigger)trigger.textContent=value;};
  try{
   setLabel('03-08 分析データを取得中…');
   const target=document.getElementById('predictionAuditStatus');
   if(target)target.textContent='03-08 敗因分析を読み込んでいます…';
   await _loadPredictionAuditSnapshot();
   const card=document.getElementById('auditFailureAnalysis');
   if(card){
    setLabel('03-08 🔎 敗因分析を表示中');
    card.scrollIntoView({behavior:'smooth',block:'start'});
   }else{
    setLabel('03-08 分析データなし｜03-02照合を確認');
   }
  }catch(error){
   setLabel('03-08 読込失敗｜もう一度押す');
   const target=document.getElementById('predictionAuditStatus');
   if(target)target.textContent='敗因分析の読み込みエラー：'+(error?.message||String(error));
  }
 };;
 const bind=()=>{
  const items=[
   ['historicalBacktestRunButton',()=>window.rebuildHistoricalBacktest(),'historicalBacktestStatus','参考再計算'],
   ['allTimePerformanceRunButton',()=>window.loadAllTimePredictionPerformance(),'allTimePredictionPerformance','累計分析'],
   ['courseShadowCompareButton',()=>window.loadCourseShadowComparison(),'courseShadowComparison','AI比較'],
   ['showFailureAnalysisButton',async()=>{
     const status=document.getElementById('failureAnalysisLauncherStatus');
     if(status)status.textContent='保存済み検証データを読み込み中…';
     await _loadPredictionAuditSnapshot();
     const card=document.getElementById('auditFailureAnalysis');
     if(card){card.scrollIntoView({behavior:'smooth',block:'start'});if(status)status.textContent='分析を表示しました。下の8項目と件数を確認してください。';}
     else if(status)status.textContent='分析パネルを作成できませんでした。日付と検証データを確認してください。';
   },'failureAnalysisLauncherStatus','敗因分析']
  ];
  for(const [id,run,statusId,label] of items){
   const button=document.getElementById(id);
   if(!button||button.dataset.auditBound==='1')continue;
   button.dataset.auditBound='1';
   button.addEventListener('click',async event=>{
    event.preventDefault();
    const status=document.getElementById(statusId);
    if(status)status.textContent=label+'を開始しています…';
    const original=button.textContent;
    button.disabled=true;
    button.textContent=label+'…';
    try{await run();}
    catch(error){if(status)status.textContent='エラー：'+(error?.message||String(error));}
    finally{button.disabled=false;button.textContent=original;}
   });
  }
 };
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',bind,{once:true});
 else bind();
})();
const initKrestivaAppAfterLoad=()=>{
 // app-core.js may be injected after window.load on iOS; initialize immediately then.
 updateKrestivaPushUi();
 // The home panel is the initial screen; tab-switch handlers do not run on first paint.
 // Start its dashboard request explicitly after app-core is ready (including late iOS Safari loads).
 const homePanel=document.querySelector('[data-panel="home"]');
 if(homePanel&&!homePanel.hidden&&typeof loadHomeDashboard==='function'){
  loadHomeDashboard().catch(error=>{
   const dateNode=document.getElementById('dashboardDate');
   const statusNode=document.getElementById('dashboardStatus');
   if(dateNode)dateNode.textContent='状況データの取得に失敗しました';
   if(statusNode)statusNode.textContent='ダッシュボードの初期読み込みに失敗しました：'+(error?.message||String(error));
  });
 }
 // Explicitly start the home deadline feed from the same reliable app-ready hook.
 // Do not rely only on the earlier startup timeout or tab-click listeners on iOS Safari.
 const upcomingList=document.getElementById('dashboardUpcomingList');
 if(upcomingList){
  const upcomingClock=document.getElementById('dashboardUpcomingClock');
  try{
   if(upcomingClock)upcomingClock.textContent='締切情報を取得しています…';
   console.info('[KRESTIVA] home deadline startup: begin');
   // Invoke the request function directly from the app-ready hook.
   // This bypasses tab listeners and interval setup if iOS Safari misses them.
   if(typeof loadUpcomingRaces==='function')loadUpcomingRaces(false);
   else if(upcomingClock)upcomingClock.textContent='締切情報の機能を読み込めません（再読み込みしてください）';
  }catch(error){
   console.error('[KRESTIVA] home deadline startup failed',error);
   if(upcomingClock)upcomingClock.textContent='締切情報の起動エラー：'+(error?.message||String(error));
  }
  if(typeof startUpcomingRaceRefresh==='function'){
   try{startUpcomingRaceRefresh();}catch(error){console.error('[KRESTIVA] home deadline refresh timer failed',error);}
  }
 }
 refreshAutoPredictionStatus();
 if(window.__krestivaStatusTimerStarted)return;
 window.__krestivaStatusTimerStarted=true;
 // ステータス欄が画面近くにある時だけ更新し、離れた位置のスクロールを妨げない。
 setInterval(()=>{
  if(document.visibilityState!=='visible')return;
  const panel=document.getElementById('autoPredictionStatus')?.closest('section');
  if(!panel)return;
  const rect=panel.getBoundingClientRect();
  const nearViewport=rect.bottom>=-window.innerHeight*0.5&&rect.top<=window.innerHeight*1.5;
  if(nearViewport)refreshAutoPredictionStatus();
 },60000);
};
if(document.readyState==='complete')initKrestivaAppAfterLoad();
else window.addEventListener('load',initKrestivaAppAfterLoad,{once:true});

// Settings content is rendered lazily after the initial page load on iPhone.
// Watch for its insertion and then replace the placeholder status immediately.
if('MutationObserver'in window){
 const pushSettingsObserver=new MutationObserver(()=>{
  const panel=document.querySelector('[data-panel="settings"]');
  if(panel){
   ensureKrestivaPushPanel();
   updateKrestivaPushUi();
   if(document.getElementById('krestivaPushSettings'))pushSettingsObserver.disconnect();
  }
 });
 pushSettingsObserver.observe(document.documentElement,{childList:true,subtree:true});
}

// KRESTIVA: reflect BOATERS odds in the AI screen immediately after the server confirms DB persistence.
(function(){
  if(window.__KRESTIVA_SAFARI_DB_AUTO_APPLY__)return;
  window.__KRESTIVA_SAFARI_DB_AUTO_APPLY__=true;
  let timer=null,busy=false,lastApplied='';
  async function checkSavedOdds(){
    if(document.visibilityState!=='visible'||busy)return;
    const aiPanel=document.querySelector('[data-panel="ai"]');
    const oddsPanel=document.querySelector('[data-panel="odds"]');
    const active=(aiPanel&&!aiPanel.hidden)||(oddsPanel&&!oddsPanel.hidden);
    if(!active)return;
    const date=(document.getElementById('raceDate')?.value||'').replaceAll('-','');
    const venue=Number(document.getElementById('venue')?.value||0);
    const race=Number(document.getElementById('race')?.value||0);
    if(!/^\d{8}$/.test(date)||venue<1||venue>24||race<1||race>12)return;
    busy=true;
    try{
      const url='/api/odds/safari-persistence-status/'+venue+'/'+race+'?race_date='+encodeURIComponent(date)+'&_='+Date.now();
      const response=await fetch(url,{cache:'no-store',headers:{'Accept':'application/json'}});
      if(!response.ok)return;
      const data=await response.json();
      if(data.snapshot_saved!==true||!Number(data.odds_count||0))return;
      const marker=[date,venue,race,data.phase||'live',data.snapshot_saved_at||data.completed_at||data.received_at||data.receivedAt||data.odds_count].join(':');
      if(marker===lastApplied)return;
      const refreshed=typeof window.loadOdds==='function'?await window.loadOdds(true):false;
      if(!refreshed)return;
      lastApplied=marker;
      if(typeof window.loadSelectedRaceOdds==='function'){
        const panel=document.getElementById('krRaceOddsPanel');
        if(panel&&!panel.hidden)await window.loadSelectedRaceOdds(true);
      }
      const status=document.getElementById('oddsStatus');
      if(status)status.textContent='BOATERSから保存された最新オッズをAI画面へ自動反映しました。';
      const aiStatus=document.getElementById('independentModelTicketsStatus');
      if(aiStatus)aiStatus.textContent='保存済みオッズを反映しました。';
    }catch(error){
      console.warn('[KRESTIVA] saved odds auto-apply check failed',error);
    }finally{busy=false;}
  }
  function start(){
    if(timer)clearInterval(timer);
    timer=setInterval(checkSavedOdds,15000);
    checkSavedOdds();
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start,{once:true});
  else start();
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)checkSavedOdds();});
  window.addEventListener('krestiva:boaters-return',()=>{setTimeout(checkSavedOdds,400);setTimeout(checkSavedOdds,1800);setTimeout(checkSavedOdds,4200);});
  window.addEventListener('focus',()=>{if(!document.hidden)setTimeout(checkSavedOdds,500);});
})();

try{document.addEventListener('DOMContentLoaded',updateAiDataReadiness);let krxReadinessTimer=0;document.addEventListener('change',()=>{clearTimeout(krxReadinessTimer);krxReadinessTimer=setTimeout(updateAiDataReadiness,320);},{passive:true});setInterval(()=>{if(document.visibilityState==='visible'&&document.querySelector('[data-panel="ai"]')?.hidden===false)updateAiDataReadiness();},60000);}catch(_){}
/* 2027-01-01: harden memo taps on iOS Safari; route through one capture handler. */
(function(){
  if(window.__krestivaMemoTapGuardReady)return;
  window.__krestivaMemoTapGuardReady=true;
  window.openOddsMemoFromEdge=function(){
    const panel=document.getElementById('oddsMemoPanel');
    if(!panel)return;
    const opening=!panel.classList.contains('open');
    panel.classList.toggle('open',opening);
    document.querySelector('.odds-memo-fab')?.classList.remove('revealed');
    if(opening&&typeof window.renderOddsMemo==='function')window.renderOddsMemo();
  };
  window.toggleOddsMemo=function(){
    const panel=document.getElementById('oddsMemoPanel');
    if(!panel)return;
    const opening=!panel.classList.contains('open');
    panel.classList.toggle('open',opening);
    document.querySelector('.odds-memo-fab')?.classList.remove('revealed');
    if(opening&&typeof window.renderOddsMemo==='function')window.renderOddsMemo();
  };
  const bind=function(){
    document.addEventListener('click',function(event){
      const fab=event.target&&event.target.closest?event.target.closest('button.odds-memo-fab'):null;
      if(!fab)return;
      event.preventDefault();
      event.stopImmediatePropagation();
      window.openOddsMemoFromEdge();
    },true);
    document.addEventListener('click',function(event){
      const close=event.target&&event.target.closest?event.target.closest('#oddsMemoPanel .odds-memo-titlebar button'):null;
      if(!close)return;
      event.preventDefault();
      event.stopImmediatePropagation();
      window.toggleOddsMemo();
    },true);
  };
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',bind,{once:true});
  else bind();
})();

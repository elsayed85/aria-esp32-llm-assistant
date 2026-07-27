"use strict";
const $=id=>document.getElementById(id);
const esc=s=>(s||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
let currentState='', composerMode='ask', busy=false;   // '' so the first setState('idle') always initialises the pill
let devices=[], selected=null;
const memHistory=[];
/* ---- state contract: the single source of truth, injected by the server as
   window.__STATES__ (see server/state.py). The caption / dot-colour / animation /
   aurora / 2D-fallback maps are DERIVED from it, so adding or changing a state
   propagates everywhere automatically and the dashboard colours match the device
   ring exactly. No hand-maintained per-state tables. */
const STATES = window.__STATES__ || {};
const _hex  = a => '#'+a.map(v=>Math.max(0,Math.min(255,Math.round(v))).toString(16).padStart(2,'0')).join('');
const _lite = (a,n=70) => a.map(v=>Math.min(255,v+n));
const _rgba = (a,al) => 'rgba('+a[0]+','+a[1]+','+a[2]+','+al+')';
const CAP={}, DOTC={}, ANIM={}, AURA={}, GRAD2={};
for(const [n,s] of Object.entries(STATES)){
  CAP[n]=[s.caption, s.subtitle||''];
  DOTC[n]=_hex(s.rgb);
  ANIM[n]=!!s.animated;
  AURA[n]=[_rgba(s.rgb,.42), _rgba(_lite(s.rgb),.34)];
  GRAD2[n]=[s.rgb, _lite(s.rgb,90)];
}

async function post(url,body){try{
  const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
  const j=await r.json().catch(()=>null);
  /* Surface the server's own explanation ("device is playing — controls paused") rather
     than a bare "HTTP 503": the board routes answer 502/503 with an {error} body. */
  if(!r.ok) throw new Error((j&&(j.error||j.detail))||('HTTP '+r.status));
  return j;
}catch(e){ toast(e.message); }}
async function getj(url){ const r=await fetch(url); return await r.json(); }

/* ---------- device picker ---------- */
async function loadDevices(){
  $('devlist').innerHTML='<div class="empty" style="padding:10px;color:var(--muted)">Scanning…</div>';
  try{ const d=await getj('/api/devices'); devices=d.devices||[];
    const saved=localStorage.getItem('deviceId');
    selected = devices.find(x=>x.id===saved&&x.kind==='wifi')
            || devices.find(x=>x.default&&x.online)
            || devices.find(x=>x.kind==='wifi'&&x.online)
            || devices.find(x=>x.kind==='wifi') || null;
    renderDevices();
  }catch(e){ $('devlist').innerHTML='<div class="empty" style="color:#ff9a9a">Could not reach the dashboard server.</div>'; }
}
function renderDevices(){
  const list=$('devlist'); list.innerHTML='';
  devices.forEach(d=>{
    const el=document.createElement('div');
    el.className='dev'+(d===selected?' sel':'')+(d.online?'':' off')+(d.kind==='usb'?' disabled':'');
    el.innerHTML='<div class="dev-ic">'+(d.kind==='wifi'?'📡':'🔌')+'</div>'
      +'<div class="dev-main"><div class="dev-name">'+esc(d.name)+'</div><div class="dev-addr">'+esc(d.addr)+'</div></div>'
      +'<div class="dev-st"><span class="dot"></span>'+(d.online?'online':'offline')+'</div>';
    if(d.kind==='usb'){ el.title='USB is for flashing/serial — the dashboard talks to the board over WiFi.'; }
    else el.onclick=()=>{ selected=d; localStorage.setItem('deviceId',d.id); renderDevices(); };
    list.appendChild(el);
  });
  const ok = selected && selected.kind==='wifi' && selected.online;
  $('pkConnect').disabled=!ok;
  $('pkConnect').textContent = ok ? 'Connect' : (selected&&!selected.online ? 'Device offline' : 'Select a device');
}
function doConnect(){ startSession(); }
function startSession(){
  if(!selected||selected.kind!=='wifi') return;
  $('picker').classList.add('hidden');
  document.body.classList.add('ready');
  $('hdrSub').textContent=selected.addr;
  post('/api/select',{ip:selected.ip,port:selected.port});
  if(!sessionStorage.getItem('greeted')){ post('/api/connect'); sessionStorage.setItem('greeted','1'); }  // greet once per session
  refreshAll(); poke(); sizeAll(); showPlayer();
}
function showPicker(){ inCall=false; setCallUI(false); closeDrawers(); $('picker').classList.remove('hidden'); loadDevices(); }
function disconnectDevice(){ if(inCall){inCall=false;setCallUI(false);} closeDrawers(); sessionStorage.removeItem('greeted');
  post('/api/disconnect'); setTimeout(showPicker,350); }

/* ---------- orb interaction (mirrors the device K2): TAP = one turn · HOLD = call ---------- */
let inCall=false;
function orbReady(){ return document.body.classList.contains('ready') && $('picker').classList.contains('hidden'); }
function singleTurn(){                                  // quick tap / Space: one listen → reply → Ready
  if(!orbReady()) return;
  if(currentState==='listening'){ post('/api/stop_listening',{}); return; }  // already listening → tap sends the turn now
  if(inCall) return;                                   // in a call & not listening (thinking/speaking) → ignore the tap
  if(currentState!=='idle'&&currentState!=='ready') return;  // a turn is already running → don't double-fire
  post('/api/converse',{});                            // fire-and-forget; states arrive over WS
}
function startCall(){                                   // press-and-hold: continuous hands-free call
  if(!orbReady()||inCall) return;
  post('/api/call/start',{});   // server-driven: the WS 'call' event flips inCall + the UI on
}
function endCall(){ post('/api/call/end',{}); inCall=false; setCallUI(false); }
/* hold detection */
let _holdTimer=null, _held=false; const HOLD_MS=550;
function orbDown(){ if(!orbReady()) return; _held=false; clearTimeout(_holdTimer);
  _holdTimer=setTimeout(()=>{ _held=true; startCall(); }, HOLD_MS); }        // held long enough → call
function orbUp(){ if(_holdTimer){ clearTimeout(_holdTimer); _holdTimer=null; }
  if(_held){ _held=false; return; }                    // the hold already started a call
  singleTurn(); }                                      // otherwise it was a quick tap
function orbCancel(){ if(_holdTimer){ clearTimeout(_holdTimer); _holdTimer=null; } _held=false; }
function setCallUI(on){
  $('callbar').hidden=!on;
  document.body.classList.toggle('incall',on);
  $('composerInput').disabled=on;
  if(on){ toggleType(false); setState('listening'); }
  // Call ended: always return the orb + caption pill to rest. The old guard
  // (only re-set idle if already idle) left the pill stuck on "Listening"/"Speaking"
  // when you hung up mid-turn. The server also emits state=idle to confirm/resync.
  else if(!PREVIEW) setState('idle');
}
function sendComposer(){ const el=$('composerInput'),t=el.value.trim(); if(!t)return;
  post(composerMode==='ask'?'/api/ask':'/api/say',{text:t}); el.value=''; el.focus(); }
function clearMem(){ post('/api/reset_memory',{}); $('convo').innerHTML='<div class="empty" id="empty">✦ Chat cleared.</div>'; }
async function scan(){ const s=await getj('/api/board/scan');
  $('t_scan').textContent = (s&&s.busy) ? '⏸ paused — playing music' : (Array.isArray(s)?s.join('  '):(s.raw||JSON.stringify(s))); }
function pickAudio(){ $('audioFile').click(); }
async function uploadAudio(input){ const f=input.files[0]; if(!f)return; input.value='';
  const ext=(f.name.split('.').pop()||'bin').toLowerCase(); toast('Playing '+f.name+'…',true);
  try{ const r=await fetch('/api/play_audio?ext='+encodeURIComponent(ext)+'&name='+encodeURIComponent(f.name),
    {method:'POST',headers:{'Content-Type':'application/octet-stream'},body:await f.arrayBuffer()});
    if(!r.ok) throw new Error('HTTP '+r.status);
  }catch(e){ toast('Play failed: '+e.message); } }

/* ---------- drawers / composer / chrome reveal ---------- */
function openDrawer(which){
  closeDrawers(true);
  $(which==='chat'?'drawerChat':'drawerCfg').classList.add('open');
  document.body.classList.add('ui-open');
}
function closeDrawers(keepOpenClass){
  $('drawerChat').classList.remove('open'); $('drawerCfg').classList.remove('open');
  if(!keepOpenClass) document.body.classList.remove('ui-open');
}
function toggleType(force){
  const w=$('composerWrap'); const show = force===undefined ? w.hidden : force;
  w.hidden=!show;
  if(show){ document.body.classList.add('ui-open'); $('composerInput').focus(); }
  else { if(!$('drawerChat').classList.contains('open')&&!$('drawerCfg').classList.contains('open')) document.body.classList.remove('ui-open'); }
}
let hideTimer;
function poke(){ document.body.classList.add('active'); clearTimeout(hideTimer);
  hideTimer=setTimeout(()=>document.body.classList.remove('active'),3600); }
document.addEventListener('mousemove',poke); document.addEventListener('touchstart',poke,{passive:true});
document.addEventListener('keydown',poke);
document.addEventListener('mousemove',e=>{ mx=(e.clientX/innerWidth)*2-1; my=(e.clientY/innerHeight)*2-1; },{passive:true});

$('mode').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;
  composerMode=b.dataset.m;[...$('mode').children].forEach(x=>x.setAttribute('aria-pressed',x===b));
  $('composerInput').placeholder=composerMode==='ask'?'Ask Claude anything…':'Type text for Aria to say aloud…';});
function sliderFill(el){ el.style.setProperty('--p',(el.value-el.min)/(el.max-el.min)*100+'%'); $(el.id==='vol'?'voln':'gainn').textContent=el.value; }
$('ipchip').onclick=()=>{const ip=$('ipval').textContent;if(ip&&ip!=='—'){navigator.clipboard?.writeText(ip);toast('Copied '+ip,true);}};
$('hit').addEventListener('pointerdown',orbDown);
$('hit').addEventListener('pointerup',orbUp);
$('hit').addEventListener('pointercancel',orbCancel);
// keyboard: tap Space = one turn; hold Space = call (ignore auto-repeat while held)
document.addEventListener('keydown',e=>{
  if(e.code==='Space'&&!e.repeat&&document.body.classList.contains('ready')&&!/^(INPUT|TEXTAREA)$/.test(document.activeElement.tagName)){e.preventDefault();orbDown();}
});
document.addEventListener('keyup',e=>{ if(e.code==='Space') orbUp(); });

/* ---------- state / captions ---------- */
function setState(s){
  if(s===currentState) return;      // heartbeat re-asserts the same state -> nothing to redraw (no flicker)
  currentState=s; $('cap').dataset.state=s;
  const [cap]=CAP[s]||[s]; const anim=ANIM[s]||false;
  const capEl=$('cap');
  // Surface EVERY state so the pill always says what the device is really doing;
  // only true rest (idle) shows the calm "Ready". Colours come from the contract.
  capEl.style.setProperty('--dot',DOTC[s]||'#8ab4ff');
  capEl.classList.toggle('show',true);
  capEl.innerHTML='<i class="dot"></i><b>'+esc(cap)+(anim?'<span class="dots"></span>':'')+'</b>';
  if(s==='success'&&window.__orbBounce) window.__orbBounce();   // a happy little bounce
  busy=(s!=='idle');
  const [x,y]=AURA[s]||AURA.idle; $('aurora').style.setProperty('--auraA',x); $('aurora').style.setProperty('--auraB',y);
  if(s==='thinking'||s==='tool') showTyping(); else hideTyping();
}
let speechTimer, speechSwap;
function flashSpeech(text,who){ const el=$('speech');
  clearTimeout(speechTimer); clearTimeout(speechSwap);
  const hold = who==='you' ? 3200 : Math.min(11000, 3600 + text.length*45);   // your line is brief; replies linger by length
  const show=()=>{
    el.className='speech show'+(who==='you'?' you':'');
    el.textContent=(who==='you'?'“'+text+'”':text);
    speechTimer=setTimeout(()=>{ el.classList.remove('show');                 // fade out, then clear so nothing lingers over the orb
      speechSwap=setTimeout(()=>{ if(!el.classList.contains('show')) el.textContent=''; }, 520); }, hold);
  };
  // crossfade: if a caption is already up (e.g. your line), fade it out before the reply swaps in
  if(el.classList.contains('show') && el.textContent){ el.classList.remove('show'); speechSwap=setTimeout(show,200); }
  else show();
}
let typingEl=null;
function showTyping(){hideTyping();const e=$('empty');if(e)e.remove();
  typingEl=document.createElement('div');typingEl.className='row aria typing';
  typingEl.innerHTML='<div class="av a">A</div><div class="bub"><i></i><i></i><i></i></div>';
  $('convo').appendChild(typingEl);scrollConvo();}
function hideTyping(){if(typingEl){typingEl.remove();typingEl=null;}}
function bubble(who,text,cls){const e=$('empty');if(e)e.remove();hideTyping();
  const d=document.createElement('div');d.className='row '+cls;
  d.innerHTML=cls==='you'?'<div class="av u">U</div>':'<div class="av a">A</div>';
  const bub=document.createElement('div');bub.className='bub';d.appendChild(bub);
  $('convo').appendChild(d);
  if(cls==='aria'){ typeInto(bub,text); } else { bub.textContent=text; scrollConvo(); }}
function typeInto(el,text){ let i=0; el.textContent='';
  (function step(){ if(i<text.length){ i=Math.min(text.length,i+2); el.textContent=text.slice(0,i); scrollConvo(); setTimeout(step,14);} })(); }
function scrollConvo(){const c=$('convo');c.scrollTop=c.scrollHeight;}

/* ---------- telemetry ---------- */
function updateSignal(rssi){ if(rssi==null){$('t_rssi').innerHTML='<small>offline</small>';[...$('t_bars').children].forEach(b=>b.classList.remove('on'));return;}
  $('t_rssi').innerHTML=rssi+' <small>dBm</small>';
  const q=Math.max(0,Math.min(100,Math.round(2*(rssi+100)))), on=q>=75?4:q>=50?3:q>=28?2:q>=8?1:0;
  const color=rssi>=-60?'var(--good)':rssi>=-75?'var(--warning)':'var(--critical)';
  [...$('t_bars').children].forEach((b,i)=>{b.classList.toggle('on',i<on);if(i<on)b.style.setProperty('--sig',color);else b.style.removeProperty('--sig');});}
function fmtUptime(ms){let s=Math.floor(ms/1000);const d=(s/86400)|0;s%=86400;const h=(s/3600)|0;s%=3600;const m=(s/60)|0;
  return d?d+'d '+h+'h':h?h+'h '+m+'m':m?m+'m '+(s%60)+'s':s+'s';}
function sparkline(id,arr){const svg=$(id);if(arr.length<2){svg.innerHTML='';return;}
  const w=120,h=24,pad=3,min=Math.min(...arr),max=Math.max(...arr),rng=(max-min)||1;
  const pts=arr.map((v,i)=>(pad+i/(arr.length-1)*(w-2*pad)).toFixed(1)+','+(h-pad-(v-min)/rng*(h-2*pad)).toFixed(1));
  const l=pts[pts.length-1].split(',');
  svg.innerHTML='<polyline fill="none" stroke="#3987e5" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" points="'+pts.join(' ')+'"/><circle cx="'+l[0]+'" cy="'+l[1]+'" r="2.5" fill="#6aa8ff"/>';}
let uptimeBase=0, uptimeAt=0;
function setUptime(ms){ uptimeBase=ms; uptimeAt=performance.now(); $('t_up').textContent=fmtUptime(ms); }
function applyStatus(s){
  // self-heal: if the server says no call is active but our UI still shows one
  // (a missed call=false event / device-side hang-up), clear it. Never turns a call ON.
  if(s && s.call===false && inCall){ inCall=false; setCallUI(false); }
  if(s && s.connected!==false && s.ip){
    $('ipval').textContent=s.ip; updateSignal(s.rssi);
    const mb=s.freemem/1048576;
    $('t_mem').innerHTML=mb.toFixed(2)+' <small>MB</small>';
    memHistory.push(mb); if(memHistory.length>16)memHistory.shift(); sparkline('sp_mem',memHistory);
    if(s.uptime_ms!=null) setUptime(s.uptime_ms);
  } else { updateSignal(null); $('ipval').textContent='unreachable'; uptimeAt=0; }
}
let clockBase=null, clockAt=0;
function applyRtc(s){
  if(!s||!s.time) return;
  const m=/(\d{1,2}):(\d{2})(?::(\d{2}))?/.exec(s.time);
  if(m){ clockBase=(+m[1])*3600+(+m[2])*60+(+(m[3]||0)); clockAt=performance.now(); tickClock(); }
  else { clockBase=null; $('t_rtc').textContent=s.time; }
  $('t_rtcd').textContent=s.date||'on-board RTC';
}
function tickClock(){ if(clockBase==null) return;
  const p=n=>(n<10?'0':'')+n, t=Math.floor(clockBase+(performance.now()-clockAt)/1000)%86400;
  $('t_rtc').textContent=p(t/3600|0)+':'+p(t/60%60|0)+':'+p(t%60|0); }
setInterval(()=>{ if(uptimeAt) $('t_up').textContent=fmtUptime(uptimeBase+(performance.now()-uptimeAt)); tickClock(); },1000);
async function refreshStatus(){ try{ applyStatus(await getj('/api/board/status')); }catch(e){ updateSignal(null); } }
async function refreshRtc(){ try{ applyRtc(await getj('/api/board/rtc')); }catch(e){} }
async function refreshAll(){await refreshStatus();await scan();await refreshRtc();}

/* ---------- board command echoes (TONE/VOL/GAIN/LED) ---------- */
function handleBoard(op,data){
  if(op==='TONE'){ orbPulse(0.9); }
  else if(op==='VOL'){ const v=parseInt(data,10); if(!isNaN(v)){ $('vol').value=v; sliderFill($('vol')); } }
  else if(op==='GAIN'){ const g=parseInt(data,10); if(!isNaN(g)){ $('gain').value=g; sliderFill($('gain')); } }
  /* LED echoes are cosmetic; mood events already drive orb colour */
}

/* ===================================================================
   THE MODEL — a living orb. Real 3D (Three.js + bloom) with an
   automatic 2D-canvas fallback if WebGL / the CDN is unavailable.
   Both read the same globals: currentState, curLevel, moodRGB, inCall.
   =================================================================== */
let curLevel=0, lvlTarget=0, lvlEventAt=0, moodRGB=null, vizMode=null;
function computeLevel(now){
  let ambient = currentState==='listening'?0.11
              : currentState==='thinking'?0.10+0.06*Math.sin(now/300)
              : currentState==='tool'?0.11+0.06*Math.sin(now/240)
              : currentState==='speaking'?0.08
              : currentState==='music'?0.09
              : currentState==='connecting'?0.09+0.05*Math.sin(now/260)
              : currentState==='error'?0.13
              : 0.05+0.02*Math.sin(now/900);
  let target = (now-lvlEventAt<250) ? Math.min(0.98,Math.max(lvlTarget,ambient)) : ambient;
  const k = target>curLevel ? 0.5 : 0.14;   // fast attack, slow release -> orb tracks each beat
  curLevel += (target-curLevel)*k;
  return curLevel;
}
function orbPulse(strength){ lvlTarget=Math.max(lvlTarget,strength||0.9); lvlEventAt=performance.now(); }
function applyMood(rgb){
  moodRGB = (Array.isArray(rgb) && rgb.length===3) ? rgb : null;
  const root=document.documentElement.style;
  if(moodRGB){ const [r,g,b]=moodRGB, lite=c=>Math.min(255,c+70);
    root.setProperty('--c1','rgb('+r+','+g+','+b+')');
    root.setProperty('--c2','rgb('+lite(r)+','+lite(g)+','+lite(b)+')');
    root.setProperty('--glow','rgba('+r+','+g+','+b+',.6)');
  } else { root.removeProperty('--c1'); root.removeProperty('--c2'); root.removeProperty('--glow'); }
}

/* per-state motion + colour recipe for the orb */
// per-emotion recipe. amp/freq/speed/bloom = core energy · rot = spin · pS/pG/pR/pP =
// particle swirl/gather/spread/pulse · sx/sy/sz = core squash-stretch (body language).
const VIS={
  idle:      {amp:.11,freq:1.00,speed:.18,bright:.92,bloom:.55,rot:.0012, pS:.08,pG:0,  pR:1.00,pP:0,   sx:1,   sy:1,   sz:1  },
  listening: {amp:.18,freq:1.40,speed:.52,bright:1.02,bloom:.66,rot:.0018, pS:.35,pG:.10,pR:.95,pP:.05,  sx:.98, sy:1.05,sz:.98},
  thinking:  {amp:.20,freq:2.10,speed:1.10,bright:1.00,bloom:.64,rot:.006,  pS:.9, pG:.5, pR:.9, pP:0,   sx:1.03,sy:.97,sz:1.03},
  tool:      {amp:.22,freq:2.30,speed:1.35,bright:1.02,bloom:.68,rot:.008,  pS:1.0,pG:.6, pR:.88,pP:.05, sx:1.04,sy:.96,sz:1.04},
  speaking:  {amp:.24,freq:1.65,speed:.72,bright:1.08,bloom:.76,rot:.0022, pS:.30,pG:0,  pR:1.05,pP:.45, sx:1,   sy:1,   sz:1  },
  music:     {amp:.26,freq:1.55,speed:.80,bright:1.06,bloom:.74,rot:.003,  pS:.40,pG:0,  pR:1.10,pP:.55, sx:1,   sy:1,   sz:1  },
  connecting:{amp:.15,freq:1.30,speed:.60,bright:1.00,bloom:.60,rot:.004,  pS:.55,pG:.35,pR:.85,pP:0,   sx:1,   sy:1,   sz:1  },
  ready:     {amp:.15,freq:1.20,speed:.35,bright:1.00,bloom:.58,rot:.0014, pS:.12,pG:0,  pR:1.00,pP:0,   sx:1,   sy:1,   sz:1  },
  success:   {amp:.22,freq:1.20,speed:.50,bright:1.12,bloom:.80,rot:.002,  pS:.40,pG:0,  pR:1.22,pP:.30, sx:1.04,sy:1.06,sz:1.04},
  error:     {amp:.16,freq:1.70,speed:1.60,bright:.94,bloom:.50,rot:.001,  pS:.20,pG:0,  pR:1.10,pP:.10, sx:1.02,sy:.96,sz:1.02},
  disconnecting:{amp:.06,freq:1.00,speed:.20,bright:.45,bloom:.30,rot:.0006,pS:.05,pG:0, pR:.60,pP:0,   sx:.9,  sy:.9,  sz:.9 },
  off:       {amp:.02,freq:1.00,speed:.05,bright:.12,bloom:.12,rot:.0003, pS:.02,pG:0,  pR:.40,pP:0,   sx:.85, sy:.85, sz:.85},
};
let mx=0,my=0;   // cursor position (-1..1) for the aware parallax lean
let PREVIEW=false;   // /v2?s=<state> preview: lock the state against live WS events
const COL={
  idle:['#4aa3ff','#7fd6ff'], listening:['#22c55e','#a7f3d0'], thinking:['#f5a524','#ffe08a'],
  tool:['#f97316','#fdba74'],
  speaking:['#a78bfa','#f0abfc'], music:['#a78bfa','#c4b5fd'], connecting:['#22d3ee','#a5f3fc'], ready:['#22c55e','#a7f3d0'],
  success:['#34d399','#bbf7d0'], error:['#e23b3b','#ff7a7a'], disconnecting:['#64748b','#94a3b8'], off:['#1a1f2a','#2a3140'],
};
// Fail loud if the hand-tuned orb maps ever miss a contract state (they must cover all).
for(const _n of Object.keys(STATES)){ if(!VIS[_n]||!COL[_n]) console.warn('orb: no VIS/COL for state', _n); }

async function init3D(){
  if(!window.WebGLRenderingContext) throw new Error('no webgl');
  const THREE = await import('three');
  const {EffectComposer} = await import('three/addons/postprocessing/EffectComposer.js');
  const {RenderPass}     = await import('three/addons/postprocessing/RenderPass.js');
  const {UnrealBloomPass}= await import('three/addons/postprocessing/UnrealBloomPass.js');
  const {OutputPass}     = await import('three/addons/postprocessing/OutputPass.js');

  const canvas=$('scene');
  const renderer=new THREE.WebGLRenderer({canvas,antialias:true,alpha:true,powerPreference:'high-performance'});
  renderer.setClearColor(0x000000,0);
  const scene=new THREE.Scene();
  const camera=new THREE.PerspectiveCamera(42,1,0.1,100); camera.position.z=4.9;

  const NOISE=`
    vec3 mod289(vec3 x){return x-floor(x*(1.0/289.0))*289.0;}
    vec4 mod289(vec4 x){return x-floor(x*(1.0/289.0))*289.0;}
    vec4 permute(vec4 x){return mod289(((x*34.0)+1.0)*x);}
    vec4 taylorInvSqrt(vec4 r){return 1.79284291400159-0.85373472095314*r;}
    float snoise(vec3 v){
      const vec2 C=vec2(1.0/6.0,1.0/3.0); const vec4 D=vec4(0.0,0.5,1.0,2.0);
      vec3 i=floor(v+dot(v,C.yyy)); vec3 x0=v-i+dot(i,C.xxx);
      vec3 g=step(x0.yzx,x0.xyz); vec3 l=1.0-g; vec3 i1=min(g.xyz,l.zxy); vec3 i2=max(g.xyz,l.zxy);
      vec3 x1=x0-i1+C.xxx; vec3 x2=x0-i2+C.yyy; vec3 x3=x0-D.yyy;
      i=mod289(i);
      vec4 p=permute(permute(permute(i.z+vec4(0.0,i1.z,i2.z,1.0))+i.y+vec4(0.0,i1.y,i2.y,1.0))+i.x+vec4(0.0,i1.x,i2.x,1.0));
      float n_=0.142857142857; vec3 ns=n_*D.wyz-D.xzx;
      vec4 j=p-49.0*floor(p*ns.z*ns.z); vec4 x_=floor(j*ns.z); vec4 y_=floor(j-7.0*x_);
      vec4 x=x_*ns.x+ns.yyyy; vec4 y=y_*ns.x+ns.yyyy; vec4 h=1.0-abs(x)-abs(y);
      vec4 b0=vec4(x.xy,y.xy); vec4 b1=vec4(x.zw,y.zw);
      vec4 s0=floor(b0)*2.0+1.0; vec4 s1=floor(b1)*2.0+1.0; vec4 sh=-step(h,vec4(0.0));
      vec4 a0=b0.xzyw+s0.xzyw*sh.xxyy; vec4 a1=b1.xzyw+s1.xzyw*sh.zzww;
      vec3 p0=vec3(a0.xy,h.x); vec3 p1=vec3(a0.zw,h.y); vec3 p2=vec3(a1.xy,h.z); vec3 p3=vec3(a1.zw,h.w);
      vec4 norm=taylorInvSqrt(vec4(dot(p0,p0),dot(p1,p1),dot(p2,p2),dot(p3,p3)));
      p0*=norm.x; p1*=norm.y; p2*=norm.z; p3*=norm.w;
      vec4 m=max(0.6-vec4(dot(x0,x0),dot(x1,x1),dot(x2,x2),dot(x3,x3)),0.0); m=m*m;
      return 42.0*dot(m*m,vec4(dot(p0,x0),dot(p1,x1),dot(p2,x2),dot(p3,x3)));
    }`;

  const uni={
    uTime:{value:0}, uLevel:{value:0}, uAmp:{value:.15}, uFreq:{value:1.05}, uSpeed:{value:.2},
    uError:{value:0}, uBright:{value:1.0}, uOpacity:{value:1.0},
    uColorA:{value:new THREE.Color(COL.idle[0])}, uColorB:{value:new THREE.Color(COL.idle[1])},
  };
  const mat=new THREE.ShaderMaterial({
    uniforms:uni, transparent:true,
    vertexShader:NOISE+`
      uniform float uTime,uLevel,uAmp,uFreq,uSpeed,uError;
      varying float vDisp; varying vec3 vVN; varying vec3 vVP;
      // radial displacement of a point on the unit sphere
      float disp(vec3 sp){
        float t=uTime*uSpeed;
        float n =snoise(sp*uFreq + vec3(0.0,0.0,t));
        float n2=snoise(sp*uFreq*2.3 + vec3(t*1.3,0.0,0.0))*0.5;
        float d=(n+n2)*uAmp*(0.65 + uLevel*0.7);
        d+=uError*snoise(sp*5.0 + vec3(t*3.0))*0.14;   // gentle concerned shudder, not spikes
        return d;
      }
      void main(){
        vec3 sp=normalize(position);
        float d0=disp(sp);
        vec3 p0=sp*(1.0+d0);
        // recompute the normal from the displaced surface (finite differences)
        // so bumps shade like real 3D relief instead of a faceted crystal
        vec3 ref=abs(sp.y)<0.99?vec3(0.0,1.0,0.0):vec3(1.0,0.0,0.0);
        vec3 t1=normalize(cross(sp,ref)); vec3 t2=cross(sp,t1);
        float e=0.035;
        vec3 sa=normalize(sp+t1*e); vec3 pa=sa*(1.0+disp(sa));
        vec3 sb=normalize(sp+t2*e); vec3 pb=sb*(1.0+disp(sb));
        vec3 nrm=normalize(cross(pa-p0,pb-p0));
        vDisp=d0;
        vVN=normalize(normalMatrix*nrm);
        vec4 mv=modelViewMatrix*vec4(p0,1.0); vVP=mv.xyz;
        gl_Position=projectionMatrix*mv;
      }`,
    fragmentShader:`
      uniform vec3 uColorA,uColorB; uniform float uBright,uOpacity,uLevel;
      varying float vDisp; varying vec3 vVN; varying vec3 vVP;
      void main(){
        vec3 N=normalize(vVN); vec3 V=normalize(-vVP);
        float fres=pow(1.0-clamp(dot(N,V),0.0,1.0),3.4);
        float m=clamp(vDisp*2.6+0.5,0.0,1.0);
        vec3 body=mix(uColorA,uColorB,m);
        // deep, textured core + luminous fresnel rim = a plasma sphere, not a white sun
        vec3 col=body*(0.09+0.26*m) + uColorB*fres*(0.95+uLevel*0.4);
        col*=uBright;
        gl_FragColor=vec4(col,uOpacity);
      }`,
  });
  const geo=new THREE.IcosahedronGeometry(1.0,6);
  const orb=new THREE.Mesh(geo,mat);

  // ---- particle nebula: an emotional cloud around the core ----
  const PN=2000, pbase=new Float32Array(PN*3), pseed=new Float32Array(PN);
  for(let i=0;i<PN;i++){
    const y=1-(i/(PN-1))*2, rr=Math.sqrt(Math.max(0,1-y*y)), a=i*2.399963, rad=1.85+(i%41)/41*1.05;
    pbase[i*3]=Math.cos(a)*rr*rad; pbase[i*3+1]=y*rad; pbase[i*3+2]=Math.sin(a)*rr*rad;
    pseed[i]=(i%997)/997;
  }
  const pgeo=new THREE.BufferGeometry();
  pgeo.setAttribute('position',new THREE.BufferAttribute(pbase,3));
  pgeo.setAttribute('aSeed',new THREE.BufferAttribute(pseed,1));
  const puni={uTime:{value:0},uLevel:{value:0},uColor:{value:new THREE.Color(COL.idle[1])},
    uSwirl:{value:.08},uGather:{value:0},uSpread:{value:1},uPulse:{value:0},uSize:{value:1}};
  const pmat=new THREE.ShaderMaterial({uniforms:puni,transparent:true,depthWrite:false,blending:THREE.AdditiveBlending,
    vertexShader:`
      attribute float aSeed; uniform float uTime,uLevel,uSwirl,uGather,uSpread,uPulse,uSize;
      varying float vA;
      void main(){
        vec3 p=position; float r=length(p);
        float ang=uTime*uSwirl*(0.5+aSeed); float ca=cos(ang), sa=sin(ang);
        vec3 sp=vec3(p.x*ca-p.z*sa, p.y, p.x*sa+p.z*ca);   // swirl around Y
        float rr=mix(r, mix(1.3,1.6,aSeed), uGather);       // gather into an orbit AROUND the core
        rr*=uSpread;
        rr+=uPulse*sin(uTime*2.2+aSeed*24.0)*0.4;           // breathing pulse (speaking/success)
        rr+=uLevel*0.4*sin(uTime*3.0+aSeed*10.0);           // audio jitter
        vec3 fp=normalize(sp)*rr; fp.y+=sin(uTime*0.3+aSeed*6.28)*0.07;
        vec4 mv=modelViewMatrix*vec4(fp,1.0);
        float tw=0.5+0.5*sin(uTime*1.5+aSeed*40.0);
        vA=(0.10+0.26*tw)*(0.5+uLevel*0.7);                 // dim motes, not a blinding cloud
        gl_PointSize=min(uSize*(0.5+aSeed*1.1)*(34.0/-mv.z), 9.0);  // fine stardust, not big bokeh
        gl_Position=projectionMatrix*mv;
      }`,
    fragmentShader:`
      uniform vec3 uColor; varying float vA;
      void main(){ vec2 c=gl_PointCoord-0.5; float d=dot(c,c); if(d>0.25) discard;
        gl_FragColor=vec4(uColor, smoothstep(0.25,0.0,d)*vA); }`,
  });
  const dust=new THREE.Points(pgeo,pmat);

  // ---- reactor halo: two rings that spin up with activity ----
  const mkRing=(rad,tube,tilt)=>{ const m=new THREE.Mesh(new THREE.TorusGeometry(rad,tube,16,240),
    new THREE.MeshBasicMaterial({color:new THREE.Color(COL.idle[1]),transparent:true,opacity:0,blending:THREE.AdditiveBlending}));
    m.rotation.x=tilt; return m; };
  const ring=mkRing(1.5,0.006,1.15), ring2=mkRing(1.74,0.004,-0.6);

  // everything lives in one group that leans toward the cursor (feels aware of you)
  const world=new THREE.Group(); world.add(orb,dust,ring,ring2); scene.add(world);

  const composer=new EffectComposer(renderer);
  composer.addPass(new RenderPass(scene,camera));
  const bloom=new UnrealBloomPass(new THREE.Vector2(1,1),0.5,0.5,0.72);  // threshold 0.72 → only rim/hotspots bloom
  composer.addPass(bloom); composer.addPass(new OutputPass());

  function resize3D(){ const w=innerWidth,h=innerHeight,dpr=Math.min(2,devicePixelRatio||1);
    renderer.setPixelRatio(dpr); renderer.setSize(w,h); composer.setPixelRatio(dpr); composer.setSize(w,h);
    bloom.setSize(w,h); camera.aspect=w/h; camera.updateProjectionMatrix(); }
  resize3D(); window.addEventListener('resize',resize3D);

  const colA=new THREE.Color(COL.idle[0]), colB=new THREE.Color(COL.idle[1]);
  const tA=new THREE.Color(), tB=new THREE.Color();
  vizMode='3d';
  let bounce=0;                                  // 'happy' impulse (success / new turn)
  window.__orbBounce=()=>{ bounce=1; };
  function loop(){
    requestAnimationFrame(loop);
    const now=performance.now(), t=now/1000;
    const lv=computeLevel(now);
    const v=VIS[currentState]||VIS.idle;

    // core energy
    uni.uTime.value=t; uni.uLevel.value=lv;
    uni.uAmp.value    += (v.amp   -uni.uAmp.value)*0.05;
    uni.uFreq.value   += (v.freq  -uni.uFreq.value)*0.05;
    uni.uSpeed.value  += (v.speed -uni.uSpeed.value)*0.05;
    uni.uBright.value += (v.bright-uni.uBright.value)*0.06;
    uni.uError.value  += ((currentState==='error'?1:0)-uni.uError.value)*0.12;
    uni.uOpacity.value+= ((currentState==='disconnecting'?0.25:1)-uni.uOpacity.value)*0.08;

    // colour: mood override > idle rainbow shimmer > per-emotion palette
    if(moodRGB){ tA.setRGB(moodRGB[0]/255,moodRGB[1]/255,moodRGB[2]/255);
      tB.setRGB(Math.min(1,moodRGB[0]/255+.28),Math.min(1,moodRGB[1]/255+.28),Math.min(1,moodRGB[2]/255+.28)); }
    else if(currentState==='idle'){ tA.setHSL((t*0.03)%1,0.72,0.6); tB.setHSL((t*0.03+0.1)%1,0.85,0.72); }
    else { const c=COL[currentState]||COL.idle; tA.set(c[0]); tB.set(c[1]); }
    colA.lerp(tA,0.05); colB.lerp(tB,0.05);
    uni.uColorA.value.copy(colA); uni.uColorB.value.copy(colB);
    puni.uColor.value.copy(colB);

    // particle nebula: emotional behaviour
    puni.uTime.value=t; puni.uLevel.value=lv;
    puni.uSwirl.value  += (v.pS-puni.uSwirl.value)*0.04;
    puni.uGather.value += (v.pG-puni.uGather.value)*0.04;
    puni.uSpread.value += (v.pR-puni.uSpread.value)*0.04;
    puni.uPulse.value  += (v.pP-puni.uPulse.value)*0.06;

    // core: self-spin + emotional squash/stretch + happy bounce
    orb.rotation.y+=v.rot+lv*0.02; orb.rotation.x+=v.rot*0.4;
    bounce*=0.90; const pulse=1+lv*0.18, by=bounce*0.12;   // pump with the beat (shape, not light)
    orb.scale.x += (v.sx*pulse      - orb.scale.x)*0.12;
    orb.scale.y += (v.sy*pulse + by - orb.scale.y)*0.12;
    orb.scale.z += (v.sz*pulse      - orb.scale.z)*0.12;

    // reactor rings: appear with activity, spin faster when thinking / in a call
    const ringOn = inCall?0.7 : currentState==='thinking'?0.55 : currentState==='connecting'?0.5
                 : currentState==='speaking'?(0.24+lv*0.25) : currentState==='success'?0.4 : 0;
    const rs = currentState==='thinking'?0.05 : currentState==='connecting'?0.03 : inCall?0.012 : 0.02;
    [ring,ring2].forEach((rg,i)=>{ rg.material.color.copy(colB);
      rg.material.opacity += (ringOn-rg.material.opacity)*0.08;
      rg.rotation.z+=rs*(i?-0.8:1); rg.rotation.y+=rs*0.4*(i?1:-1); });

    // parallax: the whole being leans toward your cursor
    world.rotation.y += (mx*0.30 - world.rotation.y)*0.04;
    world.rotation.x += (my*0.20 - world.rotation.x)*0.04;

    bloom.strength=0.30+(v.bloom-0.5)*0.4+lv*0.28;
    composer.render();
  }
  loop();
}

/* --- 2D fallback: reactive canvas ring around the centre --- */
const cv=$('viz'), g2=cv.getContext('2d'); let vsize=[0,0];
const N=72, barVals=new Float32Array(N);
/* GRAD2 (the 2D-fallback bar colours) is derived from the contract at the top of
   this file — every state is covered automatically. */
function sizeViz(){ const dpr=Math.min(2,devicePixelRatio||1); vsize=[innerWidth,innerHeight];
  cv.width=innerWidth*dpr; cv.height=innerHeight*dpr; g2.setTransform(dpr,0,0,dpr,0,0); }
function drawViz(now){
  if(vizMode!=='2d') return;
  const lv=computeLevel(now);
  g2.clearRect(0,0,vsize[0],vsize[1]);
  const cx=vsize[0]/2, cy=vsize[1]/2, unit=Math.min(vsize[0],vsize[1]);
  const R0=unit*0.14, maxBar=unit*0.075, minBar=unit*0.006;
  const grad=GRAD2[currentState], flow=now/1000*(0.35+lv*2.4);
  // soft core
  const cg=g2.createRadialGradient(cx,cy,0,cx,cy,R0*1.5);
  const cc=moodRGB?('rgba('+moodRGB[0]+','+moodRGB[1]+','+moodRGB[2]+','):(grad?('rgba('+grad[0][0]+','+grad[0][1]+','+grad[0][2]+',') :'rgba(120,170,255,');
  cg.addColorStop(0,cc+(0.5+lv*0.4)+')'); cg.addColorStop(1,cc+'0)');
  g2.fillStyle=cg; g2.beginPath(); g2.arc(cx,cy,R0*1.5,0,Math.PI*2); g2.fill();
  for(let i=0;i<N;i++){
    const wob=0.32+0.68*Math.abs(Math.sin(i*0.55+now/210+Math.cos(i*0.13)));
    barVals[i]+=(lv*wob-barVals[i])*0.30;
    const len=minBar+barVals[i]*maxBar, a=(i/N)*Math.PI*2-Math.PI/2, ca=Math.cos(a), sa=Math.sin(a);
    let col,glow;
    if(moodRGB){ const br=0.42+0.58*Math.min(1,barVals[i]*1.3);
      col='rgb('+(moodRGB[0]*br|0)+','+(moodRGB[1]*br|0)+','+(moodRGB[2]*br|0)+')'; glow=col;
    } else if(grad){ let tt=(i/N+flow)%1; tt=tt<0.5?tt*2:(1-tt)*2; const br=0.42+0.58*Math.min(1,barVals[i]*1.3);
      const R=(grad[0][0]+(grad[1][0]-grad[0][0])*tt)*br|0,G=(grad[0][1]+(grad[1][1]-grad[0][1])*tt)*br|0,B=(grad[0][2]+(grad[1][2]-grad[0][2])*tt)*br|0;
      col='rgb('+R+','+G+','+B+')'; glow=col;
    } else { const hue=(i/N*360+now/40)%360; col='hsl('+hue+',92%,'+(52+lv*18)+'%)'; glow='hsl('+hue+',92%,60%)'; }
    g2.strokeStyle=col; g2.lineWidth=Math.max(1.8,unit*0.006); g2.lineCap='round';
    g2.shadowBlur=8+lv*20; g2.shadowColor=glow;
    g2.beginPath(); g2.moveTo(cx+ca*R0,cy+sa*R0); g2.lineTo(cx+ca*(R0+len),cy+sa*(R0+len)); g2.stroke();
  }
  g2.shadowBlur=0; requestAnimationFrame(drawViz);
}
function initViz(){
  init3D().catch(err=>{
    console.warn('[aria] 3D unavailable, using 2D fallback:',err&&err.message);
    $('scene').hidden=true; $('viz').hidden=false; vizMode='2d'; sizeViz();
    window.addEventListener('resize',sizeViz); requestAnimationFrame(drawViz);
  });
}
function sizeAll(){ if(vizMode==='2d') sizeViz(); }

/* ---------- toasts ---------- */
function toast(msg,ok){const d=document.createElement('div');d.className='toast';d.textContent=msg;
  if(ok){d.style.borderColor='var(--good)';d.style.color='#c9ffcf';d.style.background='rgba(8,20,8,.92)';}
  $('toasts').appendChild(d);
  setTimeout(()=>{d.style.transition='opacity .4s,transform .4s';d.style.opacity='0';d.style.transform='translateY(8px)';setTimeout(()=>d.remove(),400);},ok?1600:4200);}

/* ---------- websocket: react to every event ---------- */
// timers/alarms: surface a ringing alert so the event is never silently dropped
// (the WS 'alerts' message used to have no case at all).
let _ringingAlerts=new Set();
function applyAlerts(items){
  items=items||[];
  for(const a of items){ if(a.ringing && !_ringingAlerts.has(a.id)) toast('⏰ '+(a.label||'Timer'),true); }
  _ringingAlerts=new Set(items.filter(a=>a.ringing).map(a=>a.id));
}

let _wsBackoff=1000;   // reconnect backoff (ms) — grows to a cap, resets on connect
function connectWS(){
  const ws=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/ws');
  ws.onopen=()=>{$('live').className='live on';$('connlabel').textContent='live';_wsBackoff=1000;};
  ws.onclose=()=>{$('live').className='live off';$('connlabel').textContent='reconnecting';
    // exponential backoff (capped) so a downed server isn't hammered. On reconnect the
    // server replays state/call/status/rtc/alerts/nowplaying, so the UI resyncs itself.
    setTimeout(connectWS, _wsBackoff); _wsBackoff=Math.min(Math.round(_wsBackoff*1.7), 15000);};
  ws.onerror=()=>ws.close();
  ws.onmessage=ev=>{let m;try{m=JSON.parse(ev.data);}catch(_){return;}
    switch(m.t){
      case 'state': if(!PREVIEW) setState(m.state); break;
      case 'call':  inCall=m.active; setCallUI(m.active); break;
      case 'mood':  applyMood(m.rgb); break;
      case 'level': lvlTarget=m.v; lvlEventAt=performance.now(); break;
      case 'you':   bubble('You',m.text,'you'); flashSpeech(m.text,'you'); break;
      case 'reply': bubble('Aria',m.text,'aria'); flashSpeech(m.text,'aria'); if(window.__orbBounce)window.__orbBounce(); break;
      case 'board': handleBoard(m.op,m.data); break;
      case 'status':applyStatus(m); break;
      case 'rtc':   applyRtc(m); break;
      case 'alerts':applyAlerts(m.items); break;
      case 'info':  toast(m.msg,true); break;
      case 'error': toast(m.msg); break;
      case 'nowplaying': applyNowPlaying(m); break;
      case 'nowprogress': applyNowProgress(m); break;
      default: console.debug('unhandled WS event:', m.t, m);
    }};
}

/* ---------- now-playing card + library browser (works without AI) ---------- */
function music(action){ fetch('/api/music/'+action,{method:'POST'}).catch(()=>{}); }
function musicPause(){ music($('npPause').textContent==='►' ? 'resume' : 'pause'); }
function showPlayer(){ const c=$('nowcard'); if(c&&c.hidden){ c.hidden=false; applyNowPlaying({track:null}); } }

let _lib=[], _libShown=[];
async function toggleLib(force){
  const el=$('liblist'); const show = (force!==undefined)?force:el.hidden;
  el.hidden=!show;
  if(show){ await loadLibrary(); const f=$('libFilter'); if(f) f.focus(); }
}
async function loadLibrary(){
  try{ const r=await fetch('/api/music/library'); const j=await r.json(); _lib=j.tracks||[]; }catch(_){ _lib=[]; }
  const rows=$('librows'); rows.onclick=e=>{ const b=e.target.closest('.librow'); if(b) music_play(_libShown[+b.dataset.i]); };
  renderLib();
}
function renderLib(){
  const q=($('libFilter').value||'').toLowerCase().trim();
  _libShown=_lib.filter(n=>!q||n.toLowerCase().includes(q));
  $('librows').innerHTML=_libShown.length
    ? _libShown.map((n,i)=>'<button class="librow" data-i="'+i+'"><span class="li">♪</span><span class="lt">'+esc(n)+'</span></button>').join('')
    : '<div class="libempty">'+(_lib.length?'No matches':'No music yet — drop audio files into the music folder')+'</div>';
}
function music_play(name){ if(!name) return; post('/api/music/play',{track:name}); toggleLib(false); }
function playAll(sh){ post('/api/music/play_all',{shuffle:!!sh}); toggleLib(false); }

function applyNowPlaying(m){
  const card=$('nowcard'); if(!card) return;
  card.hidden=false;                                     // persistent mini-player (always reachable)
  if(!m.track){                                          // idle: nothing playing, but you can still browse
    document.body.classList.remove('playing');
    $('npTitle').textContent='Music';
    $('npSub').textContent='Nothing playing — tap ☰ to browse';
    $('npPause').textContent='►';
    $('npArt').hidden=true; $('npArt').style.backgroundImage='';
    $('nowcard').style.setProperty('--np','0%');
    return;
  }
  document.body.classList.add('playing');
  $('npTitle').textContent=m.title||m.track;
  const bits=[]; if(m.artist) bits.push(m.artist);
  bits.push((m.shuffle?'🔀 ':'')+(m.paused?'paused':'playing'));
  if(m.queue&&m.queue.length) bits.push('+'+m.queue.length+' in queue');
  $('npSub').textContent=bits.join(' · ');
  $('npPause').textContent=m.paused?'►':'❚❚';
  $('npShuf').classList.toggle('on',!!m.shuffle);
  { const r=$('npRepeat'); if(r) r.classList.toggle('on', m.repeat!==false); }
  const art=$('npArt');                                  // show cover only if one exists — no empty box
  if(m.art){ art.style.backgroundImage="url('/api/music/artwork?t="+encodeURIComponent(m.track)+"')"; art.hidden=false; }
  else { art.hidden=true; art.style.backgroundImage=''; }
}
function applyNowProgress(m){ if(m.total) $('nowcard').style.setProperty('--np',(100*m.pos/m.total).toFixed(1)+'%'); }

/* Draggable + edge-dockable player. Drag near the left/right edge → snaps vertical;
   near top/bottom → snaps as a bar; elsewhere → floats. State (position, dock side,
   minimized) animates smoothly and persists across refreshes. */
const SNAP = 60;   // px from an edge that triggers docking
function _npUpdateMin(el){ const b=el.querySelector('.npmin'); if(b) b.textContent = el.dataset.min==='1' ? '⤢' : '–'; }
function toggleMin(){ const c=$('nowcard'); if(!c) return;
  c.dataset.min = c.dataset.min==='1' ? '' : '1'; _npUpdateMin(c);
  requestAnimationFrame(()=>{ if(c._npReflow) c._npReflow(); c._npSave&&c._npSave(); }); }

function makeDraggable(el, key){
  if(!el) return;
  const M=8;
  const place=(x,y)=>{ el.style.left=x+'px'; el.style.top=y+'px';
    el.style.right='auto'; el.style.bottom='auto'; el.style.transform='none'; };
  const reflow=()=>{ // clamp / re-pin to the current dock after size or window changes
    const w=el.offsetWidth||280,h=el.offsetHeight||70,d=el.dataset.dock||'free';
    let x=parseFloat(el.style.left)||0, y=parseFloat(el.style.top)||0;
    if(d==='left')  x=M;
    if(d==='right') x=innerWidth-w-M;
    if(d==='top')   y=M;
    if(d==='bottom')y=innerHeight-h-M;
    place(Math.max(M,Math.min(innerWidth-w-M,x)), Math.max(M,Math.min(innerHeight-h-M,y))); };
  const save=()=>{ try{ localStorage.setItem(key,JSON.stringify({
    x:parseFloat(el.style.left)||0, y:parseFloat(el.style.top)||0,
    dock:el.dataset.dock||'free', min:el.dataset.min||'' })); }catch(_){} };
  el._npSave=save; el._npReflow=reflow;

  // restore saved state
  try{ const p=JSON.parse(localStorage.getItem(key)||'null');
    if(p){ if(p.dock) el.dataset.dock=p.dock; if(p.min) el.dataset.min=p.min; _npUpdateMin(el);
      if(p.dock&&p.dock!=='free'){ place(p.x||M,p.y||M); requestAnimationFrame(reflow); }
      else if(p.x!=null) place(p.x,p.y); } }catch(_){}

  let sx,sy,ox,oy,drag=false;
  el.style.cursor='grab'; el.style.touchAction='none';
  el.addEventListener('pointerdown',e=>{
    if(e.target.closest('button, input, a')) return;   // let the controls work
    const r=el.getBoundingClientRect(); el.classList.add('dragging'); place(r.left,r.top);
    drag=true; ox=r.left; oy=r.top; sx=e.clientX; sy=e.clientY;
    el.setPointerCapture(e.pointerId); el.style.cursor='grabbing'; e.preventDefault();
  });
  el.addEventListener('pointermove',e=>{ if(!drag) return;
    const w=el.offsetWidth,h=el.offsetHeight;
    let x=ox+(e.clientX-sx), y=oy+(e.clientY-sy);
    place(Math.max(M,Math.min(innerWidth-w-M,x)), Math.max(M,Math.min(innerHeight-h-M,y))); });
  const end=()=>{ if(!drag) return; drag=false; el.style.cursor='grab';
    const r=el.getBoundingClientRect();               // decide a dock from where it landed
    let dock='free';
    if(r.left<=SNAP) dock='left'; else if(innerWidth-r.right<=SNAP) dock='right';
    else if(r.top<=SNAP) dock='top'; else if(innerHeight-r.bottom<=SNAP) dock='bottom';
    el.dataset.dock=dock;
    el.classList.remove('dragging');                  // re-enable the morph/snap animation
    requestAnimationFrame(reflow); save(); };
  el.addEventListener('pointerup',end); el.addEventListener('pointercancel',end);
  addEventListener('resize',()=>{ if(el.style.left) reflow(); });
}
(function(){ const go=()=>makeDraggable($('nowcard'),'npPosV2');
  if(document.readyState==='loading') addEventListener('DOMContentLoaded',go); else go(); })();

/* ---------- boot ---------- */
// preview mode: open /v2#preview to see the orb with no device, or /v2#state=speaking
// (idle·listening·thinking·speaking·connecting·success·error·disconnecting) to preview an emotion.
function applyPreview(){
  const q=(location.search||'')+(location.hash||'');
  if(!/preview|state=|[?&]s=/.test(q)) return false;
  PREVIEW=true;
  $('picker').classList.add('hidden'); document.body.classList.add('ready');
  const m=/(?:state=|[?&]s=)([a-z]+)/.exec(q); if(m) setState(m[1]);
  const L=/[?&]lvl=([0-9.]+)/.exec(q);        // pin a fake audio level to preview reactivity
  if(L){ const val=parseFloat(L[1]); setInterval(()=>{ lvlTarget=val; lvlEventAt=performance.now(); },60); }
  // ?you=…&say=… — preview the live subtitle (your line, then Aria's reply crossfading in)
  const youp=/[?&]you=([^&]+)/.exec(q); if(youp) flashSpeech(decodeURIComponent(youp[1].replace(/\+/g,' ')),'you');
  const say=/[?&]say=([^&]+)/.exec(q);  if(say)  flashSpeech(decodeURIComponent(say[1].replace(/\+/g,' ')),'aria');
  if(/[?&#]np\b/.test(q)){                     // ?np — preview the card; &dock=left|right|top|bottom, &min=1
    applyNowPlaying({track:'Amr Diab - Al Leila', title:'Al Leila', artist:'Amr Diab',
                     art:false, shuffle:true, paused:false, repeat:true, queue:['Song Two','Song Three']});
    applyNowProgress({pos:37, total:100});
    const d=/[?&]dock=([a-z]+)/.exec(q); const card=$('nowcard');
    if(d){ card.dataset.dock=d[1]; card.style.transform='none';
      if(d[1]==='left') card.style.cssText+=';left:8px;top:80px;right:auto;bottom:auto';
      if(d[1]==='right'){ card.style.cssText+=';right:8px;left:auto;top:80px;bottom:auto'; requestAnimationFrame(()=>card._npReflow&&card._npReflow()); }
      if(d[1]==='top') card.style.cssText+=';top:8px;left:50%';
      if(d[1]==='bottom'){ card.style.cssText+=';bottom:8px;top:auto;left:50%'; } }
    if(/[?&]min=1/.test(q)){ card.dataset.min='1'; _npUpdateMin(card); }
    if(/[?&]lib/.test(q)) toggleLib(true);
  }
  poke(); sizeAll(); return true;
}
setState('idle');
initViz();
connectWS();
(async function boot(){
  if(applyPreview()) return;
  await loadDevices();
  const auto = selected && selected.kind==='wifi' && selected.online;
  if(auto) startSession(); else showPicker();
})();
window.addEventListener('hashchange',applyPreview);
poke();

/* ============================================================
   Counter  ·  application logic
   Local-first: runs entirely on embedded SEED + localStorage.
   When window.CONFIG.gateway is set, syncs to a Google Sheet
   via the Apps Script gateway (read GET / write POST text/plain).
   ============================================================ */
'use strict';

const CFG = Object.assign({ gateway: '', token: '', pollMs: 0 }, window.CONFIG || {});
// Brokerage OS: the portal (serve/broker_portal.py) injects window.BROKER into a partner broker's
// desk. Then every local copy is namespaced per company (never SCD's 'fwd_gpu_desk' / 'scd-desk'),
// SCD's reference seed is never loaded and the SCD-only tabs are hidden (see brokeros.js).
const BROKER = window.BROKER || null;
// Local-only guard. When a member desk runs in browser storage mode, the only network calls the
// app may make are reading the floor, prices and the app's own static files, and posting or
// withdrawing an order the member chose to share. Every other request is refused here, before it
// leaves the browser, so no CRM row, contact, deal or note can reach any server by accident.
if(BROKER && BROKER.storage==='browser' && !window.__bosGuard){
  window.__bosGuard = true;
  const realFetch = window.fetch.bind(window);
  const READ = /^\/(api\/(floor|exchange|pricing|health)|assets\/market_(metrics\.json|history\.jsonl)|seed\.json)$/;
  const WRITE = /^\/api\/(floor|exchange)\/order$/;
  window.fetch = function(input, init){
    let u; try{ u = new URL(typeof input==='string' ? input : input.url, location.href); }catch(e){ u = null; }
    const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
    const ok = u && u.origin===location.origin && (
      (method==='GET' && !u.search && READ.test(u.pathname)) || (method==='POST' && WRITE.test(u.pathname)));
    if(!ok){
      console.info('[bos] blocked, stays on this device:', method, u ? u.pathname : String(input));
      return Promise.resolve(new Response(JSON.stringify({ok:false, error:'This desk is local only. Nothing was sent.'}),
        {status:451, headers:{'Content-Type':'application/json'}}));
    }
    return realFetch(input, init);
  };
  if(navigator.sendBeacon) navigator.sendBeacon = function(){ return false; };
}
// Reference seed is no longer inlined into the 2.7 MB shell — it lives in seed.json
// and is fetched + parsed lazily (see ensureSeed), only on a cold start or a
// SEED_VERSION bump. Warm launches skip it entirely, so Chrome starts far faster.
let SEED = window.SEED || {};
let seedLoaded = !!window.SEED;        // true only if a legacy inline SEED was present
async function ensureSeed(){
  if(BROKER){ seedLoaded = true; SEED = {}; return SEED; }
  if(seedLoaded) return SEED;
  try{ const r = await fetch('seed.json', {cache:'force-cache'}); if(r.ok) SEED = await r.json(); }
  catch(e){ /* server offline → degrade to empty seed; state still loads from server/localStorage */ }
  seedLoaded = true; return SEED;
}
const LS = BROKER ? 'bos_'+BROKER.tenant : 'fwd_gpu_desk';                                   // STABLE key — never version-bump again (that stranded data before)
const LEGACY_LS = BROKER ? [] : ['fwd_gpu_desk_v3','fwd_gpu_desk_v2','fwd_gpu_desk_v1'];  // recover anything saved under old keys
const STATE_URL = 'api/state';                              // server-side persistence (serve.py); survives browser wipes
// Brokerage OS members on the hosted portal: the desk lives only in this browser (IndexedDB).
// Nothing in DATA is ever sent to a server; only orders a member chooses to share go to the floor.
const LOCAL_ONLY = !!(BROKER && BROKER.storage==='browser');
// Bump when NEW seed rows must reach existing installs. Seed rows with ids not
// already present get merged in exactly once per version (so manual deletes stick).
const SEED_VERSION = '2026-07-17c';
const COLLECTIONS = ['orders','deals','offers','contacts','companies','activity','tasks','board','board_inbound',
                     'newsletters','market_index','market_history','list_prices','term_quotes','economics','invoices','brokers','accounts'];

const STAGE_PILL = { 'Qualification':'qual','Supply Match':'match','Terms Alignment':'terms',
                     'Negotiation':'nego','Closed Won':'won','Closed Lost':'lost' };
const OPEN_STAGES = ['Qualification','Supply Match','Terms Alignment','Negotiation'];
const HOURS_PER_MONTH = 730;
// Canonical SKU list for the order/deal SKU combobox — Hopper generation and
// up, plus RTX PRO (Blackwell). No Tesla/Ada/Ampere/consumer cards. Rendered as
// a datalist: pick from the list OR type a custom SKU (nothing is locked out).
const SKUS = ['H100','H200','B200','B300','GB300 NVL72','RTX PRO 6000'];
// Committed term buckets (no on-demand). {v} is stored (numeric, drives the
// economics math); {l} is the label shown. Month-to-month stores as 1 month.
const TERMS = [{v:1,l:'Month-to-month'},{v:3,l:'3 months'},{v:6,l:'6 months'},
  {v:12,l:'12 months'},{v:24,l:'24 months'},{v:36,l:'36 months'},{v:48,l:'48 months'},{v:60,l:'60 months'}];
// Term choices for a pricing option (label = what the desk types on a quote).
// TERM_MONTHS maps each back to a month count so the legacy term_months field,
// the match engine and the economics math keep working off the primary option.
const PRICE_TERMS = ['m2m','3m','6m','12m','24m','36m','48m','60m','other'];
const TERM_MONTHS = {m2m:1,'3m':3,'6m':6,'12m':12,'24m':24,'36m':36,'48m':48,'60m':60,'other':''};

let DATA = {};          // {collection: [rows]}
let syncState = 'local';

/* ---------- storage (server-first, localStorage fallback, no data loss) ----------
   Load order:  server /api/state  →  localStorage (current + legacy keys, unioned)
                →  embedded SEED. New SEED rows merge in once per SEED_VERSION.
   Every change writes localStorage immediately AND pushes to the server (debounced),
   which snapshots a timestamped backup on each save.                              */
let saveTimer = null, lastPushOk = false;
let REV = 0;              // server revision we loaded; sent back as _baseRev on save
let PENDING_OPS = [];     // mutations since last accepted push, replayed on conflict

// Session guard. The service worker paints the cached shell without asking the
// server, so a lapsed login (the gateway's session cookie lasts 7 days) used to
// leave a desk that looked alive while every save came back 401 "auth required".
// The first API call the gateway rejects now sends the tab to the sign-in page;
// if you are mid-edit it shows a sticky notice instead of yanking the page away.
const netFetch = window.fetch.bind(window);
let signedOut = false;
window.fetch = async function(input, init){
  const r = await netFetch(input, init);
  if(r.status===401 && !signedOut){
    try{
      const u = new URL((input && input.url) || input, location.href);
      if(u.origin===location.origin && u.pathname.startsWith('/api/')){
        const j = await r.clone().json().catch(()=>null);
        if(j && j.error==='auth required') onSignedOut();
      }
    }catch(e){}
  }
  return r;
};
function onSignedOut(){
  signedOut = true;
  const a = document.activeElement;
  const typing = a && (a.isContentEditable || a.tagName==='TEXTAREA' || a.tagName==='SELECT'
    || (a.tagName==='INPUT' && !/^(checkbox|radio|button|submit)$/.test(a.type)));
  const LOGIN = BROKER ? '/b/login' : '/login';
  if(!typing && !PENDING_OPS.length){ location.assign(LOGIN); return; }
  const t = document.createElement('div'); t.className = 'toast err'; t.style.cursor = 'pointer';
  t.textContent = 'Signed out — session expired. Nothing is saving. Click to sign in again.';
  t.addEventListener('click', ()=>location.assign(LOGIN));
  document.getElementById('toasts').appendChild(t);
  setSync('err', 'signed out');
}

// Local snapshot of DATA in IndexedDB: the state is ~4 MB, past localStorage's quota,
// so the localStorage copy silently stopped saving. The snapshot paints the desk
// instantly on boot while /api/state revalidates, and is the offline fallback.
const IDB = (()=>{
  let dbp = null;
  const open = ()=> dbp || (dbp = new Promise((res,rej)=>{
    const rq = indexedDB.open(BROKER ? 'bos-'+BROKER.tenant : 'scd-desk', 1);
    rq.onupgradeneeded = ()=> rq.result.createObjectStore('kv');
    rq.onsuccess = ()=> res(rq.result); rq.onerror = ()=> rej(rq.error);
  }));
  const tx = (mode, fn)=> open().then(db=>new Promise((res,rej)=>{
    const t = db.transaction('kv', mode), st = t.objectStore('kv'), rq = fn(st);
    t.oncomplete = ()=> res(rq && rq.result); t.onerror = t.onabort = ()=> rej(t.error);
  }));
  return { get: k=>tx('readonly', st=>st.get(k)).catch(()=>null),
           set: (k,v)=>tx('readwrite', st=>st.put(v,k)).catch(()=>null) };
})();
let snapTimer = null;
// Resolves once the server state has loaded. Saves wait for it, so an edit made on the
// instant-paint snapshot is replayed onto the server state (loadState) rather than raced.
let bootDone; const BOOT = new Promise(r=>bootDone=r);
function saveSnapshot(){ clearTimeout(snapTimer); snapTimer = setTimeout(()=>IDB.set('state', Object.assign({}, DATA, {_rev: REV})), 800); }

function readLS(key){ try{ return JSON.parse(localStorage.getItem(key) || 'null'); }catch(e){ return null; } }
function anyRows(o){ return !!o && COLLECTIONS.some(c=>Array.isArray(o[c]) && o[c].length); }

// Union every local key (current + legacy) so orders saved under an old key and
// contacts under a newer one are BOTH recovered. Newest key wins on duplicate id.
function gatherLocal(){
  const acc = {}, seen = {};
  COLLECTIONS.forEach(c=>{ acc[c]=[]; seen[c]=new Set(); });
  [LS, ...LEGACY_LS].forEach(k=>{
    const d = readLS(k); if(!d) return;
    COLLECTIONS.forEach(c=>{ if(Array.isArray(d[c])) d[c].forEach(r=>{
      if(r && r.id && !seen[c].has(r.id)){ seen[c].add(r.id); acc[c].push(r); }
    }); });
  });
  return acc;
}

// Append SEED rows whose id isn't already present (adds new reference data
// without clobbering user edits or resurrecting deleted rows — gated by version).
function applySeed(base){
  COLLECTIONS.forEach(c=>{
    const rows = Array.isArray(base[c]) ? base[c] : [];
    const ids = new Set(rows.map(r=>r.id));
    (SEED[c]||[]).forEach(r=>{ if(!ids.has(r.id)) rows.push({...r}); });
    base[c] = rows;
  });
  return base;
}

async function fetchServer(){
  if(LOCAL_ONLY) return null;
  // no-cache = revalidate with the server's ETag: an unchanged state is a tiny 304
  try{ const r = await fetch(STATE_URL, {cache:'no-cache'}); if(!r.ok) return null; return await r.json(); }
  catch(e){ return null; }
}

// Record a mutation so it can be replayed if another tab/device saved first.
// Unsaved edits survive a reload. PENDING_OPS lived only in memory, and a save uploads the
// whole state (~5.5 MB: 30 s to several minutes on a slow link). A refresh inside that
// window cancelled the upload and the edit was gone, because the server's state wins on
// boot (4 Dec 2026). Each op is now mirrored to IndexedDB until a push that carried it is
// accepted, and loadState replays what is left.
const OPS_MAX_AGE = 12*3600*1000;
let opsChain = Promise.resolve();
const opKey = o => o.collection+'|'+(o.type==='delete' ? o.id : (o.row && o.row.id));
function opsStored(list){ const cut = Date.now()-OPS_MAX_AGE; return (Array.isArray(list)?list:[]).filter(o=>o && o._k && o._t>cut); }
function opsStore(fn){
  opsChain = opsChain.then(async()=>{ await IDB.set('ops', fn(opsStored(await IDB.get('ops')))); }).catch(()=>{});
  return opsChain;
}
function opsForget(ops){
  if(LOCAL_ONLY || !ops.length) return;
  const ks = new Set(ops.map(o=>o._k)); opsStore(cur=>cur.filter(o=>!ks.has(o._k)));
}
function recordOp(op){
  op._k = Date.now().toString(36)+Math.random().toString(36).slice(2,8); op._t = Date.now();
  PENDING_OPS.push(op); if(PENDING_OPS.length>200) PENDING_OPS.shift();
  if(LOCAL_ONLY) return;                                  // browser-only desks keep the whole state in IndexedDB already
  let copy; try{ copy = JSON.parse(JSON.stringify(op)); }catch(e){ return; }
  // the newest op for a record replaces an older stored one (an upsert carries the whole row)
  opsStore(cur=>cur.filter(o=>opKey(o)!==opKey(copy)).concat([copy]).slice(-200));
}
function replayOps(base, ops){
  ops.forEach(op=>{
    const rows = Array.isArray(base[op.collection]) ? base[op.collection] : (base[op.collection]=[]);
    if(op.type==='delete'){ base[op.collection] = rows.filter(r=>r.id!==op.id); return; }
    const i = rows.findIndex(r=>r.id===op.row.id);
    // merge, don't replace: fields another session added (e.g. category) survive a stale replay
    if(i>=0) rows[i] = Object.assign({}, rows[i], op.row); else rows.unshift(op.row);
  });
  return base;
}

// Push with optimistic concurrency: server rejects a stale _baseRev with 409 +
// its current state; we then replay our pending ops onto that and retry.
// This is what makes a forgotten stale tab harmless instead of destructive.
// One push in flight at a time; pushes requested meanwhile collapse into one follow-up
// (DATA is sent whole, so the follow-up carries every change).
let pushing = null, pushAgain = false;
function pushServer(){
  if(pushing){ pushAgain = true; return pushing; }
  pushing = (async()=>{ await BOOT; let ok;
    do { pushAgain = false; ok = await pushOnce(0); } while(pushAgain);
    pushing = null; return ok; })();
  return pushing;
}
async function pushOnce(attempt){
  if(LOCAL_ONLY){ PENDING_OPS = []; lastPushOk = true; return true; }   // saveSnapshot already wrote IndexedDB
  // Only the ops this upload carries are settled by it. An edit made while the upload is
  // still running stays pending for the follow-up push (and for a 409 replay).
  const sent = PENDING_OPS.slice();
  try{
    // Supply/Demand are sync-owned mirrors — never push them back, or a tab with
    // an older copy would clobber a fresh gdrive sync. serve.py preserves them.
    const out = Object.assign({}, DATA, {_baseRev: REV});
    delete out.supply; delete out.demand; delete out._supplySync; delete out._demandSync;
    const body = JSON.stringify(out);
    const r = await fetch(STATE_URL, {method:'POST',
      headers:{'Content-Type':'text/plain;charset=utf-8'}, body});
    if(r.status===409 && (attempt||0)<3){
      const resp = await r.json().catch(()=>null);
      if(resp && resp.state){
        DATA = replayOps(resp.state, PENDING_OPS);
        REV = resp.state._rev || 0;
        saveSnapshot();
        renderAll();
        toast('Merged newer data from another session','ok');
        return pushOnce((attempt||0)+1);
      }
    }
    if(r.ok){
      const resp = await r.json().catch(()=>null);
      if(resp && resp.rev!=null) REV = resp.rev;
      PENDING_OPS = PENDING_OPS.filter(o=>!sent.includes(o));
      if(!PENDING_OPS.length) JOURNALLED.forEach(c=>(DATA[c]||[]).forEach(r=>{ delete r._why; }));   // reasons were journalled server-side
      opsForget(sent);
    }
    lastPushOk = r.ok; return r.ok;
  }catch(e){ lastPushOk = false; return false; }
}

async function loadState(){
  const server = await fetchServer();
  const fromServer = anyRows(server);
  // server wins if it has data; offline, the IndexedDB snapshot (current) beats the
  // localStorage keys (frozen since the state outgrew the localStorage quota)
  let base = server;
  if(!fromServer){ const snap = await IDB.get('state'); base = (anyRows(snap) || (LOCAL_ONLY && snap && snap._rev!=null)) ? snap : gatherLocal(); }
  base = base || {};
  REV = base._rev || 0;
  let changed = !fromServer;              // only push on boot if boot itself changed the state
  const localSnap = readLS(LS) || {};
  // Decide up front whether the reference seed is actually needed this boot — only
  // on a cold start (version bump, missing collection, or no supply/demand yet).
  // On a warm start this is false, so ensureSeed never fetches/parses seed.json.
  const needSeed = (base._seedApplied !== SEED_VERSION)
    || COLLECTIONS.some(c=>!Array.isArray(base[c]))
    || !((server && Array.isArray(server.supply)) || Array.isArray(localSnap.supply))
    || !((server && Array.isArray(server.demand)) || Array.isArray(localSnap.demand));
  if(needSeed) await ensureSeed();
  if(base._seedApplied !== SEED_VERSION){ base = applySeed(base); base._seedApplied = SEED_VERSION; changed = true; }
  COLLECTIONS.forEach(c=>{ if(!Array.isArray(base[c])){ base[c] = (SEED[c]||[]).map(r=>({...r})); changed = true; } });
  DATA = base;
  if(!DATA.activity) DATA.activity = [];
  // Supply/Demand are read-only mirrors of the gdrive master sheets, kept out of
  // the seed-merge/replay machinery so a dropped sheet row never resurrects.
  // Server is authoritative (the sync script writes it there); fall back to the
  // last local copy, then to the embedded seed snapshot.
  ['supply','demand'].forEach(c=>{
    DATA[c] = (server && Array.isArray(server[c]) ? server[c]
             : Array.isArray(localSnap[c]) ? localSnap[c]
             : (SEED[c]||[]).map(r=>({...r})));
  });
  ['_supplySync','_demandSync'].forEach(k=>{
    if(server && server[k]) DATA[k] = server[k]; else if(localSnap[k]) DATA[k] = localSnap[k];
  });
  // Edits made on the instant-paint snapshot before the server answered: replay them
  // onto the server's state (same merge as a 409) so they are not lost.
  // Edits a previous page load recorded but never got onto the server (reload or closed
  // tab while the save was still uploading): pick them up from IndexedDB, oldest first.
  let restored = 0;
  if(!LOCAL_ONLY){
    const have = new Set(PENDING_OPS.map(o=>o._k));
    const left = opsStored(await IDB.get('ops')).filter(o=>!have.has(o._k));
    if(left.length){ PENDING_OPS = left.concat(PENDING_OPS); restored = left.length; }
  }
  if(PENDING_OPS.length){ DATA = replayOps(DATA, PENDING_OPS); changed = true; }
  if(changed){ persist(); }                             // seed the server with the reconciled state
  else { (DATA.deals||[]).forEach(d=>{ if(d) d.dealname = dealName(d); }); saveSnapshot(); lastPushOk = !!server; }
  if(LOCAL_ONLY){ setSync('online','saved on this device'); return; }
  if(restored) toast(restored===1 ? 'Restored 1 unsaved edit from before the reload. Saving it now.' : 'Restored '+restored+' unsaved edits from before the reload. Saving them now.', 'ok');
  if(changed && server){ setSync('local','saving…'); return; }
  setSync(lastPushOk||(!changed&&server)?'online':'local', lastPushOk||(!changed&&server)?'saved':'local (server offline)');
}

function persist(){
  // Stored deal names always follow the one convention (see dealName), whoever wrote the row.
  (DATA.deals||[]).forEach(d=>{ if(d) d.dealname = dealName(d); });
  saveSnapshot();
  // Say so while a change is not on the server yet: the dot used to keep reading "saved"
  // for the whole upload, which is what made a refresh look safe.
  UNSAVED = true; saveQueued = true;
  if(!LOCAL_ONLY && !signedOut) setSync('local','saving…');
  clearTimeout(saveTimer);
  saveTimer = setTimeout(()=>{ saveQueued = false; pushNow(); }, 500);
}
let UNSAVED = false, saveQueued = false, retryN = 0, retryTimer = null;
function pushNow(){
  clearTimeout(retryTimer);
  pushServer().then(ok=>{
    if(LOCAL_ONLY){ UNSAVED = false; return setSync('online','saved on this device'); }
    if(ok){ retryN = 0; UNSAVED = saveQueued; if(!saveQueued) setSync('online','saved'); return; }
    if(signedOut) return;
    // A failed save used to sit until the next edit. Try again on its own, a few times.
    if(retryN < 6){
      setSync('local','not saved yet, retrying…');
      retryTimer = setTimeout(pushNow, [5,15,30,60,120,300][retryN++]*1000);
    } else setSync('err','not saved (server unreachable)');
  });
}
window.addEventListener('online', ()=>{ if(UNSAVED && !saveQueued && !pushing){ retryN = 0; pushNow(); } });
// Leaving while a change is still uploading: the browser asks first.
window.addEventListener('beforeunload', e=>{ if(UNSAVED && !LOCAL_ONLY && !signedOut){ e.preventDefault(); e.returnValue=''; } });

/* ---------- gateway sync ---------- */
function setSync(state, msg){
  syncState = state;
  const dot = document.getElementById('syncDot'), txt = document.getElementById('syncTxt');
  dot.className = 'sync-dot ' + (state==='online'?'online':state==='err'?'err':'local');
  txt.textContent = msg || state;
}
async function apiGet(){
  if(!CFG.gateway) return null;
  const url = CFG.gateway + (CFG.gateway.includes('?')?'&':'?') + 'token=' + encodeURIComponent(CFG.token);
  const r = await fetch(url, { method:'GET' });
  if(!r.ok) throw new Error('GET '+r.status);
  return r.json();
}
async function apiPost(payload){
  if(!CFG.gateway) return { ok:false, offline:true };
  const r = await fetch(CFG.gateway, {
    method:'POST',
    headers:{ 'Content-Type':'text/plain;charset=utf-8' },   // no-preflight CORS trick
    body: JSON.stringify(Object.assign({ token: CFG.token }, payload))
  });
  if(!r.ok) throw new Error('POST '+r.status);
  return r.json();
}
async function pullFromSheet(){
  if(!CFG.gateway){ setSync('local','local only'); return; }
  try{
    setSync('local','syncing…');
    const remote = await apiGet();
    if(remote){
      COLLECTIONS.forEach(c=>{ if(Array.isArray(remote[c])) DATA[c] = remote[c]; });
      persist(); renderAll(); setSync('online','synced');
      toast('Synced from Sheet','ok');
    }
  }catch(e){ setSync('err','sync failed'); toast('Sync failed: '+e.message,'err'); }
}
// write a single record through the gateway (optimistic; falls back to local)
async function pushRecord(collection, row){
  row.version = (parseInt(row.version)||0) + 1;
  row.updated_at = nowISO();
  if(!CFG.gateway) return;
  try{
    const res = await apiPost({ action:'upsert', sheet:collection, row, baseVersion: row.version-1 });
    if(res && res.conflict){ toast('Conflict on '+row.id+' — pulling latest','err'); await pullFromSheet(); }
    else setSync('online','synced');
  }catch(e){ setSync('err','write queued (offline)'); }
}

/* ---------- helpers ---------- */
function nowISO(){ return new Date().toISOString(); }
function today(){ return nowISO().slice(0,10); }
function uid(pfx){ return pfx+'-'+Math.random().toString(36).slice(2,8).toUpperCase(); }
// ---- SKU codes — unique, human-readable stock-keeping unit per order --------
// Format: SIDE-MODEL-QTY-REGION[-TERM]-UID  (mirrors serve/sku.py exactly).
// `sku` stays the plain GPU model (the match engine keys on it); this code makes
// every demand/supply uniquely + legibly identifiable.
const REGION_CODE = {'':'XX',europe:'EU',eu:'EU',emea:'EU',us:'US',usa:'US',
  'united states':'US','north america':'US',apac:'APAC',asia:'APAC',
  'asia pacific':'APAC',global:'GLB',worldwide:'GLB',any:'GLB'};
function regionCode(r){ const k=(r||'').toLowerCase().replace('_region','').trim();
  const kk=k.replace(/[^a-z0-9]/g,''); return REGION_CODE[k] || (kk?kk.slice(0,3).toUpperCase():'XX'); }
function modelCode(sku){ return (sku||'GPU').toUpperCase().replace(/[^A-Z0-9]/g,'')||'GPU'; }
function shortHash(s){ let h=0; s=String(s||'');
  for(let i=0;i<s.length;i++){ h=(h*31 + s.charCodeAt(i))>>>0; }
  return h.toString(36).toUpperCase().padStart(4,'0').slice(-4); }
function skuCode(x){
  const side = x.side==='Offer'?'S':'D';
  const model= modelCode(x.sku);
  const qd = String(x.quantity||'').replace(/\D/g,'');
  const qty = qd?String(parseInt(qd,10)):'NA';
  const reg = regionCode(x.region);
  const td = String(x.term_months||'').replace(/\D/g,'');
  const term = td?td+'M':'';
  const uidTok = shortHash(x.id || (String(x.company||'')+model+qty));
  return [side,model,qty,reg,term,uidTok].filter(Boolean).join('-');
}
const num = v => { const n = parseFloat(v); return isFinite(n)?n:0; };
const f0 = n => (n||0).toLocaleString('en-US',{maximumFractionDigits:0});
const f2 = n => (n||0).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const money = n => n>=1e9?'$'+(n/1e9).toFixed(2)+'B' : n>=1e6?'$'+(n/1e6).toFixed(1)+'M' : n>=1e3?'$'+(n/1e3).toFixed(0)+'k' : '$'+f0(n);
const esc = s => (s==null?'':String(s)).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
// Only allow http(s) hrefs; anything else (javascript:, data:, …) → '#'. esc()
// alone does not neutralise a javascript: scheme, so wrap untrusted href values.
const safeHref = u => /^https?:\/\//i.test(String(u||'')) ? String(u) : '#';
const warmClass = w => ({HOT:'hot',WARM:'warm',COOL:'cool',DNE:'cool'}[(w||'').toUpperCase()]||'cool');
function toast(msg,kind){
  const t=document.createElement('div'); t.className='toast '+(kind||''); t.textContent=msg;
  document.getElementById('toasts').appendChild(t); setTimeout(()=>t.remove(),3200);
}
// annualized GPU-hours for a term
const gpuHours = (qty,months) => num(qty) * HOURS_PER_MONTH * (num(months)||1);
// Deal fee basis: '$/GPU-hr' (default, margin_per_gpuhr) or '% of TCV' (fee_pct_tcv, e.g. a 3% referral fee).
const FEE_BASES = ['$/GPU-hr','% of TCV'];
// Dashboard scope: Compute Transacted = TCV of all Closed Won deals, with their count on the line below;
// Pipeline Value = TCV of Terms Alignment + Negotiation deals (TCV mandatory in both);
// Exp. Commission = sum of the entered Total margin of Terms Alignment + Negotiation deals (no formula, no weighting).
const PIPELINE_STAGES = ['Terms Alignment','Negotiation'];
const COMMISSION_STAGES = ['Terms Alignment','Negotiation'];
// TCV as typed, guesses welcome: "17920000", "$17.9M", "500k", "1,2M".
function amountNum(v){
  const m = String(v??'').replace(/[$\s]/g,'').replace(/,(?=\d{3}(?:\D|$))/g,'').replace(',','.')
    .match(/^(?:≈|~)?(-?\d+(?:\.\d+)?)([kmb])?$/i);
  return m ? parseFloat(m[1]) * ({k:1e3,m:1e6,b:1e9}[(m[2]||'').toLowerCase()]||1) : 0;
}
const needsTCV = d => PIPELINE_STAGES.includes(d.stage) && !(tcvOf(d)>0);
const isPctFee = d => d.fee_basis==='% of TCV';
const priceNum = v => num(/^\s*\d+,\d{1,2}\s*$/.test(String(v??'')) ? String(v).replace(',','.') : v);  // "4,5" → 4.5
// TCV per deal type, from that type's own inputs (saved into `amount` on save):
//   GPUaaS     $/GPU-hr × GPUs × 730 h × term months
//   Hardware   price per server × servers (nodes)
//   CoLocation monthly charge (MRC, or kW × $/kW) over the term with yearly escalation + one-time NRC
//   Other      typed directly into TCV
// Returns {tcv, formula, need}: tcv 0 + `need` lists the missing inputs.
const tcvUsd = n => '$'+f0(Math.round(n));
function tcvCalc(d){
  const t = d.deal_type||'', m = num(d.term_months);
  if(t==='GPUaaS'){
    const p = priceNum(d.gpu_hr_price), q = num(d.quantity);
    const need = [!(p>0)&&'price $/GPU-hr', !(q>0)&&'GPUs', !(m>0)&&'term'].filter(Boolean);
    return need.length ? {tcv:0, need} : {tcv:p*q*HOURS_PER_MONTH*m, formula:`$${f2(p)}/GPU-hr × ${f0(q)} GPUs × 730 h × ${f0(m)} mo`};
  }
  if(t==='Hardware'){
    const sp = amountNum(d.server_price), n = num(d.nodes);
    const need = [!(sp>0)&&'price per server', !(n>0)&&'nodes / servers'].filter(Boolean);
    return need.length ? {tcv:0, need} : {tcv:sp*n, formula:`${f0(n)} servers × ${tcvUsd(sp)}`};
  }
  if(t==='CoLocation'){
    const kw = num(d.colo_kw), rate = amountNum(d.colo_rate_kw);
    const mrc = amountNum(d.colo_mrc) || kw*rate, nrc = amountNum(d.colo_nrc), e = num(d.colo_escalation)/100;
    const need = [!(mrc>0)&&'MRC or kW × $/kW', !(m>0)&&'term'].filter(Boolean);
    if(need.length) return {tcv:0, need};
    let rec = 0; for(let i=0;i<m;i++) rec += mrc*Math.pow(1+e, Math.floor(i/12));
    const base = amountNum(d.colo_mrc) ? `MRC ${tcvUsd(mrc)}` : `${f0(kw)} kW × ${tcvUsd(rate)}/kW = MRC ${tcvUsd(mrc)}`;
    return {tcv:rec+nrc, formula:`${base} × ${f0(m)} mo${e?` (+${f2(e*100)}%/yr)`:''}${nrc?` + NRC ${tcvUsd(nrc)}`:''}`};
  }
  return {tcv:0, need:[], manual:true};
}
// The deal's TCV: calculated from its type inputs, else the TCV typed in.
const tcvOf = d => tcvCalc(d).tcv || amountNum(d.amount);
// For fee math only: also falls back to an estimate from legacy bid/ask $/GPU-hr.
function dealTCV(d){
  const t = tcvOf(d); if(t>0) return t;
  const p = priceNum(d.demand_price) || priceNum(d.supply_price);
  return p>0 && num(d.quantity)>0 && num(d.term_months)>0 ? p*gpuHours(d.quantity,d.term_months) : 0;
}
// SCD's fee on the whole deal from its fee basis (0 if none entered).
function dealFee(d){
  if(isPctFee(d)) return num(d.fee_pct_tcv)/100 * dealTCV(d);
  const fee = num(d.margin_per_gpuhr);
  return fee>0 ? fee*gpuHours(d.quantity,d.term_months) : 0;
}
// Margin shown on cards / table: the entered total, else the %-of-TCV fee.
const dealMargin = d => num(d.total_margin) || (isPctFee(d) ? dealFee(d) : 0);
// Commission for the dashboard: exactly the Total margin entered on the deal.
const dealCommission = d => num(d.total_margin);

/* ---------- stats ---------- */
/* Expected / Received Revenue tiles: totals of the "Earnings 2026" block on the Income tab of
   the Personal Finance Master sheet, written to assets/earnings.json by scripts/earnings_sync.py
   (cron). Amounts and sub-labels come from the sheet; reloaded every 5 minutes, and when the
   window comes back to the front. Until the first load succeeds (desk opened while the box was
   unreachable, so it rendered from the local copy) it retries every 15 seconds. */
let EARN = null, EARN_RETRY = null;
const usd0 = n => '$'+f0(n);
const earn = k => (EARN && EARN[k] && num(EARN[k].amount)) || 0;
async function loadEarnings(){
  clearTimeout(EARN_RETRY);
  try{
    const r = await fetch('assets/earnings.json',{cache:'no-store'});
    if(!r.ok) throw new Error('HTTP '+r.status);
    const j = await r.json();
    if(JSON.stringify(j)!==JSON.stringify(EARN)){ EARN = j; if(document.getElementById('statsBar') && DATA && DATA.orders) renderStats(); }
  }catch(e){ if(!EARN) EARN_RETRY = setTimeout(loadEarnings, 15000); /* else keep the last loaded values */ }
}
loadEarnings(); setInterval(loadEarnings, 5*60*1000);
document.addEventListener('visibilitychange', ()=>{ if(!document.hidden) loadEarnings(); });
function renderStats(){
  const o = bookOrders(), d = DATA.deals;
  const won = d.filter(x=>x.stage==='Closed Won');
  const transacted = won.reduce((s,x)=>s+tcvOf(x),0);
  const wonNoTCV = won.filter(x=>!(tcvOf(x)>0)).length;
  const pipeline = d.filter(x=>PIPELINE_STAGES.includes(x.stage)).reduce((s,x)=>s+tcvOf(x),0);
  const noTCV = d.filter(needsTCV).length;
  const commBy = Object.fromEntries(COMMISSION_STAGES.map(st=>[st,
    d.filter(x=>x.stage===st).reduce((s,x)=>s + dealCommission(x),0)]));
  const expComm = Object.values(commBy).reduce((s,v)=>s+v,0);
  const commSub = `Terms ${money(commBy['Terms Alignment'])} · Negotiation ${money(commBy['Negotiation'])}`;
  const stats = [
    ['money','Expected Revenue',EARN?usd0(earn('total')||earn('received')+earn('expected')):'—',EARN?`${usd0(earn('expected'))} pending`:'Earnings sheet not loaded'],
    ['money','Received Revenue',EARN?usd0(earn('received')):'—',EARN&&EARN.total?`of ${usd0(earn('total'))} ${esc(EARN.total.label)}`:'Earnings sheet not loaded'],
    ['money','Compute Transacted',money(transacted),`${won.length} deal${won.length===1?'':'s'} won`+(wonNoTCV?` · ⚠ ${wonNoTCV} without TCV`:'')],
    ['money','Pipeline Value',money(pipeline),noTCV?`⚠ ${noTCV} deal${noTCV>1?'s':''} without TCV`:'Terms + Negotiation TCV'],
    ['money','Exp. Commission',money(expComm),commSub],
  ];
  if(BROKER) for(let k=stats.length-1;k>=0;k--) if(/Expected Revenue|Received Revenue/.test(stats[k][1])) stats.splice(k,1);   // SCD's earnings sheet
  const onBook = (document.querySelector('.pane.active')||{}).id==='pane-book';
  const tiles = onBook ? shapeTiles() : stats;            // Order Book tab: the five most crowded order shapes instead
  if(onBook && !tiles.length) tiles.push(['','Order shapes','—','No open order with GPU, nodes and RFS yet','']);
  document.getElementById('statsBar').innerHTML = tiles.map(([cls,l,v,s,t])=>
    `<div class="stat ${cls}"${t?` title="${esc(t)}"`:''}><div class="stat-label">${l}</div><div class="stat-val">${v}</div><div class="stat-sub">${s}</div></div>`).join('');
  // tab counts
  const set=(id,n)=>{const e=document.getElementById(id);if(e)e.textContent=n;};
  set('c-book',o.length+(indicativeOrders().length?' · '+indicativeOrders().length+' indicative':'')); set('c-deals',d.length); set('c-offers',(DATA.offers||[]).length); set('c-contacts',DATA.contacts.length); set('c-finance',DATA.contacts.filter(isFinance).length); set('c-deskaas',DATA.contacts.filter(isDeskaas).length);
  set('c-brokers',(DATA.brokers||[]).length);
  set('c-supplier',workingAccounts('supplier').length); set('c-customer',workingAccounts('customer').length);
  set('c-deskaas',DATA.contacts.filter(isDeskaas).length);
  set('c-matches',computeMatches().length); set('c-board-mgr',CAP.cat?(CAP.cat.clusters||[]).length:'');
  set('c-market',DATA.market_index.length);
  set('c-supply',(DATA.supply||[]).length); set('c-demand',(DATA.demand||[]).length);
}

/* ---------- filters state ---------- */
const FILT = { book:'', bookStatus:'', bookDeal:'', bookSide:'', bookSku:'', bookRegion:'', deals:'', dealsType:'', offers:'', offersStatus:'', contacts:'', contactTier:'primary', finance:'', financeType:'all', deskaas:'', brokers:'', supplier:'', customer:'', supply:'', supplyTier:'', demand:'' };
// Re-rendering a pane replaces its filter <input>, stealing focus after each
// keystroke. Restore focus + caret to the freshly-rendered input so typing flows.
function refocus(id, pos){
  const el = document.getElementById(id);
  if(!el) return;
  el.focus();
  if(pos!=null){ try{ el.setSelectionRange(pos,pos); }catch(e){} }
}

/* ---------- Order Book ---------- */
// The book = orders with status Active. Active is set by the order book gate alone (scripts/order_book.py):
// every necessary item answered or waived, a known first quote, a confirmation in the last 14 days.
// Everything else that is open is Indicative: known, never matched, quoted or published. (Since 2026-12-10;
// the Intake view and the demand leads list are gone.)
const bookOrders = () => (DATA.orders||[]).filter(o=>o.status==='Active');
const indicativeOrders = () => (DATA.orders||[]).filter(o=>o.status==='Indicative');
const closedOrders = () => (DATA.orders||[]).filter(o=>o.status!=='Active' && o.status!=='Indicative');
// Order shapes (Order Book tab tiles, 2026-12-14): every open order (Active + Indicative, duplicates once)
// grouped by side · GPU family · node count · RFS quarter, ranked by how many different parties sit in it,
// with the other side of the same shape next to it ("9 parties want 32 nodes B300 in Q1 2027 · 5 offer it").
const SHAPE_FAM = [['GB300','GB300'],['GB200','GB200'],['B300','B300'],['B200','B200'],['H200','H200'],['H100','H100'],
  ['RUBIN','Vera Rubin'],['5090','RTX 5090'],['RTX PRO','RTX Pro'],['CEREBRAS','Cerebras'],['MI3','AMD MI3xx']];
const shapeFam = v => { const s=String(v||'').toUpperCase(); const f=SHAPE_FAM.find(([k])=>s.includes(k)); return f?f[1]:''; };
const SHAPE_MON = ['jan','feb','mar','apr','may','jun','jul','aug','sep','oct','nov','dec'];
function shapeQuarter(o){
  const t = [o.start_date,o.availability].filter(Boolean).join(' ').toLowerCase();
  if(!t.trim()) return '';
  const now = new Date(), Y = now.getFullYear(), M = now.getMonth()+1, Qn = Math.floor((M-1)/3)+1;
  let y, mo, m = t.match(/(20\d\d)-(\d\d)-\d\d/);
  if(m){ y=+m[1]; mo=+m[2]; }
  else if((m = t.match(/\bq([1-4])\b\s*(20\d\d)?/))){ const q=+m[1]; return `Q${q} ${m[2]||(q>=Qn?Y:Y+1)}`; }
  else if(/asap|immediate|\bnow\b|urgent|\brn\b|soon/.test(t)) return 'ASAP';
  else if((m = t.match(new RegExp('\\b('+SHAPE_MON.join('|')+')[a-z]*\\b\\s*(20\\d\\d)?')))){
    mo = SHAPE_MON.indexOf(m[1])+1; y = m[2] ? +m[2] : (mo>=M ? Y : Y+1); }
  else return '';
  if(y<Y || (y===Y && mo<M)) return 'ASAP';
  return `Q${Math.floor((mo-1)/3)+1} ${y}`;
}
const shapeParty = c => String(c||'').toLowerCase().replace(/\(.*?\)/g,'').replace(/[^a-z0-9]/g,'');
function orderShapes(){
  const g = new Map();
  for(const o of (DATA.orders||[])){
    if(!(o.status==='Active'||o.status==='Indicative') || o.dup_of) continue;
    const fam = shapeFam(o.sku), n = String(o.nodes??'').trim(), q = shapeQuarter(o);
    if(!fam || !/^\d+$/.test(n) || !q || !(o.side==='Bid'||o.side==='Offer')) continue;
    const key = [o.side,fam,n,q].join('|');
    if(!g.has(key)) g.set(key,{side:o.side,fam,nodes:+n,q,parties:new Map(),active:0});
    const s = g.get(key), p = shapeParty(o.company);
    if(!s.parties.has(p)) s.parties.set(p, String(o.company||'').replace(/\s*\(.*?\)\s*/g,' ').trim());
    if(o.status==='Active') s.active++;
  }
  const other = s => g.get([s.side==='Bid'?'Offer':'Bid',s.fam,s.nodes,s.q].join('|'));
  return [...g.values()].map(s=>({...s, n:s.parties.size, opp:(other(s)||{parties:new Map()}).parties.size}))
    .sort((a,b)=>b.n-a.n || b.opp-a.opp || b.nodes-a.nodes);
}
function shapeTiles(){
  return orderShapes().slice(0,5).map(s=>{
    const dem = s.side==='Bid';
    const sub = `${s.n} part${s.n===1?'y':'ies'}${s.active?` (${s.active} in book)`:''} · `+
      (s.opp ? `${s.opp} ${dem?'offer':'want'} it` : `no ${dem?'supply':'demand'} in this shape`);
    return [dem?'bid':'offer', `${dem?'Demand':'Supply'} · ${s.q}`, `${s.nodes} nodes ${esc(s.fam)}`, sub,
      [...s.parties.values()].join(', ')];
  });
}
const FRESH_DAYS = 14;    // order_book.FRESH_DAYS
const daysAgo = v => { if(!v) return null; const d=Math.floor((Date.now()-new Date(v).getTime())/86400000); return isFinite(d)?d:null; };
const shortDay = v => { const d=new Date(v); return isFinite(d)?d.toLocaleDateString('en-GB',{day:'numeric',month:'short'}):String(v||'').slice(0,10); };
// first quoted + last confirmed (direct = the party said so itself, indirect = someone else did, or a deal moved)
function confirmChips(x){
  const out=[]; const fq=x.first_quoted, ca=x.confirmed_at||x.quoted, how=x.confirmed_how||'';
  if(fq) out.push(`<span class="chip" title="First quoted ${esc(String(fq).replace('T',' ').slice(0,16))}${x.first_quoted_src?' · '+esc(x.first_quoted_src):''}">first quoted ${esc(shortDay(fq))}</span>`);
  const d=daysAgo(ca);
  if(d==null) out.push('<span class="chip" style="background:var(--sun);color:var(--sun-ink)">never confirmed</span>');
  else {
    const left=FRESH_DAYS-d, open=x.status==='Active'||x.status==='Indicative';
    const warn = open && left<=3;
    const tail = !open ? '' : x.status==='Active' ? (left<=3?` · leaves the book in ${Math.max(left,0)}d`:'') : (left<0?' · too old for the book':'');
    out.push(`<span class="chip" ${warn||(open&&left<0)?'style="background:var(--sun);color:var(--sun-ink)"':''} title="Last confirmed ${esc(String(ca).replace('T',' ').slice(0,16))}${x.confirmed_src?' · '+esc(x.confirmed_src):''}">confirmed ${d===0?'today':d+'d ago'}${how?' · '+esc(how):''}${tail}</span>`);
  }
  return out.join('');
}
// "Public" on an Order Book entry: with status Active it is on the Counter and (demand) in the Demand tab of
// every broker view and supplier sheet. Same rule as is_public() in the Counter server module; nothing else publishes.
const pubTick = x => x.public===true || x.public==='yes';
// Mirrors why_not_public() in serve/exchange.py: Active, the supply publish gate (supply only), confirmed within 30 days.
const SUPPLY_GATE = ['gate_agreement','gate_po','gate_dc','gate_signoff','gate_msa'];
const PUBLIC_MAX_AGE = 30;
const gateMissing = x => x.side==='Bid' ? 0 : SUPPLY_GATE.filter(k=>!(x[k]===true||x[k]==='yes')).length;
const pubWait = x => x.status!=='Active' ? 'waits for Active'
  : gateMissing(x) ? 'blocked: publish gate '+(5-gateMissing(x))+'/5'
  : (staleDays(x)==null || staleDays(x)>PUBLIC_MAX_AGE) ? 'paused: not confirmed in '+PUBLIC_MAX_AGE+'d' : '';
const pubLive = x => pubTick(x) && !pubWait(x);
const pubChip = x => !pubTick(x) ? '' : pubLive(x)
  ? '<span class="chip" style="background:#E3F1E7;color:#1F6B3A;font-weight:600" title="On the Counter and in the broker / supplier Demand tabs">Public</span>'
  : `<span class="chip" style="background:#F1F1EE;color:#6B6B66" title="Ticked Public but not shown outside. Needs: status Active, all five supply-gate boxes (supply only), and a quoted date within ${PUBLIC_MAX_AGE} days.">Public · ${pubWait(x)}</span>`;
/* ---------- change history: what changed, who changed it, and why ----------
   The server (serve/journal.py) keeps one entry per change on every order, deal, account, broker
   and task. A reason travels with the save as a transient `_why` on the row. */
const JOURNALLED = ['orders','deals','accounts','brokers','tasks','demand_leads'];
const WHY_KEYS = {orders:['status','side','price','public','nodes','quantity'],
  deals:['stage','customer','supplier','demand_price','supply_price','nodes'], brokers:['stage'], accounts:['stage'], tasks:[]};
function askWhy(what){
  try{ return (window.prompt('Why? '+what+'\n(kept in the item history; leave blank to skip)')||'').trim(); }catch(e){ return ''; }
}
function histEntryHTML(e){
  const ch = Object.entries(e.ch||{}).map(([k,v])=> k==='created' ? `<b>created</b>${v[1]?' · '+esc(v[1]):''}`
    : (v[1]==='note added'||v[1]==='note edited') ? `<span style="color:var(--faint)">${esc(k)}: ${esc(v[1])}</span>`
    : `<b>${esc(k)}</b> ${esc(v[0]||'—')} → ${esc(v[1]||'—')}`).join(' · ');
  const src = e.src ? (/^https?:\/\//.test(e.src) ? ` <a href="${esc(e.src)}" target="_blank" rel="noopener">source</a>` : ` <span style="color:var(--faint)">(${esc(e.src)})</span>`) : '';
  return `<div style="padding:7px 0;border-top:1px solid var(--line,#E7E5DF);font-size:12px;line-height:1.45">
    <div class="mono" style="font-size:10px;color:var(--faint)">${esc(String(e.at||'').replace('T',' ').slice(0,16))} · ${esc(e.by||'—')}</div>
    <div>${ch}</div>
    <div style="margin-top:2px">${e.why?esc(e.why):'<span style="color:var(--rose)">no reason recorded</span>'}${src}</div></div>`;
}
function historyBlock(collection,id){
  return `<details class="fld wide" data-hist="${esc(collection)}|${esc(id)}" open><summary class="section-h" style="cursor:pointer">History · what changed and why</summary><div class="hist-body" style="max-height:260px;overflow:auto"><div class="sub">loading…</div></div></details>`;
}
async function loadHistory(root){
  const el=(root||document).querySelector('[data-hist]'); if(!el) return;
  const [collection,id]=el.dataset.hist.split('|'); const body=el.querySelector('.hist-body');
  let rows=null;
  if(!LOCAL_ONLY){ try{ const r=await fetch('api/history?coll='+encodeURIComponent(collection)+'&id='+encodeURIComponent(id),{cache:'no-store'});
    if(r.ok){ const j=await r.json(); rows=j.history||[]; } }catch(e){} }
  if(rows===null){ const rec=(DATA[collection]||[]).find(r=>r.id===id); rows=(rec&&rec.history)||[]; }
  body.innerHTML = rows.length ? rows.slice().reverse().map(histEntryHTML).join('')
    : '<div class="sub">No changes recorded yet (the journal started 2026-12-04; older reasons are in the notes above).</div>';
}
// "Active Deal": the order is linked (deal_id) to a deal at Qualification to Negotiation. The order
// book gate puts every such order in the book (scripts/order_book.py on_deal), so tag and status agree.
const ACTIVE_DEAL_STAGES = ['Qualification','Supply Match','Terms Alignment','Negotiation'];
function activeDealOf(x){
  if(!x.deal_id) return null;
  return (DATA.deals||[]).find(d=>d.id===x.deal_id && ACTIVE_DEAL_STAGES.includes(d.stage)) || null;
}
function activeDealChip(x){
  const d = activeDealOf(x); if(!d) return '';
  return `<span class="chip" style="background:var(--ink);color:var(--on-ink);font-weight:600;margin-left:6px;vertical-align:middle" title="${esc(dealName(d))} · ${esc(d.stage)}">Active Deal</span>`;
}
// Where a request comes from and what kind it is. via_role: co-broker = an end customer reached through
// them; broker = the broker itself is asking, no end customer behind it.
function sourceChips(x){
  const out=[];
  if(x.via_name) out.push(`<span class="chip" style="background:var(--mint);color:var(--mint-ink);font-weight:600" title="Where this order comes from">${esc(x.via_role||'co-broker')}: ${esc(x.via_name)}</span>`);
  if(x.request_type==='Hardware') out.push('<span class="chip" style="background:var(--rose);color:var(--rose-ink);font-weight:600" title="Buys the hardware, not GPU hours">Hardware request</span>');
  return out.join('');
}
function orderCard(x){
  const cls = x.side==='Bid'?'bid':'offer';
  const co = DATA.companies.find(c=>c.company===x.company);
  const w = co?co.warmth:'';
  const sd = staleDays(x);
  const cur = x.currency==='EUR'?'€':'$';
  const opts = pricingOptionsOf(x);
  const priceChips = opts.length
    ? opts.map(p=>`<span class="chip">${p.price?cur+esc(p.price)+'/hr':'no price'} · ${esc(p.term||'—')}${p.down?' · '+esc(p.down)+' down':''}</span>`).join('')
    : (x.term_months?`<span class="chip">${esc(x.term_months)}mo</span>`:'');
  const hardReq = x.hard_req_flag==='yes';
  const meta = [sourceChips(x), x.hot && '<span class="chip hot">Hot</span>', pubChip(x),
    x.sku && `<span class="chip sku">${esc(x.sku)}</span>`,
    x.quantity && `<span class="chip">${f0(num(x.quantity))} GPU</span>`,
    x.nodes && `<span class="chip">${esc(x.nodes)} nodes</span>`,
    x.start_date && `<span class="chip">start ${esc(x.start_date)}</span>`,
    x.contract_length && `<span class="chip">${esc(x.contract_length)} term</span>`,
    x.location_pref && `<span class="chip">📍 ${esc(x.location_pref)}</span>`,
    hardReq && `<span class="chip" style="background:var(--sun);color:var(--sun-ink);font-weight:600">hard req</span>`,
    priceChips,
    x.region && !x.location_pref && `<span class="chip">${esc((x.region||'').replace('_region',''))}</span>`,
    x.tenancy && `<span class="chip">${esc(x.tenancy)}</span>`,
    confirmChips(x),
    w && `<span class="chip ${warmClass(w)}">${esc(w)}</span>`].filter(Boolean).join('');
  const req = x.side==='Bid' ? x.hard_req : x.additional_info;
  const reqLabel = x.side==='Bid' ? 'Hard req' : 'Info';
  const code = x.sku_code || skuCode(x);
  return `<div class="card ${cls} ${x.status==='Indicative'?'indicative':''}" data-edit="orders:${esc(x.id)}">
    <div class="card-top"><span class="card-co">${esc(x.company||'—')}${activeDealChip(x)}</span>
      <span class="card-price">${x.price?'$'+f2(num(x.price)):'—'}<span style="font-size:9px;color:var(--faint)">/gpu-hr</span></span></div>
    <div class="sku-code" title="Stock-keeping unit — unique per order">${esc(code)}</div>
    <div class="card-meta">${meta}</div>
    ${x.status==='Indicative'&&x.book_note?`<div class="card-note" style="color:var(--sun-ink)"><b>Not in the book:</b> ${esc(x.book_note)}</div>`:''}
    ${x.pricing_text?`<div class="card-note" style="white-space:pre-line"><b>Pricing:</b> ${esc(x.pricing_text)}</div>`:''}
    ${req?`<div class="card-note"><b>${reqLabel}:</b> ${esc(req)}</div>`:''}
    ${x.comment?`<div class="card-note">${esc(x.comment)}</div>`:''}
    ${PORTAL_DEMAND&&x.side==='Bid'?`<div style="margin-top:8px;display:flex;justify-content:flex-end"><button class="btn btn-sm" data-portal="post-rfq" data-id="${esc(x.id)}" title="Post this demand to the portal as an anonymized RFQ for suppliers &amp; brokers">◆ Post RFQ</button></div>`:''}</div>`;
}
let BOOK_VIEW = (()=>{ try{ const v=localStorage.getItem('scd_book_view'); return ['book','indicative','closed'].includes(v)?v:'book'; }catch(e){ return 'book'; } })();
function orderSave(x){ recordOp({type:'upsert',collection:'orders',row:x}); pushRecord('orders',x); }
function renderBook(){
  const nBook=bookOrders().length, nInd=indicativeOrders().length, nClosed=closedOrders().length;
  const tab=(k,l,n)=>`<button class="tview${BOOK_VIEW===k?' on':''}" data-bview="${k}">${l}${n?`<span>${n}</span>`:''}</button>`;
  const viewTabs=`<div class="tviews">${tab('book','Order Book',nBook)}${tab('indicative','Indicative',nInd)}${tab('closed','Closed',nClosed)}</div>`;
  const bindViews=()=>document.querySelectorAll('#pane-book [data-bview]').forEach(b=>b.onclick=()=>{
    BOOK_VIEW=b.dataset.bview; try{ localStorage.setItem('scd_book_view',BOOK_VIEW); }catch(e){} renderBook(); });
  const pool = BOOK_VIEW==='indicative' ? indicativeOrders() : BOOK_VIEW==='closed' ? closedOrders() : bookOrders();
  const lead = BOOK_VIEW==='indicative'
    ? 'Known, not qualified. Never matched, quoted or shown outside. Each card says what is still open. An order moves into the book by itself once every necessary item is answered and it was confirmed in the last '+FRESH_DAYS+' days.'
    : BOOK_VIEW==='closed' ? 'Expired and traded orders.'
    : 'Only qualified orders: every necessary item answered, first quote on file, confirmed in the last '+FRESH_DAYS+' days. Felix confirms each one with its party every Monday and Thursday.';
  const q = FILT.book.toLowerCase();
  // dropdown option lists, drawn from whatever is actually in the book
  const uniq = f => [...new Set(pool.map(o=>(o[f]||'').trim()).filter(Boolean))].sort();
  const skus = uniq('sku'), regions = uniq('region'), statuses = BOOK_VIEW==='closed' ? uniq('status') : [];
  const sel = (id,cur,items,allLabel) =>
    `<select id="${id}"><option value="">${allLabel}</option>` +
    items.map(v=>`<option value="${esc(v)}" ${v===cur?'selected':''}>${esc(v)}</option>`).join('') + `</select>`;
  const match = x =>
    (!q || [x.company,x.contact,x.sku,x.sku_code||skuCode(x),x.region,x.comment].some(v=>(v||'').toLowerCase().includes(q)))
    && (!FILT.bookStatus || (FILT.bookStatus==='__hot' ? !!x.hot : FILT.bookStatus==='__public' ? pubLive(x) : FILT.bookStatus==='__ticked' ? pubTick(x) : x.status===FILT.bookStatus))
    && (!FILT.bookDeal   || (FILT.bookDeal==='hide') !== !!activeDealOf(x))
    && (!FILT.bookSide   || x.side===FILT.bookSide)
    && (!FILT.bookSku    || x.sku===FILT.bookSku)
    && (!FILT.bookRegion || x.region===FILT.bookRegion);
  const act = pool.filter(match);
  const nDeal = pool.filter(x=>activeDealOf(x)).length;
  // Hot first; Indicative: fewest open items first (closest to the book); otherwise newest confirmation first.
  const nOpen = x => (x.gaps||[]).length;
  act.sort((a,b)=>(a.hot?0:1)-(b.hot?0:1) || (BOOK_VIEW==='indicative' ? nOpen(a)-nOpen(b) : 0)
    || String(b.confirmed_at||b.quoted||'').localeCompare(String(a.confirmed_at||a.quoted||'')));
  const bids = act.filter(x=>x.side==='Bid'), offers = act.filter(x=>x.side==='Offer');
  const vol = a=>f0(a.reduce((s,x)=>s+num(x.quantity),0));
  const anyFilter = FILT.book||FILT.bookStatus||FILT.bookDeal||FILT.bookSide||FILT.bookSku||FILT.bookRegion;
  const none = BOOK_VIEW==='book' ? 'Nothing qualified yet' : 'None';
  document.getElementById('pane-book').innerHTML = viewTabs + `<div class="sub" style="margin:-6px 0 12px">${lead}</div>
    <div class="filter">
      <input id="fBook" placeholder="Search company, SKU, region…" value="${esc(FILT.book)}">
      ${sel('fbStatus',FILT.bookStatus,statuses,'All Status').replace('</select>',`<option value="__hot" ${FILT.bookStatus==='__hot'?'selected':''}>Hot only</option><option value="__public" ${FILT.bookStatus==='__public'?'selected':''}>Public (shown)</option><option value="__ticked" ${FILT.bookStatus==='__ticked'?'selected':''}>Public ticked</option></select>`)}
      <select id="fbDeal" title="Orders linked to a deal from Qualification to Negotiation"><option value="">Active deals: show (${nDeal})</option><option value="hide" ${FILT.bookDeal==='hide'?'selected':''}>Active deals: don't show</option><option value="only" ${FILT.bookDeal==='only'?'selected':''}>Active deals: only</option></select>
      <select id="fbSide"><option value="">Demand &amp; Supply</option><option value="Bid" ${FILT.bookSide==='Bid'?'selected':''}>Demand</option><option value="Offer" ${FILT.bookSide==='Offer'?'selected':''}>Supply</option></select>
      ${sel('fbSku',FILT.bookSku,skus,'All SKUs')}
      ${sel('fbRegion',FILT.bookRegion,regions,'All Regions')}
      ${anyFilter?'<button class="btn btn-sm" id="fbClear">✕ Clear</button>':''}
      <div class="spacer"></div>
      <button class="btn btn-sm" data-new="orders">+ Order</button>
    </div>
    <div class="book">
      <div><div class="col-head bids"><span>▼ Bids · Demand (${bids.length})</span><span class="vol">${vol(bids)} GPUs</span></div>
        <div class="cards">${bids.length?bids.map(orderCard).join(''):`<div class="empty">${none}</div>`}</div></div>
      <div><div class="col-head offers"><span>▲ Offers · Supply (${offers.length})</span><span class="vol">${vol(offers)} GPUs</span></div>
        <div class="cards">${offers.length?offers.map(orderCard).join(''):`<div class="empty">${none}</div>`}</div></div>
    </div>`;
  document.getElementById('fBook').oninput = e=>{ const p=e.target.selectionStart; FILT.book=e.target.value; renderBook(); refocus('fBook',p); };
  document.getElementById('fbStatus').onchange = e=>{ FILT.bookStatus=e.target.value; renderBook(); };
  document.getElementById('fbDeal').onchange   = e=>{ FILT.bookDeal=e.target.value; renderBook(); };
  document.getElementById('fbSide').onchange   = e=>{ FILT.bookSide=e.target.value; renderBook(); };
  document.getElementById('fbSku').onchange    = e=>{ FILT.bookSku=e.target.value; renderBook(); };
  document.getElementById('fbRegion').onchange = e=>{ FILT.bookRegion=e.target.value; renderBook(); };
  const clr = document.getElementById('fbClear');
  if(clr) clr.onclick = ()=>{ FILT.book=FILT.bookStatus=FILT.bookDeal=FILT.bookSide=FILT.bookSku=FILT.bookRegion=''; renderBook(); };
  bindViews();
}

/* ---------- Matches (engine in matching.js — pure, unit-tested) ---------- */
const FX_EURUSD = 1.08;   // desk FX assumption; cross-currency matches are labeled
const STALE_DAYS = 21;    // quotes older than this need re-confirming before quoting on
function computeMatches(){ return Matching.compute(bookOrders(), {fxEurUsd: FX_EURUSD}).matches; }

function staleDays(o){
  if(!o.quoted) return null;
  const d = Math.floor((Date.now() - new Date(o.quoted).getTime()) / 86400000);
  return isFinite(d) ? d : null;
}
function isStale(o){ const d = staleDays(o); return d!=null && d > STALE_DAYS; }
// Fee protection: do we have an agreed fee / non-circumvention with the supplier?
function feeProtected(offer){ return num(offer.fee)>0 || !!(offer.non_circ||'').trim(); }

let MATCH_CACHE = [];
function matchRow(x, near, idx){
  const cur = o => (String(o.currency||'USD').toUpperCase()==='EUR'?'€':'$');
  const staleSides = [isStale(x.bid)&&'bid', isStale(x.offer)&&'offer'].filter(Boolean);
  const notes = [
    x.fill<1 && `fills ${(x.fill*100).toFixed(0)}%`,
    x.crossCurrency && `FX @${FX_EURUSD}`,
    near && x.reasons.map(r=>r.detail).join(' · '),
  ].filter(Boolean).join(' · ');
  const badges = near ? '' : `
    <div style="margin-top:6px;display:flex;gap:5px;justify-content:center;flex-wrap:wrap">
      ${feeProtected(x.offer)
        ? '<span class="chip" style="background:var(--mint);color:var(--mint-ink)">✓ fee agreed</span>'
        : '<span class="chip" style="background:var(--rose);color:var(--rose-ink)">⚠ no fee agreement</span>'}
      ${staleSides.length
        ? `<span class="chip" style="background:var(--sun);color:var(--sun-ink)">⚠ re-confirm ${staleSides.join('+')} pricing</span>` : ''}
      <span class="chip" style="background:var(--ink);color:var(--on-ink);cursor:pointer" data-matchdeal="${idx}">→ Create deal</span>
    </div>`;
  return `
    <div class="match-row" ${near?'style="opacity:.75"':''}>
      <div class="match-side b"><span class="match-co">${esc(x.bid.company)}</span>
        <span class="mono" style="color:var(--bid)">bid ${cur(x.bid)}${f2(num(x.bid.price))}/hr · ${f0(num(x.bid.quantity))} GPU · ${esc(x.bid.term_months||'—')}mo</span></div>
      <div class="match-spread">
        <div class="match-margin ${near?'':'pos'}">${near?'—':'$'+f2(x.spread)}</div>
        <div class="match-fee">${near?esc(notes):`/gpu-hr spread · <b>${money(x.total)}</b> over ${x.months}mo${notes?' · '+esc(notes):''}`}</div>
        <div class="chip sku" style="margin-top:6px">${esc(x.sku)}</div>${badges}</div>
      <div class="match-side"><span class="match-co">${esc(x.offer.company)}</span>
        <span class="mono" style="color:var(--offer)">offer ${cur(x.offer)}${f2(num(x.offer.price))}/hr · ${f0(num(x.offer.quantity))} GPU · ${esc(x.offer.term_months||'—')}mo</span></div>
    </div>`;
}
// One click from a crossable pair to a working deal, everything prefilled.
function dealFromMatch(x){
  return {
    stage: 'Supply Match',
    customer: x.bid.company, supplier: x.offer.company,
    sku: x.sku, quantity: String(x.qty),
    demand_price: String(num(x.bid.price)), supply_price: String(num(x.offer.price)),
    margin_per_gpuhr: x.spread.toFixed(2), term_months: String(x.months),
    amount: String(Math.round(num(x.bid.price) * x.qty * HOURS_PER_MONTH * x.months)),
    currency: String(x.bid.currency||'USD').toUpperCase(),
    region: x.bid.region || x.offer.region || '',
  };
}
function renderMatches(){
  const {matches, nearMisses} = Matching.compute(bookOrders(), {fxEurUsd: FX_EURUSD});
  MATCH_CACHE = matches;
  // The top-level Matches tab was retired 30 Nov 2026 (copy in docs/archive/); the
  // crossings now render as a section of the combined outreach view (/linkedin).
  const box = document.getElementById('out-matches'); if(!box) return;
  box.innerHTML =
    `<div class="section-h">Crossable — price, term, quantity &amp; region all clear (${matches.length})</div>` +
    (matches.length ? matches.map((x,i)=>matchRow(x,false,i)).join('')
      : '<div class="empty">No fully crossable pairs yet.</div>') +
    (nearMisses.length ? `<div class="section-h">Near misses — one call away (${nearMisses.length})</div>` +
      nearMisses.slice(0,20).map(x=>matchRow(x,true)).join('') : '');
}

/* ---------- Deals ---------- */
let dealSort = {k:'amount',dir:-1};
// Deals view: a HubSpot-style Kanban (Board) by default, with a List fallback.
let dealsView = (function(){ try{return localStorage.getItem('scd_deals_view')||'kanban';}catch(e){return 'kanban';} })();
// One deal-naming convention, enforced everywhere a deal is named (cards, lists,
// pickers, invoices): "Customer <> Supplier: N Nodes, M <SKU> GPUs, Term".
// The name is always derived from the deal's fields, never typed, so it cannot
// drift. Missing parts are left out; a missing counterparty reads "TBD".
function termLabel(m){
  const v=String(m==null?'':m).trim(); if(!v) return '';
  const t=TERMS.find(x=>String(x.v)===v); return t?t.l:(isFinite(+v)?v+' months':v);
}
function dealName(d){
  d=d||{};
  const int=v=>{ const m=String(v==null?'':v).match(/\d[\d,]*/); return m?parseInt(m[0].replace(/,/g,''),10):0; };
  const who=`${String(d.customer||'').trim()||'TBD'} <> ${String(d.supplier||'').trim()||'TBD'}`;
  const n=int(d.nodes), q=int(d.quantity), sku=String(d.sku||'').trim(), parts=[];
  if(n) parts.push(`${f0(n)} ${n===1?'Node':'Nodes'}`);
  if(q) parts.push(`${f0(q)} ${sku?sku+' ':''}${q===1?'GPU':'GPUs'}`); else if(sku) parts.push(sku);
  const t=termLabel(d.term_months); if(t) parts.push(t);
  return who+(parts.length?': '+parts.join(', '):'');
}
const DEAL_STAGES = ['Qualification','Supply Match','Terms Alignment','Negotiation','Closed Won','Closed Lost'];
// What is being brokered — exactly one per deal.
const DEAL_TYPES = ['Hardware','GPUaaS','CoLocation','Other'];
function coBroker(d){ const v=String((d&&d.cobroker)||'').trim(); return v&&!/^direct/i.test(v)?v:''; }
function dealCardHTML(d){
  const pend = !!d.pending;
  const meta = (d.hot?'<span class="chip hot">Hot</span>':'')+(pend?'<span class="chip" style="background:#FFF4D6;color:#9A6B00;font-weight:600" title="Pending: is it still live? Confirm the latest status">Pending ?</span>':'')+(d.deal_type?`<span class="chip">${esc(d.deal_type)}</span>`:'')+(d.sku?`<span class="chip sku">${esc(d.sku)}</span>`:'');
  const tcv = needsTCV(d)?'<span class="chip" style="background:#FBE3EC;color:#C1497A;font-weight:600">TCV missing</span>'
    : tcvOf(d)?`<span class="ktcv mono">${money(tcvOf(d))}</span>`:'<span></span>';
  const m = dealMargin(d);
  const margin = m?`<span class="kmeta mono ${m<0?'neg':'pos'}">${money(m)}</span>`:'';
  return `<div class="kcard" draggable="true" data-deal="${esc(d.id)}" data-edit="deals:${esc(d.id)}">
    <div class="kcard-t">${esc(dealName(d))}</div>
    ${coBroker(d)?`<div class="kcard-meta"><span class="chip">via ${esc(coBroker(d))}</span></div>`:''}
    ${meta?`<div class="kcard-meta">${meta}</div>`:''}
    <div class="kcard-foot">${tcv}${margin}</div></div>`;
}
function wireKanbanDnD(){
  let dragId=null;
  document.querySelectorAll('#pane-deals .kcard').forEach(c=>{
    c.addEventListener('dragstart',e=>{ dragId=c.dataset.deal; c.classList.add('dragging'); if(e.dataTransfer){e.dataTransfer.effectAllowed='move';} });
    c.addEventListener('dragend',()=>{ c.classList.remove('dragging'); document.querySelectorAll('#pane-deals .kcol-body.over').forEach(x=>x.classList.remove('over')); });
  });
  document.querySelectorAll('#pane-deals .kcol-body').forEach(col=>{
    col.addEventListener('dragover',e=>{ e.preventDefault(); col.classList.add('over'); });
    col.addEventListener('dragleave',()=>col.classList.remove('over'));
    col.addEventListener('drop',e=>{ e.preventDefault(); col.classList.remove('over');
      const st=col.dataset.stage, id=dragId; dragId=null; if(!id) return;
      const d=DATA.deals.find(x=>x.id===id);
      if(d && (d.stage||'')!==st && PIPELINE_STAGES.includes(st) && !(tcvOf(d)>0)){
        openForm('deals', id, null, {banner:`Enter the total contract value (a guess is fine) to move this deal to ${st}.`});
        const sel=document.querySelector('#modal [data-k="stage"]'); if(sel) sel.value=st;
        const a=document.querySelector('#modal [data-k="amount"]'); if(a){ a.focus(); const g=dealTCV(d); if(g) a.placeholder='estimate from price: '+Math.round(g); }
        toast('TCV required for '+st,'err'); return;
      }
      if(d && (d.stage||'')!==st){ const w=askWhy((d.dealname||'Deal')+': '+(d.stage||'—')+' → '+st); if(w) d._why=w; d.stage=st; recordOp({type:'upsert',collection:'deals',row:d}); persist(); renderAll(); toast('Moved to '+st,'ok'); }
    });
  });
}
function renderDeals(){
  const q = FILT.deals.toLowerCase();
  let rows = DATA.deals.filter(d=>(!FILT.dealsType || (FILT.dealsType==='__hot' ? !!d.hot : d.deal_type===FILT.dealsType))
    && (!q || [dealName(d),d.customer,d.supplier,d.sku,d.stage,d.deal_type].some(v=>(v||'').toLowerCase().includes(q))));
  const toolbar = `<div class="filter"><input id="fDeals" placeholder="Filter deals…" value="${esc(FILT.deals)}">
      <select id="fDealsType"><option value="">All types</option><option value="__hot" ${FILT.dealsType==='__hot'?'selected':''}>Hot only</option>${DEAL_TYPES.map(t=>`<option ${FILT.dealsType===t?'selected':''}>${t}</option>`).join('')}</select>
      <div class="spacer"></div>
      <div class="seg2"><button class="segbtn ${dealsView==='kanban'?'on':''}" data-dview="kanban">Board</button><button class="segbtn ${dealsView==='table'?'on':''}" data-dview="table">List</button></div>
      <button class="btn btn-sm" data-new="deals">+ Deal</button></div>`;
  let inner;
  if(dealsView==='kanban'){
    inner = `<div class="kanban">${DEAL_STAGES.map(st=>{
      const ds = rows.filter(d=>(d.stage||'Qualification')===st).sort((a,b)=>(b.hot?1:0)-(a.hot?1:0));
      const tcv = ds.reduce((s,d)=>s+tcvOf(d),0);
      return `<div class="kcol"><div class="kcol-head"><span class="pill ${STAGE_PILL[st]||'qual'}" data-board="deals" data-stage="${esc(st)}"${EDITING?' contenteditable="true"':''}>${esc(stageLabel('deals',st))}</span>`+
        `<span class="kcol-sum">${ds.length}${tcv?' · '+money(tcv):''}</span></div>`+
        `<div class="kcol-body" data-stage="${esc(st)}">${ds.map(dealCardHTML).join('')||'<div class="kempty">—</div>'}</div></div>`;
    }).join('')}</div>`;
  } else {
    rows.sort((a,b)=>{ const k=dealSort.k; let av=a[k],bv=b[k];
      if(['amount','nodes','quantity','term_months','total_margin','margin_per_gpuhr'].includes(k)){av=num(av);bv=num(bv);}
      return (av>bv?1:av<bv?-1:0)*dealSort.dir; });
    const cols = [['stage','Stage'],['deal_type','Type'],['customer','Customer'],['supplier','Supplier'],['cobroker','Co-broker'],['sku','SKU'],
      ['nodes','Nodes'],['quantity','GPUs'],['demand_price','Bid $'],['supply_price','Ask $'],['margin_per_gpuhr','Fee/hr'],
      ['term_months','Term'],['amount','TCV'],['total_margin','Margin']];
    inner = `<div class="table-wrap"><table><thead><tr>${cols.map(([k,l])=>`<th data-sort="${k}">${l}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(d=>`<tr data-edit="deals:${esc(d.id)}" style="cursor:pointer">
      <td><span class="pill ${STAGE_PILL[d.stage]||'qual'}">${esc(d.stage)}</span></td>
      <td>${d.hot?'<span class="chip hot">Hot</span> ':''}${d.pending?'<span class="chip" style="background:#FFF4D6;color:#9A6B00;font-weight:600">Pending ?</span> ':''}${d.deal_type?`<span class="chip">${esc(d.deal_type)}</span>`:'—'}</td>
      <td>${esc(d.customer)}</td><td>${esc(d.supplier||'—')}</td>
      <td>${d.sku?`<span class="chip sku">${esc(d.sku)}</span>`:'—'}</td>
      <td class="mono">${num(d.nodes)?f0(num(d.nodes)):'—'}</td>
      <td class="mono">${d.quantity?f0(num(d.quantity)):'—'}</td>
      <td class="mono">${d.demand_price?'$'+f2(num(d.demand_price)):'—'}</td>
      <td class="mono">${d.supply_price?'$'+f2(num(d.supply_price)):'—'}</td>
      <td class="mono ${num(d.margin_per_gpuhr)<0?'neg':'pos'}">${isPctFee(d)?(d.fee_pct_tcv?esc(String(num(d.fee_pct_tcv)))+'% TCV':'—'):d.margin_per_gpuhr?'$'+f2(num(d.margin_per_gpuhr)):'—'}</td>
      <td class="mono">${esc(termLabel(d.term_months))||'—'}</td>
      <td class="mono">${tcvOf(d)?money(tcvOf(d)):'—'}</td>
      <td class="mono ${dealMargin(d)<0?'neg':'pos'}">${dealMargin(d)?money(dealMargin(d)):'—'}</td></tr>`).join('')}
    </tbody></table></div>`;
  }
  document.getElementById('pane-deals').innerHTML = toolbar + inner;
  document.getElementById('fDeals').oninput = e=>{ const p=e.target.selectionStart; FILT.deals=e.target.value; renderDeals(); refocus('fDeals',p); };
  document.getElementById('fDealsType').onchange = e=>{ FILT.dealsType=e.target.value; renderDeals(); };
  document.querySelectorAll('#pane-deals [data-dview]').forEach(b=>b.onclick=()=>{ dealsView=b.dataset.dview; try{localStorage.setItem('scd_deals_view',dealsView);}catch(e){} renderDeals(); });
  if(dealsView==='kanban'){ wireKanbanDnD(); }
  else { document.querySelectorAll('#pane-deals th[data-sort]').forEach(th=>th.onclick=()=>{
    const k=th.dataset.sort; dealSort = {k, dir: dealSort.k===k?-dealSort.dir:-1}; renderDeals(); }); }
}

/* ---------- Tasks — a CRM task list wired to reminders (Telegram/Gmail/Slack).
   Real `tasks` collection: {id,title,due,priority,status,link,notes,created,done_at}.
   Grouped by urgency; "Crucial for today" is the deadline-driven focus list. Activity
   follow-ups (next_action + due_date) are surfaced read-only so nothing is lost.
   The scripts/task_reminders.py cron reads these and pushes the daily digest. */
const TASK_PRI = { high:'nego', normal:'match', low:'qual' };
const TASK_PRI_RANK = { high:0, normal:1, low:2 };
// Urgency = days until due + a priority handicap, so a high-priority task due soon ranks
// first and a low-priority task due far out ranks last. Undated tasks count as 30 days out.
// (e.g. high due in 7d ≈ normal due in 2d ≈ low overdue by 7d)
const TASK_PRI_DAYS = { high:0, normal:5, low:14 };
function taskUrgency(x){
  const d=tDue(x), days = d ? Math.round((Date.parse(d)-Date.parse(today()))/864e5) : 30;
  return days + (TASK_PRI_DAYS[x.priority] ?? 5);
}
let TASK_SORT = (()=>{ try{ return localStorage.getItem('scd_task_sort')||'priority'; }catch(e){ return 'priority'; } })();
function tDue(x){ return (x.due||'').slice(0,10); }
function taskPriChip(x){
  const p = x.priority||'normal';
  return `<select class="tpri tpri-${esc(p)}" data-tpri="${esc(x.id)}" title="Priority (click to change)">${['high','normal','low'].map(v=>`<option value="${v}"${p===v?' selected':''}>${v}</option>`).join('')}</select>`;
}
function taskLinkChip(link){
  if(!link) return '';
  const [c,id]=String(link).split(':'); let label=id;
  if(c==='deals'){ const d=(DATA.deals||[]).find(x=>x.id===id); label=d?dealName(d):id; }
  else if(c==='contacts'){ const p=(DATA.contacts||[]).find(x=>x.id===id); label=p?(p.name||p.company||id):id; }
  return `<span class="chip tlink" data-edit="${esc(link)}">${esc(label)}</span>`;
}
// Task categories: a one-click filter + reclassify chip on every row. Unset = unclassified.
const TASK_CATS = [['dealdesk','DealDesk'],['admin','Admin'],['waiting','Waiting on'],['other','Other']];
let TASK_CAT = (()=>{ try{ return localStorage.getItem('scd_task_cat')||'all'; }catch(e){ return 'all'; } })();
function taskCatChip(x){
  const c = x.category||'';
  return `<select class="tcat tcat-${esc(c||'none')}" data-tcat="${esc(x.id)}" title="Category (click to reclassify)">
    <option value=""${c?'':' selected'}>Unclassified</option>${TASK_CATS.map(([v,l])=>`<option value="${v}"${c===v?' selected':''}>${l}</option>`).join('')}</select>`;
}
function taskRow(x){
  const d=tDue(x), t=today(), od=d&&d<t, now=d===t;
  return `<div class="trow ${x.status==='done'?'tdone':''}">
    <input type="checkbox" class="tck" data-tdone="${esc(x.id)}" ${x.status==='done'?'checked':''}>
    <div class="tmain"><div class="ttitle">${esc(x.title||'(untitled)')}</div>
      <div class="tmeta"><input type="date" class="tdue tdue-in ${d?(od?'od':now?'now':''):'none'}" data-tdue="${esc(x.id)}" value="${esc(d)}" title="Deadline (click to change, clear for no date)">`+
      `${taskCatChip(x)}${taskPriChip(x)}${taskLinkChip(x.link)}`+
      `${x.notes?`<span class="tnote">${esc(x.notes)}</span>`:''}</div></div>
    <button class="tx" data-tdel="${esc(x.id)}" title="Delete">×</button></div>`;
}
/* ---------- Tasks · Intake ----------
   Auto-captured tasks (Telegram, Granola, brain, invoice watcher — everything task_sync
   creates) land with intake:true and stay out of the task list until they have a
   category AND a due date and are accepted. From Intake they can also be archived
   (→ Archive tab, restorable) or deleted for good. task_sync mirrors both to the brain. */
let TASK_VIEW = (()=>{ try{ return localStorage.getItem('scd_task_view')||'list'; }catch(e){ return 'list'; } })();
const TINTAKE_SEL = new Set();
function taskIntakeItems(){ return (DATA.tasks||[]).filter(x=>x.intake && !x.archived && x.status!=='done'); }
function taskSave(x){ recordOp({type:'upsert',collection:'tasks',row:x}); }
function taskIntakeAccept(x){
  if(!x.category || !tDue(x)) return false;
  x.intake=false; x.intake_done=today(); taskSave(x); return true;
}
function renderTaskIntake(){
  const items = taskIntakeItems().sort((a,b)=>String(b.created||'').localeCompare(String(a.created||'')));
  [...TINTAKE_SEL].forEach(id=>{ if(!items.some(x=>x.id===id)) TINTAKE_SEL.delete(id); });
  const ready = items.filter(x=>x.category && tDue(x)).length;
  const catOpts = c => `<option value=""${c?'':' selected'}>Category…</option>${TASK_CATS.map(([v,l])=>`<option value="${v}"${c===v?' selected':''}>${l}</option>`).join('')}`;
  const src = x => { const n=String(x.notes||''); const m=n.match(/^From meeting \S+ — \*([^*]+)\*/)||n.match(/^From \w+: (.+?) \(\d{4}-/); return (x.source||'auto')+(m?' · '+m[1]:''); };
  return `
    <div class="ibar">
      <label class="ichk"><input type="checkbox" id="iSelAll" ${items.length&&TINTAKE_SEL.size===items.length?'checked':''}> Select all</label>
      <span class="isel">${TINTAKE_SEL.size} selected</span>
      <select id="iBulkCat" ${TINTAKE_SEL.size?'':'disabled'}>${catOpts('')}</select>
      <input type="date" id="iBulkDue" ${TINTAKE_SEL.size?'':'disabled'} title="Set due date for selected">
      <button class="btn btn-sm btn-primary" id="iBulkAccept" ${TINTAKE_SEL.size?'':'disabled'}>Add selected to tasks</button>
      <button class="btn btn-sm" id="iBulkArch" ${TINTAKE_SEL.size?'':'disabled'}>Archive</button>
      <button class="btn btn-sm" id="iBulkDel" ${TINTAKE_SEL.size?'':'disabled'}>Delete</button>
      <span class="ihint">${items.length} waiting · ${ready} ready (category + due date)</span>
    </div>
    ${items.length ? items.map(x=>{ const ok = x.category && tDue(x); return `
    <div class="irow${TINTAKE_SEL.has(x.id)?' sel':''}">
      <input type="checkbox" class="ick" data-isel="${esc(x.id)}" ${TINTAKE_SEL.has(x.id)?'checked':''}>
      <div class="tmain"><div class="ttitle" title="${esc(x.notes||'')}">${esc(x.title||'(untitled)')}</div>
        <div class="tmeta"><span class="isrc">${esc(src(x))}</span>${x.created?`<span class="tdue none">captured ${esc(String(x.created).slice(0,10))}</span>`:''}${taskLinkChip(x.link)}</div></div>
      <div class="ictl">
        <select class="tcat tcat-${esc(x.category||'none')}" data-icat="${esc(x.id)}">${catOpts(x.category||'')}</select>
        <input type="date" class="idue" data-idue="${esc(x.id)}" value="${esc(tDue(x))}">
        <select class="ipri" data-ipri="${esc(x.id)}">${['high','normal','low'].map(v=>`<option value="${v}"${(x.priority||'normal')===v?' selected':''}>${v}</option>`).join('')}</select>
        <button class="btn btn-sm${ok?' btn-primary':''}" data-iacc="${esc(x.id)}" ${ok?'':'disabled title="Set a category and a due date first"'}>Add to tasks</button>
        <button class="tx" data-iarch="${esc(x.id)}" title="Archive (→ Archive tab, restorable)">⤓</button>
        <button class="tx" data-idel="${esc(x.id)}" title="Delete permanently">×</button>
      </div></div>`; }).join('') : '<div class="tclear-i">Inbox zero. New tasks from Telegram, Granola and the other auto sources land here first.</div>'}`;
}
function bindTaskIntake(){
  const find = id => (DATA.tasks||[]).find(y=>y.id===id);
  const done = msg => { persist(); renderTasks(); if(msg) toast(msg,'ok'); };
  const q = sel => document.querySelectorAll('#pane-tasks '+sel);
  q('[data-isel]').forEach(c=>c.onchange=()=>{ c.checked?TINTAKE_SEL.add(c.dataset.isel):TINTAKE_SEL.delete(c.dataset.isel); renderTasks(); });
  const all=document.getElementById('iSelAll'); if(all) all.onchange=()=>{ TINTAKE_SEL.clear(); if(all.checked) taskIntakeItems().forEach(x=>TINTAKE_SEL.add(x.id)); renderTasks(); };
  q('[data-icat]').forEach(el=>el.onchange=()=>{ const x=find(el.dataset.icat); if(!x) return; x.category=el.value; taskSave(x); done(); });
  q('[data-idue]').forEach(el=>el.onchange=()=>{ const x=find(el.dataset.idue); if(!x) return; x.due=el.value; taskSave(x); done(); });
  q('[data-ipri]').forEach(el=>el.onchange=()=>{ const x=find(el.dataset.ipri); if(!x) return; x.priority=el.value; taskSave(x); done(); });
  q('[data-iacc]').forEach(b=>b.onclick=()=>{ const x=find(b.dataset.iacc); if(x && taskIntakeAccept(x)) done('Added to tasks'); });
  const hardDelete = id => { DATA.tasks=(DATA.tasks||[]).filter(y=>y.id!==id); recordOp({type:'delete',collection:'tasks',id}); TINTAKE_SEL.delete(id); };
  q('[data-iarch]').forEach(b=>b.onclick=()=>{ softDelete('tasks',b.dataset.iarch); TINTAKE_SEL.delete(b.dataset.iarch); done('Archived · restorable from the Archive tab'); });
  q('[data-idel]').forEach(b=>b.onclick=()=>{ const x=find(b.dataset.idel); if(!x || !confirm('Delete "'+(x.title||'task')+'" permanently?')) return; hardDelete(x.id); done('Deleted'); });
  const sel = () => [...TINTAKE_SEL].map(find).filter(Boolean);
  const bc=document.getElementById('iBulkCat'); if(bc) bc.onchange=()=>{ if(!bc.value) return; sel().forEach(x=>{ x.category=bc.value; taskSave(x); }); done('Category set for '+TINTAKE_SEL.size); };
  const bd=document.getElementById('iBulkDue'); if(bd) bd.onchange=()=>{ if(!bd.value) return; sel().forEach(x=>{ x.due=bd.value; taskSave(x); }); done('Due date set for '+TINTAKE_SEL.size); };
  const ba=document.getElementById('iBulkAccept'); if(ba) ba.onclick=()=>{ let n=0, skip=0;
    sel().forEach(x=>{ if(taskIntakeAccept(x)){ n++; TINTAKE_SEL.delete(x.id); } else skip++; });
    done(n+' added to tasks'+(skip?' · '+skip+' still need a category and due date':'')); };
  const bar=document.getElementById('iBulkArch'); if(bar) bar.onclick=()=>{ const n=TINTAKE_SEL.size;
    [...TINTAKE_SEL].forEach(id=>softDelete('tasks',id)); TINTAKE_SEL.clear(); done(n+' archived · restorable from the Archive tab'); };
  const bdel=document.getElementById('iBulkDel'); if(bdel) bdel.onclick=()=>{ const n=TINTAKE_SEL.size;
    if(!confirm('Delete '+n+' intake item'+(n>1?'s':'')+' permanently?')) return;
    [...TINTAKE_SEL].forEach(hardDelete); TINTAKE_SEL.clear(); done(n+' deleted'); };
}

function renderTasks(){
  const t=today();
  const nIntake=taskIntakeItems().length;
  const viewTabs=`<div class="tviews"><button class="tview${TASK_VIEW==='list'?' on':''}" data-tview="list">Tasks</button><button class="tview${TASK_VIEW==='intake'?' on':''}" data-tview="intake">Intake${nIntake?`<span>${nIntake}</span>`:''}</button></div>`;
  const bindViews=()=>document.querySelectorAll('#pane-tasks [data-tview]').forEach(b=>b.onclick=()=>{
    TASK_VIEW=b.dataset.tview; try{ localStorage.setItem('scd_task_view',TASK_VIEW); }catch(e){} renderTasks(); });
  if(TASK_VIEW==='intake'){
    document.getElementById('pane-tasks').innerHTML = viewTabs + renderTaskIntake();
    bindViews(); bindTaskIntake(); return;
  }
  const everything=(DATA.tasks||[]).filter(x=>!x.archived && !(x.intake && x.status!=='done'));
  const openAll=everything.filter(x=>x.status!=='done');
  const catCount=c=>openAll.filter(x=>c==='all'?true:c==='none'?!x.category:x.category===c).length;
  const inCat=x=>TASK_CAT==='all'||(TASK_CAT==='none'?!x.category:x.category===TASK_CAT);
  const all=everything.filter(inCat);
  const open=all.filter(x=>x.status!=='done');
  const byDue=(a,b)=>(tDue(a)||'9999').localeCompare(tDue(b)||'9999');
  const byPri=(a,b)=>(TASK_PRI_RANK[a.priority]??1)-(TASK_PRI_RANK[b.priority]??1);
  const byPriDue=(a,b)=>byPri(a,b)||byDue(a,b);
  const ranked=open.slice().sort((a,b)=>taskUrgency(a)-taskUrgency(b)||byPriDue(a,b));
  const overdue=open.filter(x=>tDue(x)&&tDue(x)<t).sort(byDue);
  const todays=open.filter(x=>tDue(x)===t).sort(byPri);
  const wk=new Date(Date.now()+7*864e5).toISOString().slice(0,10);
  const soon=open.filter(x=>tDue(x)&&tDue(x)>t&&tDue(x)<=wk).sort(byDue);
  const later=open.filter(x=>tDue(x)&&tDue(x)>wk).sort(byDue);
  const undated=open.filter(x=>!tDue(x)).sort(byPri);
  const fups=(DATA.activity||[]).filter(a=>(a.next_action||'').trim()&&a.due_date&&a.due_date<=t)
    .sort((a,b)=>(a.due_date||'').localeCompare(b.due_date||''));
  const openDeals=(DATA.deals||[]).filter(d=>OPEN_STAGES.includes(d.stage));
  const group=(title,cls,arr)=>arr.length?`<div class="tgroup ${cls}"><div class="tgh">${title} <span class="tgn">${arr.length}</span></div>${arr.map(taskRow).join('')}</div>`:'';
  const crucial=openAll.filter(x=>tDue(x)&&tDue(x)<=t).length;   // tab badge ignores the category filter
  const badge=document.getElementById('c-tasks'); if(badge) badge.textContent=crucial||'';
  const catTabs=[['all','All'],...TASK_CATS,['none','Unclassified']];
  document.getElementById('pane-tasks').innerHTML=`${viewTabs}
    <div class="taddrow">
      <input id="tAddTitle" placeholder="Add a task…" autocomplete="off">
      <input id="tAddDue" type="date" title="Due date">
      <select id="tAddPri"><option value="high">High</option><option value="normal" selected>Normal</option><option value="low">Low</option></select>
      <select id="tAddCat"><option value="">Unclassified</option>${TASK_CATS.map(([v,l])=>`<option value="${v}"${TASK_CAT===v?' selected':''}>${l}</option>`).join('')}</select>
      <select id="tAddLink"><option value="">— link a deal —</option>${openDeals.map(d=>`<option value="deals:${esc(d.id)}">${esc(dealName(d))}</option>`).join('')}</select>
      <button class="btn btn-sm" id="tAddBtn">Add task</button>
    </div>
    <div class="tcats">${catTabs.map(([v,l])=>`<button class="tcatf${TASK_CAT===v?' on':''}" data-tcatf="${v}">${l}<span>${catCount(v)}</span></button>`).join('')}</div>
    <div class="tsort">Sort by <button class="tsortb${TASK_SORT==='priority'?' on':''}" data-tsort="priority" title="Priority + deadline combined">Priority + deadline</button><button class="tsortb${TASK_SORT==='due'?' on':''}" data-tsort="due">Due date</button></div>
    ${TASK_SORT==='priority' ? `
    ${group('🔥 Focus now','g-phigh',ranked.filter(x=>taskUrgency(x)<=3))}
    ${group('📌 Up next','g-soon',ranked.filter(x=>taskUrgency(x)>3&&taskUrgency(x)<=14))}
    ${group('🗓 Later','g-later',ranked.filter(x=>taskUrgency(x)>14))}` : `
    ${group('🔴 Overdue','g-od',overdue.sort(byPriDue))}
    ${group('⭐ Due today','g-now',todays)}
    ${group('📅 Next 7 days','g-soon',soon)}
    ${group('🗓 Later','g-later',later)}
    ${group('📥 No date','g-none',undated)}`}
    ${fups.length?`<div class="tgroup g-fup"><div class="tgh">↪ Follow-ups from activity <span class="tgn">${fups.length}</span></div>${fups.map(a=>`<div class="trow"><span class="tck ro">•</span><div class="tmain"><div class="ttitle">${esc(a.next_action)}</div><div class="tmeta"><span class="tdue ${a.due_date<t?'od':a.due_date===t?'now':''}">${esc(a.due_date)}</span>${a.contact?`<span class="chip">${esc(a.contact)}</span>`:''}${a.company?`<span class="chip">${esc(a.company)}</span>`:''}</div></div></div>`).join('')}</div>`:''}`;
  const add=()=>{ const ti=document.getElementById('tAddTitle'); const title=(ti.value||'').trim(); if(!title){ti.focus();return;}
    const row={ id:uid('T'), title, due:document.getElementById('tAddDue').value||'', priority:document.getElementById('tAddPri').value||'normal',
      link:document.getElementById('tAddLink').value||'', status:'open', notes:'', created:today(),
      category:document.getElementById('tAddCat').value||'' };
    if(!DATA.tasks)DATA.tasks=[]; DATA.tasks.unshift(row); recordOp({type:'upsert',collection:'tasks',row}); persist(); renderAll(); toast('Task added','ok');
    setTimeout(()=>{const el=document.getElementById('tAddTitle'); if(el)el.focus();},0); };
  bindViews();
  document.getElementById('tAddBtn').onclick=add;
  document.getElementById('tAddTitle').onkeydown=e=>{ if(e.key==='Enter') add(); };
  document.querySelectorAll('#pane-tasks .tck[data-tdone]').forEach(ck=>ck.onchange=()=>{
    const id=ck.dataset.tdone, x=(DATA.tasks||[]).find(y=>y.id===id); if(!x)return;
    x.status=ck.checked?'done':'open'; x.done_at=ck.checked?nowISO():''; recordOp({type:'upsert',collection:'tasks',row:x}); persist(); renderAll(); });
  document.querySelectorAll('#pane-tasks [data-tsort]').forEach(b=>b.onclick=()=>{
    TASK_SORT=b.dataset.tsort; try{ localStorage.setItem('scd_task_sort',TASK_SORT); }catch(e){} renderTasks(); });
  document.querySelectorAll('#pane-tasks .tdue-in[data-tdue]').forEach(el=>el.onchange=()=>{
    const x=(DATA.tasks||[]).find(y=>y.id===el.dataset.tdue); if(!x)return;
    x.due=el.value||''; taskSave(x); persist(); renderTasks(); toast(el.value?'Deadline → '+el.value:'Deadline cleared','ok'); });
  document.querySelectorAll('#pane-tasks .tpri[data-tpri]').forEach(sel=>sel.onchange=()=>{
    const x=(DATA.tasks||[]).find(y=>y.id===sel.dataset.tpri); if(!x)return;
    x.priority=sel.value; taskSave(x); persist(); renderTasks(); toast('Priority → '+sel.value,'ok'); });
  document.querySelectorAll('#pane-tasks [data-tcatf]').forEach(b=>b.onclick=()=>{
    TASK_CAT=b.dataset.tcatf; try{ localStorage.setItem('scd_task_cat',TASK_CAT); }catch(e){} renderTasks(); });
  document.querySelectorAll('#pane-tasks .tcat[data-tcat]').forEach(sel=>sel.onchange=()=>{
    const x=(DATA.tasks||[]).find(y=>y.id===sel.dataset.tcat); if(!x)return;
    x.category=sel.value; recordOp({type:'upsert',collection:'tasks',row:x}); persist(); renderTasks();
    toast(sel.value?'Moved to '+(TASK_CATS.find(c=>c[0]===sel.value)||[])[1]:'Marked unclassified','ok'); });
  document.querySelectorAll('#pane-tasks [data-tdel]').forEach(b=>b.onclick=()=>{
    softDelete('tasks',b.dataset.tdel); persist(); renderAll(); toast('Task deleted'); });
}

/* ---------- Offers — who we quoted what supply, and where it stands ----------
   A running log linking a CUSTOMER (demand side) to the SUPPLY we offered them
   (supplier + SKU + quantity + price + term), with a status so nothing quoted
   gets forgotten. Free-standing collection: hand-entered, fully editable, and
   distinct from the Order Book (raw bids/offers) and Deals (matched pipeline).  */
const OFFER_STATUSES = ['Offered','Interested','Negotiating','Won','Passed'];
const OFFER_PILL = {Offered:'terms',Interested:'match',Negotiating:'nego',Won:'won',Passed:'lost'};
let offerSort = {k:'date',dir:-1};
function renderOffers(){
  const q = FILT.offers.toLowerCase();
  const sf = FILT.offersStatus;
  let rows = (DATA.offers||[]).filter(o=>{
    if(sf && (o.status||'')!==sf) return false;
    return !q || [o.customer,o.contact,o.supplier,o.sku,o.region,o.status,o.cluster,o.notes]
      .some(v=>(v||'').toLowerCase().includes(q));
  });
  rows.sort((a,b)=>{ const k=offerSort.k; let av=a[k],bv=b[k];
    if(['quantity','price'].includes(k)){ av=num(av); bv=num(bv); }
    else { av=(av||'').toLowerCase(); bv=(bv||'').toLowerCase(); }
    return (av>bv?1:av<bv?-1:0)*offerSort.dir; });
  const cols = [['date','Date'],['customer','Customer'],['supplier','Supplier / source'],
    ['sku','SKU'],['quantity','GPUs'],['price','Price $/hr'],['term','Term'],
    ['status','Status'],['cluster','Cluster / SKU code']];
  document.getElementById('pane-offers').innerHTML = `
    <div class="filter"><input id="fOffers" placeholder="Filter offers — customer, supplier, SKU…" value="${esc(FILT.offers)}">
      <select id="fOfStatus"><option value="">All statuses</option>
        ${OFFER_STATUSES.map(s=>`<option value="${s}"${sf===s?' selected':''}>${s}</option>`).join('')}</select>
      <div class="spacer"></div><button class="btn btn-sm" data-new="offers">+ Offer</button></div>
    <div class="table-wrap"><table><thead><tr>${cols.map(([k,l])=>`<th data-sort="${k}">${l}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(o=>`<tr data-edit="offers:${esc(o.id)}" style="cursor:pointer">
      <td class="mono">${esc(o.date||'—')}</td>
      <td><strong>${esc(o.customer||'—')}</strong>${o.contact?`<div class="sub">${esc(o.contact)}</div>`:''}</td>
      <td>${esc(o.supplier||'—')}</td>
      <td>${o.sku?`<span class="chip sku">${esc(o.sku)}</span>`:'—'}</td>
      <td class="mono">${o.quantity?f0(num(o.quantity)):'—'}</td>
      <td class="mono">${o.price?'$'+f2(num(o.price)):'—'}</td>
      <td class="mono">${esc(o.term||'—')}</td>
      <td><span class="pill ${OFFER_PILL[o.status]||'qual'}">${esc(o.status||'Offered')}</span></td>
      <td class="mono" style="font-size:11px;color:var(--faint)">${esc(o.cluster||'')}</td></tr>`).join('')
      || `<tr><td colspan="${cols.length}" class="empty">No offers logged yet. Hit “+ Offer” to record what you quoted a customer.</td></tr>`}
    </tbody></table></div>`;
  document.getElementById('fOffers').oninput = e=>{ const p=e.target.selectionStart; FILT.offers=e.target.value; renderOffers(); refocus('fOffers',p); };
  document.getElementById('fOfStatus').onchange = e=>{ FILT.offersStatus=e.target.value; renderOffers(); };
  document.querySelectorAll('#pane-offers th[data-sort]').forEach(th=>th.onclick=()=>{
    const k=th.dataset.sort; offerSort = {k, dir: offerSort.k===k?-offerSort.dir:-1}; renderOffers(); });
}

/* ---------- Supply / Demand (read-only mirrors of the gdrive master sheets) ----
   These two panes are NOT user-editable. They are overwritten wholesale by
   scripts/sync_longlists.py, which pulls the two Google Sheets on a timer:
     supply  <- GPU_Supply_Longlist    (tab "01 Longlist")
     demand  <- Demand Longlist
   The sheet is the backend / source of truth; the desk is just its front end.
   Sync metadata (row count, time, sheet url) rides in DATA._supplySync /
   DATA._demandSync so the banner can show freshness. */
function syncNote(meta){
  if(!meta) return '<span class="src-note">not yet synced — run scripts/sync_longlists.py</span>';
  const when = meta.at ? new Date(meta.at).toLocaleString() : '—';
  const link = meta.url ? `<a href="${esc(safeHref(meta.url))}" target="_blank" rel="noopener">master sheet ↗</a>` : 'master sheet';
  return `<span class="src-note">mirror of ${link} · ${meta.rows||0} rows · synced ${esc(when)} · read-only</span>`;
}

// Inline-editable mirror cell. The value shown is editable in place; on blur the
// change is written to the live desk state AND straight back to the gdrive master
// .xlsx (api/longlist-edit), so it survives the next sync instead of reverting.
// Rendered as an inner element so surrounding adornments (source sub, in↗ link)
// stay put and non-editable.
function editEl(coll,id,field,value,tag,cls){
  tag = tag||'span';
  return `<${tag} class="lledit ${cls||''}" contenteditable="true" spellcheck="false"`
    + ` data-coll="${coll}" data-id="${esc(id)}" data-field="${field}"`
    + ` data-orig="${esc(value||'')}">${esc(value||'')}</${tag}>`;
}
async function saveLonglistCell(el){
  const coll=el.dataset.coll, id=el.dataset.id, field=el.dataset.field;
  const value=(el.innerText||'').replace(/ /g,' ').trim();
  if(value===(el.dataset.orig||'')) return;              // unchanged — skip
  const row=(DATA[coll]||[]).find(r=>r.id===id);
  if(row) row[field]=value;                              // optimistic local update
  el.dataset.orig=value;
  el.classList.remove('ok','warn','err'); el.classList.add('saving');
  try{
    const r=await fetch('api/longlist-edit',{method:'POST',
      headers:{'Content-Type':'text/plain;charset=utf-8'},
      body:JSON.stringify({collection:coll,id,field,value})});
    const j=await r.json().catch(()=>null);
    el.classList.remove('saving');
    if(!r.ok||!j||!j.ok){ el.classList.add('err'); toast('Save failed: '+((j&&j.error)||('HTTP '+r.status)),'err'); return; }
    if(j.rev!=null) REV=j.rev;                           // keep our base rev in step
    saveSnapshot();
    if(j.master && j.master.ok){ el.classList.add('ok'); toast('Saved to master sheet','ok'); }
    else { el.classList.add('warn'); toast('Saved on desk — master write failed, reverts on next sync','err'); }
    setTimeout(()=>el.classList.remove('ok','warn'),2600);
  }catch(e){ el.classList.remove('saving'); el.classList.add('err'); toast('Save failed: '+e.message,'err'); }
}
// Wire blur-to-save + Enter-to-commit / Esc-to-cancel on every editable cell.
function bindLonglistEdits(paneId){
  document.querySelectorAll('#'+paneId+' .lledit').forEach(el=>{
    el.addEventListener('blur', ()=>saveLonglistCell(el));
    el.addEventListener('keydown', e=>{
      if(e.key==='Enter'){ e.preventDefault(); el.blur(); }
      if(e.key==='Escape'){ e.preventDefault(); el.textContent=el.dataset.orig||''; el.blur(); }
    });
  });
}

/* ---------- Portal: promote internal supply/demand to the external portal ----------
   One click from the Supply pane ("Show in portal") or a Bid in the Book
   ("Post RFQ") seeds an ANONYMIZED listing in the /clusters-admin catalog. The
   server derives the public/dataroom fields and never copies identifying prose;
   the operator then polishes + Publishes. See serve/clusters_admin.py.          */
// Portal step one = supply only. The RFQ side (Post RFQ) is built but hidden
// until the portal's demand board is switched on (CLUSTERS_DEMAND=1 on Vercel).
const PORTAL_DEMAND = false;
const PORTAL_ACTIONS = {
  'showcase-supply': { url:'api/clusters/seed-from-supply', key:'supply_id', verb:'Showing capacity in portal' },
  'post-rfq':        { url:'api/clusters/post-demand',      key:'order_id',  verb:'Posting RFQ to portal' },
  'revoke':          { url:'api/clusters/revoke',           key:'email',     verb:'Revoking portal access', done:'Access revoked',
                       confirm:id=>`Revoke portal access for ${id}? Their links and any open session stop working after the next Publish.` },
  'revoke-all':      { url:'api/clusters/revoke',           key:'all',       verb:'Revoking all portal links', done:'All links revoked',
                       confirm:()=>'Revoke EVERY portal link issued so far? Everyone will need a fresh approval. Takes effect on the next Publish.' },
  'restore':         { url:'api/clusters/restore',          key:'email',     verb:'Restoring portal access', done:'Access restored' },
};
async function portalAction(action, id, el){
  const cfg = PORTAL_ACTIONS[action]; if(!cfg || !id) return;
  if(cfg.confirm && !confirm(cfg.confirm(id))) return;
  if(el){ el.classList.add('saving'); el.setAttribute('aria-busy','true'); }
  try{
    const r = await fetch(cfg.url, {method:'POST', headers:{'Content-Type':'text/plain;charset=utf-8'},
      body:JSON.stringify({[cfg.key]:id})});
    const j = await r.json().catch(()=>null);
    if(!r.ok || !j || !j.ok){ toast((j&&j.error) || ('HTTP '+r.status), 'err'); return; }
    if(j.access){   // revoke / restore
      if(AUDIENCE) AUDIENCE.access = j.access; renderAudience();
      toast(cfg.done+' · takes effect on the next Publish (/clusters-admin)','ok');
      return;
    }
    const item = j.listing || j.cluster || {};
    const label = (item.public && item.public.title) || item.id || 'listing';
    toast((j.created===false?'Refreshed · ':'Added to portal · ')+label+' — open /clusters-admin to edit & publish','ok');
  }catch(e){ toast('Portal action failed: '+e.message, 'err'); }
  finally{ if(el){ el.classList.remove('saving'); el.removeAttribute('aria-busy'); } }
}

/* ---------- Portal → Audience: who's looking at the external portal ----------
   Fed by scripts/room_events_intake.py (Vercel room events relayed via Gmail →
   serve/audience.py). Read-only here: GET /api/clusters/audience.               */
let AUDIENCE = null, audienceLoading = false, audienceErr = '';
const AUD_FUNNEL = [['access_requested','Requested'],['approved','Approved'],
  ['room_opened','Opened room'],['nda_accepted','Signed NDA'],
  ['loi_submitted','Sent LOI'],['offer_submitted','Sent offer']];
async function loadAudience(){
  if(audienceLoading) return; audienceLoading = true;
  try{
    const r = await fetch('api/clusters/audience',{cache:'no-store'});
    if(r.ok){ AUDIENCE = await r.json(); audienceErr = ''; }
    else audienceErr = 'HTTP '+r.status;
  }catch(e){ audienceErr = e.message || 'network error'; /* keep last snapshot */ }
  finally{ audienceLoading = false; renderAudience(); }
}
function audWhen(ts){ if(!ts) return '—'; const d=new Date(ts); return isNaN(d)?esc(ts):d.toISOString().slice(0,10); }
function renderAudience(){
  const pane = document.getElementById('pane-audience'); if(!pane) return;
  const a = AUDIENCE;
  const cnt = document.getElementById('c-audience');
  if(cnt) cnt.textContent = a ? (a.total_viewers||'') : '';
  if(!a){ pane.innerHTML = `<div class="section-h">Portal audience</div>
    <div class="empty">${audienceErr ? 'Could not load portal view-analytics ('+esc(audienceErr)+').' : 'Loading portal view-analytics…'} (populated as external users request access, open data rooms, sign NDAs and submit LOIs/offers)</div>`; return; }
  const revoked = new Set(((a.access||{}).revoked)||[]);
  const chips = AUD_FUNNEL.filter(([k])=>PORTAL_DEMAND||k!=='offer_submitted').map(([k,l])=>`<span class="chip">${l}: <b>${(a.funnel&&a.funnel[k])||0}</b></span>`).join(' ');
  const rows = (a.viewers||[]).map(v=>{
    const items = Object.entries(v.items||{}).sort((x,y)=>y[1]-x[1])
      .map(([id,n])=>`${esc(id)}${n>1?' ×'+n:''}`).join(', ') || '—';
    const rolePill = v.role ? `<span class="pill ${v.role==='customer'?'match':(v.role==='broker'?'terms':'won')}">${esc(v.role)}</span>` : '—';
    const flags = [v.nda?'✅ NDA':'', (v.lois||[]).length?('📝 LOI×'+v.lois.length):'',
      (v.offers||[]).length?('🖊 Offer×'+v.offers.length):''].filter(Boolean).join(' ') || '—';
    return `<tr>
      <td><strong>${esc(v.name||'—')}</strong><div class="sub">${esc(v.email||'')}</div></td>
      <td>${esc(v.company||'—')}</td><td>${rolePill}</td>
      <td class="mono" title="intent score">${v.intent||0}</td>
      <td class="wrap">${items}</td><td>${flags}</td>
      <td class="mono">${audWhen(v.last_seen)}</td>
      <td>${revoked.has(v.email)
        ? `<button class="btn btn-sm" data-portal="restore" data-id="${esc(v.email)}">Restore</button>`
        : `<button class="btn btn-sm" data-portal="revoke" data-id="${esc(v.email)}" title="Kill this viewer's links + session (after the next Publish)">Revoke</button>`}</td></tr>`;
  }).join('') || `<tr><td colspan="8" class="empty">No portal activity yet.</td></tr>`;
  const acc = a.access || {};
  const revokedList = (acc.revoked||[]).map(e=>`<span class="chip">${esc(e)} <button class="btn btn-sm" data-portal="restore" data-id="${esc(e)}">Restore</button></span>`).join(' ');
  pane.innerHTML = `
    <div class="filter"><div class="section-h" style="margin:0">Portal audience — who's looking</div>
      <div class="spacer"></div><button class="btn btn-sm" data-portal="revoke-all" data-id="1" title="Invalidate every portal link issued so far">Revoke all links</button>
      <button class="btn btn-sm" id="audRefresh">↻ Refresh</button></div>
    <div class="sub" style="margin:6px 0">Links last 72h; sessions end after 15 idle minutes. Revocations go live on the next Publish.${acc.epoch?` · all links before revoke #${acc.epoch} are dead`:''}</div>
    ${revokedList?`<div style="margin:6px 0;display:flex;gap:8px;flex-wrap:wrap"><span class="sub">Revoked:</span>${revokedList}</div>`:''}
    <div style="margin:8px 0 14px;display:flex;gap:8px;flex-wrap:wrap">${chips}</div>
    <div class="table-wrap"><table><thead><tr>
      <th>Viewer</th><th>Company</th><th>Role</th><th>Intent</th><th>${PORTAL_DEMAND?'Capacity / RFQs viewed':'Capacity viewed'}</th><th>Signals</th><th>Last seen</th><th>Access</th>
    </tr></thead><tbody>${rows}</tbody></table></div>`;
  const rb = document.getElementById('audRefresh'); if(rb) rb.onclick = loadAudience;
}

/* ---------- Site: who visits example.com ----------
   Fed by the site's cookieless page-view beacon → Gmail label → scripts/
   site_visits_intake.py (every 5 min) → serve/site_analytics.py.
   Read-only apart from making personal tracked links: GET /api/site/visits,
   POST /api/site/link.                                                        */
let SITE = null, siteLoading = false, siteErr = '';
const SITE_FILT = {q:'', bots:false, internal:false, isp:true};
async function loadSite(){
  if(siteLoading) return; siteLoading = true;
  try{
    const r = await fetch('api/site/visits',{cache:'no-store'});
    if(r.ok){ SITE = await r.json(); siteErr = ''; } else siteErr = 'HTTP '+r.status;
  }catch(e){ siteErr = e.message || 'network error'; }
  finally{ siteLoading = false; renderSite(); }
}
const siteZ = new Intl.DateTimeFormat('en-GB',{timeZone:'Europe/Zurich',day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit'});
function siteWhen(ts){ const d=new Date(ts); return isNaN(d)?esc(ts||'—'):siteZ.format(d); }
function siteAgo(ts){ let s=(Date.now()-new Date(ts))/1000; if(isNaN(s)) return ''; s=Math.max(0,s);
  return s<90?'just now':s<5400?Math.round(s/60)+' min ago':s<129600?Math.round(s/3600)+' h ago':Math.round(s/86400)+' d ago'; }
function siteDur(s){ if(s==null) return '—'; return s<60? s+'s' : Math.floor(s/60)+'m '+String(s%60).padStart(2,'0')+'s'; }
function siteWho(r){
  if(r.who) return `<strong>${esc(r.who)}</strong>${r.ident?`<div class="sub">${esc(r.ident.via)}${r.ident.email?' · '+esc(r.ident.email):''}</div>`:(r.desk?'<div class="sub">DealDesk company</div>':'')}`;
  if(r.bot) return `<span class="sub" style="display:inline">🤖 ${esc(r.bot)}</span>`;
  const k={isp:'private / ISP',cloud:'cloud / VPN',unknown:'unresolved',private:'GPC (anonymous)'}[r.org_kind]||'';
  return `<span style="color:var(--muted)">${esc(r.org||'—')}</span><div class="sub">${esc(k)}${r.internal?' · you':''}</div>`;
}
function siteKpi(label, v, sub){ return `<div class="site-kpi"><div class="site-kpi-l">${label}</div><div class="site-kpi-v mono">${v==null?'—':v}</div>${sub?`<div class="site-kpi-s">${sub}</div>`:''}</div>`; }
function siteMini(title, rows, keyLabel){
  return `<div class="site-mini"><div class="section-h" style="margin:0 0 8px">${title}</div><div class="table-wrap"><table><thead><tr><th>${keyLabel}</th><th>Visitors</th><th>Views</th></tr></thead><tbody>${
    rows.map(r=>`<tr><td>${esc(r.key)}</td><td class="mono">${r.visitors}</td><td class="mono">${r.views}</td></tr>`).join('')||'<tr><td colspan="3" class="empty">No data yet.</td></tr>'}</tbody></table></div></div>`;
}
function renderSite(){
  const pane = document.getElementById('pane-site'); if(!pane) return;
  const s = SITE;
  const cnt = document.getElementById('c-site'); if(cnt) cnt.textContent = s ? (s.kpi.today.visitors||'') : '';
  if(!s && !siteErr && !siteLoading) setTimeout(loadSite, 0);   // opened cold on /site
  if(!s){ pane.innerHTML = `<div class="section-h">Website visitors</div><div class="empty">${siteErr?'Could not load the visit log ('+esc(siteErr)+').':'Loading the visit log…'}</div>`; return; }
  const k = s.kpi, q = SITE_FILT.q.toLowerCase();
  const feed = (s.recent||[]).filter(r=>(SITE_FILT.bots||!r.bot)&&(SITE_FILT.internal||!r.internal)
      &&(SITE_FILT.isp||r.who||r.bot||!['isp','cloud','unknown','private'].includes(r.org_kind))
      &&(!q||[r.who,r.org,r.rdns,r.where,r.page,r.source,r.ip].some(x=>(x||'').toLowerCase().includes(q))));
  const feedRows = feed.slice(0,200).map(r=>`<tr${r.who?' class="site-hit"':''}>
      <td class="mono" title="${esc(r.ts)}">${siteWhen(r.ts)}</td><td>${siteWho(r)}</td>
      <td>${esc(r.where||'—')}<div class="sub mono">${esc(r.ip)}${r.rdns?' · '+esc(r.rdns):''}</div></td>
      <td><span class="mono">${esc(r.page)}</span><div class="sub">${esc(r.title)}</div></td>
      <td>${esc(r.source)}${r.referrer&&r.source!=='direct'?`<div class="sub">${esc(r.referrer)}</div>`:''}</td>
      <td class="mono">${siteDur(r.dwell_s)}${r.scroll!=null?`<div class="sub">${r.scroll}% scrolled</div>`:''}</td>
      <td>${esc(r.device||'—')}<div class="sub">${esc(r.browser)}${r.lang?' · '+esc(r.lang):''}</div></td></tr>`).join('')
    || '<tr><td colspan="7" class="empty">No visits match.</td></tr>';
  const pill = {person:['won','Identified'],desk:['match','DealDesk'],company:['qual','Company']};
  const orgRows = (s.orgs||[]).map(o=>`<tr>
      <td><strong>${esc(o.label)}</strong>${o.email?`<div class="sub">${esc(o.email)}</div>`:(o.org&&o.org!==o.label?`<div class="sub">${esc(o.org)}</div>`:'')}</td>
      <td><span class="pill ${(pill[o.kind]||pill.company)[0]}">${(pill[o.kind]||pill.company)[1]}</span>${o.via?`<div class="sub">${esc(o.via)}</div>`:''}</td>
      <td class="mono">${o.visits}</td><td class="mono">${o.views}</td><td class="mono">${siteDur(o.time_s)}</td>
      <td class="wrap mono">${o.pages.map(esc).join(', ')}</td><td>${esc(o.where||'—')}</td>
      <td class="mono" title="${esc(siteWhen(o.last))}">${siteAgo(o.last)}</td></tr>`).join('')
    || '<tr><td colspan="8" class="empty">No organisation or identified visitor yet. Private ISP and cloud visitors stay in the feed below.</td></tr>';
  const botRows = (s.bots||[]).map(b=>`<tr><td>${esc(b.bot)}</td><td class="mono">${b.hits}</td><td class="mono">${siteAgo(b.last)}</td><td class="wrap mono">${b.pages.map(esc).join(', ')}</td></tr>`).join('')
    || '<tr><td colspan="4" class="empty">No crawler has rendered a page yet.</td></tr>';
  const seo = s.seo;
  const seoRows = seo ? (seo.pages||[]).map(p=>`<tr><td class="mono">${esc(p.url.replace('https://www.example.com',''))||'/'}</td><td class="mono">${p.status}</td>
      <td>${esc(p.title)}<div class="sub">${p.title_len} chars · description ${p.desc_len}</div></td>
      <td>${p.issues.length?p.issues.map(i=>`<span class="chip">${esc(i)}</span>`).join(' '):'<span class="pill won">OK</span>'}</td></tr>`).join('') : '';
  const refs = Object.entries(s.refs||{}).sort((a,b)=>a[1].localeCompare(b[1]));
  pane.innerHTML = `
    <div class="filter"><div class="section-h" style="margin:0">Website · example.com</div><div class="spacer"></div>
      <span class="sub">updated ${siteAgo(s.generated)} · new visits arrive every 5 min</span>
      <button class="btn btn-sm" id="siteRefresh">↻ Refresh</button></div>
    <div class="site-kpis">
      ${siteKpi('Visitors today',k.today.visitors,k.today.views+' page views')}
      ${siteKpi('Visitors · 7 days',k.d7.visitors,k.d7.views+' page views')}
      ${siteKpi('Visitors · 30 days',k.d30.visitors,k.d30.views+' page views')}
      ${siteKpi('Organisations · 30 days',k.d30.orgs,'companies + identified people')}
      ${siteKpi('Avg time on page',k.d30.avg_dwell_s==null?null:siteDur(k.d30.avg_dwell_s),'30 days')}
    </div>
    <div class="chart-box site-chart"><h3>Visitors per day · last ${s.days} days</h3><div style="position:relative;height:170px"><canvas id="siteChart" aria-label="Visitors per day"></canvas></div></div>
    <div class="section-h">Who's visiting</div>
    <div class="table-wrap"><table><thead><tr><th>Visitor / organisation</th><th>Type</th><th>Visits</th><th>Views</th><th>Time</th><th>Pages</th><th>Where</th><th>Last seen</th></tr></thead><tbody>${orgRows}</tbody></table></div>
    <div class="filter" style="margin-top:24px"><div class="section-h" style="margin:0">Every visit</div><div class="spacer"></div>
      <input id="siteQ" placeholder="Filter: org, city, page, IP…" value="${esc(SITE_FILT.q)}">
      <label class="sub" style="display:inline-flex;align-items:center;gap:4px;flex:none;width:auto"><input type="checkbox" style="width:auto" id="siteIsp"${SITE_FILT.isp?' checked':''}> private / ISP</label>
      <label class="sub" style="display:inline-flex;align-items:center;gap:4px;flex:none;width:auto"><input type="checkbox" style="width:auto" id="siteBots"${SITE_FILT.bots?' checked':''}> bots</label>
      <label class="sub" style="display:inline-flex;align-items:center;gap:4px;flex:none;width:auto"><input type="checkbox" style="width:auto" id="siteInt"${SITE_FILT.internal?' checked':''}> you</label></div>
    <div class="table-wrap"><table><thead><tr><th>When (Zurich)</th><th>Who</th><th>Where</th><th>Page</th><th>Source</th><th>Time on page</th><th>Device</th></tr></thead><tbody>${feedRows}</tbody></table></div>
    <div class="sub" style="margin:6px 0">${feed.length>200?'Showing the latest 200 of '+feed.length+'. ':''}${s.internal_views} of your own views hidden (visit the site once with <span class="mono">?me=1</span> on each of your browsers to exclude them).</div>
    <div class="site-minis">${siteMini('Top pages · 30d',s.pages,'Page')}${siteMini('Sources · 30d',s.sources,'Source')}${siteMini('Countries · 30d',s.countries,'Country')}</div>
    <div class="section-h">Tracked links</div>
    <div class="sub" style="margin-bottom:8px">Send someone a personal link and their visits show up under their name.</div>
    <div class="filter"><input id="siteLinkLabel" placeholder="Name · Company"><input id="siteLinkPath" placeholder="/ or /pricing.html" style="max-width:180px">
      <button class="btn btn-sm btn-primary" id="siteLinkGo">Make link</button><span id="siteLinkOut" class="mono sub"></span></div>
    ${refs.length?`<div class="table-wrap"><table><thead><tr><th>For</th><th>Link</th></tr></thead><tbody>${refs.map(([c,l])=>`<tr><td>${esc(l)}</td><td class="mono">https://www.example.com/?ref=${esc(c)}</td></tr>`).join('')}</tbody></table></div>`:''}
    <div class="section-h">Search visibility</div>
    <div class="sub" style="margin-bottom:8px">${seo?`Crawled ${siteAgo(seo.ts)} · robots.txt ${seo.robots_ok?'OK':'<b>problem</b>'} · ${seo.sitemap_urls} URLs in sitemap.xml${(seo.errors||[]).length?' · '+seo.errors.map(esc).join('; '):''}`:'First SEO crawl pending.'}</div>
    ${seo?`<div class="table-wrap"><table><thead><tr><th>Page</th><th>HTTP</th><th>Title</th><th>Issues</th></tr></thead><tbody>${seoRows}</tbody></table></div>`:''}
    <div class="section-h">Crawlers &amp; link previews</div>
    <div class="table-wrap"><table><thead><tr><th>Bot</th><th>Pages rendered</th><th>Last</th><th>Pages</th></tr></thead><tbody>${botRows}</tbody></table></div>`;
  document.getElementById('siteRefresh').onclick = loadSite;
  const qi = document.getElementById('siteQ');
  qi.oninput = ()=>{ SITE_FILT.q = qi.value; const pos=qi.selectionStart; renderSite(); const n=document.getElementById('siteQ'); n.focus(); n.setSelectionRange(pos,pos); };
  [['siteIsp','isp'],['siteBots','bots'],['siteInt','internal']].forEach(([id,key])=>{ document.getElementById(id).onchange=e=>{ SITE_FILT[key]=e.target.checked; renderSite(); }; });
  document.getElementById('siteLinkGo').onclick = async ()=>{
    const label=document.getElementById('siteLinkLabel').value.trim(), path=document.getElementById('siteLinkPath').value.trim()||'/';
    const out=document.getElementById('siteLinkOut'); if(!label){ out.textContent='Add a name first.'; return; }
    try{ const r=await fetch('api/site/link',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({label,path})});
      const j=await r.json(); if(!j.ok) throw new Error(j.error||r.status);
      try{ await navigator.clipboard.writeText(j.url); }catch(e){}
      SITE.refs = Object.assign({}, SITE.refs, {[j.code]: j.label}); renderSite();
      document.getElementById('siteLinkOut').textContent = j.url+' (copied)';
    }catch(e){ out.textContent='Failed: '+e.message; } };
  drawSiteChart(s.daily||[]);
}
function drawSiteChart(daily){
  const el=document.getElementById('siteChart'); if(!el||!window.Chart) return;
  const css=getComputedStyle(document.documentElement);
  const bar=(css.getPropertyValue('--gold')||'#2F6E8F').trim(), muted=(css.getPropertyValue('--faint')||'#9C9B90').trim();
  if(charts.site) charts.site.destroy();
  charts.site=new Chart(el,{type:'bar',data:{labels:daily.map(d=>d.d.slice(5)),
      datasets:[{label:'Visitors',data:daily.map(d=>d.visitors),backgroundColor:bar,borderRadius:4,borderSkipped:'bottom',maxBarThickness:18}]},
    options:{responsive:true,maintainAspectRatio:false,animation:false,
      plugins:{legend:{display:false},tooltip:{callbacks:{label:c=>{const d=daily[c.dataIndex];return `${d.visitors} visitors · ${d.views} page views`;}}}},
      scales:{x:{ticks:{color:muted,maxTicksLimit:10,font:{size:10}},grid:{display:false}},
        y:{beginAtZero:true,ticks:{color:muted,precision:0,font:{size:10}},grid:{color:'rgba(127,127,127,0.12)'}}}}});
}

// Long-lists (3.7k supply / 570 demand rows) render a page at a time: building every
// row was most of the DOM and made each filter keystroke rebuild thousands of rows.
// The filter still searches all rows; "Show more" extends the page.
const LIST_PAGE = 300, LIST_LIMIT = {supply:LIST_PAGE, demand:LIST_PAGE};
function moreRow(kind, shown, total, cols){
  return shown<total ? `<tr><td colspan="${cols}" class="empty"><button class="btn btn-sm" data-more="${kind}">Show ${Math.min(500,total-shown)} more</button> <span class="sub">showing ${shown} of ${total} — or filter to narrow</span></td></tr>` : '';
}
function bindMore(paneId, render){
  document.querySelectorAll('#'+paneId+' [data-more]').forEach(b=>b.onclick=()=>{ LIST_LIMIT[b.dataset.more]+=500; render(); });
}
function renderSupply(){
  const rows0 = DATA.supply || [];
  const q = FILT.supply.toLowerCase();
  const tf = FILT.supplyTier;
  let rows = rows0.filter(r=>{
    if(tf && (r.tier||'').toUpperCase()!==tf) return false;
    return !q || [r.provider,r.type,r.supply_model,r.geography,r.hardware,r.commercials,r.stage,r.status,r.owner,r.contact].some(v=>(v||'').toLowerCase().includes(q));
  });
  // Consistent order: Hot → Warm → Cold, then alphabetical by provider.
  const TR={HOT:0,WARM:1,COLD:2};
  rows.sort((a,b)=>{ const ta=TR[(a.tier||'').toUpperCase()]??9, tb=TR[(b.tier||'').toUpperCase()]??9;
    if(ta!==tb) return ta-tb;
    return (a.provider||'').localeCompare(b.provider||'', undefined, {sensitivity:'base'}); });
  const tierPill = t => ({HOT:'won',WARM:'nego',COLD:'qual'}[(t||'').toUpperCase()]||'qual');
  const cols = [['provider','Provider'],['type','Type'],['geography','Geo'],
    ['hardware','Hardware / capacity'],['commercials','Commercials'],['tier','Tier'],['portal','Portal']];
  document.getElementById('pane-supply').innerHTML = `
    <div class="filter"><input id="fSupply" placeholder="Filter supply…" value="${esc(FILT.supply)}">
      <select id="fSupTier"><option value="">All tiers</option>
        <option value="HOT"${tf==='HOT'?' selected':''}>Hot</option>
        <option value="WARM"${tf==='WARM'?' selected':''}>Warm</option>
        <option value="COLD"${tf==='COLD'?' selected':''}>Cold</option></select>
      <div class="spacer"></div></div>
    <div class="section-h" style="margin-top:0">${syncNote(DATA._supplySync)}<span class="edit-hint">✎ click any cell to edit — saved back to the master sheet</span></div>
    <div class="table-wrap"><table><thead><tr>${cols.map(([k,l])=>`<th>${l}</th>`).join('')}</tr></thead>
    <tbody>${rows.slice(0,LIST_LIMIT.supply).map(r=>`<tr>
      <td><strong>${editEl('supply',r.id,'provider',r.provider)}</strong>${r.source?`<div class="sub">${esc(r.source)}</div>`:''}</td>
      <td>${editEl('supply',r.id,'type',r.type)}</td><td>${editEl('supply',r.id,'geography',r.geography)}</td>
      <td class="wrap">${editEl('supply',r.id,'hardware',r.hardware,'div')}</td>
      <td class="wrap">${editEl('supply',r.id,'commercials',r.commercials,'div')}</td>
      <td>${r.tier?`<span class="pill ${tierPill(r.tier)}">${esc(r.tier)}</span>`:'—'}</td>
      <td><button class="btn btn-sm" data-portal="showcase-supply" data-id="${esc(r.id)}" title="Seed an anonymized capacity listing in the portal catalog">◆ Show</button></td></tr>`).join('')
      || `<tr><td colspan="${cols.length}" class="empty">No supply rows. Sync from the master sheet.</td></tr>`}${moreRow('supply',Math.min(rows.length,LIST_LIMIT.supply),rows.length,cols.length)}
    </tbody></table></div>`;
  document.getElementById('fSupply').oninput = e=>{ const p=e.target.selectionStart; FILT.supply=e.target.value; renderSupply(); refocus('fSupply',p); };
  document.getElementById('fSupTier').onchange = e=>{ FILT.supplyTier=e.target.value; renderSupply(); };
  bindLonglistEdits('pane-supply'); bindMore('pane-supply', renderSupply);
}

function renderDemand(){
  const rows0 = DATA.demand || [];
  const q = FILT.demand.toLowerCase();
  let rows = rows0.filter(r=>!q || [r.company,r.name,r.title,r.location,r.email,r.domain,r.notes].some(v=>(v||'').toLowerCase().includes(q)));
  // Consistent order: alphabetical by company (same A→Z rule as Supply).
  rows.sort((a,b)=>(a.company||a.domain||'').localeCompare(b.company||b.domain||'', undefined, {sensitivity:'base'}));
  const cols = [['company','Company'],['name','Contact'],['title','Title'],['location','Location'],
    ['email','Email'],['phone','Phone'],['conn_sent','Conn req'],['dm_sent','DM'],['archived','Archived'],['notes','Status / notes']];
  document.getElementById('pane-demand').innerHTML = `
    <div class="filter"><input id="fDemand" placeholder="Filter demand…" value="${esc(FILT.demand)}">
      <div class="spacer"></div></div>
    <div class="section-h" style="margin-top:0">${syncNote(DATA._demandSync)}<span class="edit-hint">✎ click any cell to edit · tick-offs live in the LinkedIn tab's worklist — all saved back to the master sheet</span></div>
    <div class="table-wrap"><table><thead><tr>${cols.map(([k,l])=>`<th>${l}</th>`).join('')}</tr></thead>
    <tbody>${rows.slice(0,LIST_LIMIT.demand).map(r=>`<tr>
      <td><strong>${editEl('demand',r.id,'company',r.company||r.domain)}</strong>${r.linkedin?` <a href="${esc(safeHref(r.linkedin))}" target="_blank" rel="noopener" class="sub">in↗</a>`:''}</td>
      <td>${editEl('demand',r.id,'name',r.name)}</td><td>${editEl('demand',r.id,'title',r.title)}</td><td>${editEl('demand',r.id,'location',r.location)}</td>
      <td>${editEl('demand',r.id,'email',r.email)}</td>
      <td class="mono">${editEl('demand',r.id,'phone',r.phone)}</td>
      <td class="mono">${editEl('demand',r.id,'conn_sent',r.conn_sent)}</td>
      <td class="mono">${editEl('demand',r.id,'dm_sent',r.dm_sent)}</td>
      <td class="mono">${editEl('demand',r.id,'archived',r.archived)}</td>
      <td class="wrap">${editEl('demand',r.id,'notes',r.notes,'div')}</td></tr>`).join('')
      || `<tr><td colspan="${cols.length}" class="empty">No demand rows. Sync from the master sheet.</td></tr>`}${moreRow('demand',Math.min(rows.length,LIST_LIMIT.demand),rows.length,cols.length)}
    </tbody></table></div>`;
  document.getElementById('fDemand').oninput = e=>{ const p=e.target.selectionStart; FILT.demand=e.target.value; renderDemand(); refocus('fDemand',p); };
  bindLonglistEdits('pane-demand'); bindMore('pane-demand', renderDemand);
}

/* ---------- Contacts ---------- */
// Derive ONE primary contact per company (highest warmth, then most complete
// record). Contacts with no company are each their own primary. Nothing is
// deleted — non-primaries are "secondary" and live behind the Secondary tab.
function primaryContactIds(){
  const warmth={HOT:3,WARM:2,COOL:1,DNE:0};
  const score=c=>{ let s=(warmth[(c.warmth||'').toUpperCase()]||0)*100;
    ['name','title','email','phone','telegram','linkedin','context'].forEach(k=>{ if((c[k]||'').trim()) s+=1; }); return s; };
  const byCo={}, primary=new Set();
  DATA.contacts.forEach(c=>{ const k=(c.company||'').trim().toLowerCase();
    if(!k){ primary.add(c.id); return; } (byCo[k]=byCo[k]||[]).push(c); });
  Object.values(byCo).forEach(g=>{ g.sort((a,b)=>score(b)-score(a)); primary.add(g[0].id); });
  return primary;
}
function renderContacts(){
  const q = FILT.contacts.toLowerCase();
  const tier = FILT.contactTier || 'primary';
  const primaryIds = primaryContactIds();
  const pc = DATA.contacts.filter(c=>primaryIds.has(c.id)).length;
  const sc = DATA.contacts.length - pc;
  let rows = DATA.contacts.filter(c=>!q || [c.company,c.name,c.email,c.phone,c.telegram,c.category,c.context].some(v=>(v||'').toLowerCase().includes(q)));
  if(tier==='primary')   rows = rows.filter(c=>primaryIds.has(c.id));
  else if(tier==='secondary') rows = rows.filter(c=>!primaryIds.has(c.id));
  const order={HOT:0,WARM:1,COOL:2,DNE:3,'':4};
  if(tier==='primary') rows.sort((a,b)=>(order[(a.warmth||'').toUpperCase()]??4)-(order[(b.warmth||'').toUpperCase()]??4));
  else rows.sort((a,b)=>(a.company||'~').toLowerCase().localeCompare((b.company||'~').toLowerCase())
      || (order[(a.warmth||'').toUpperCase()]??4)-(order[(b.warmth||'').toUpperCase()]??4));
  const ACT='background:var(--ink);color:var(--on-ink);border-color:var(--ink)';
  document.getElementById('pane-contacts').innerHTML = `
    <div class="filter"><input id="fContacts" placeholder="Filter contacts…" value="${esc(FILT.contacts)}">
      <button class="btn btn-sm" id="ctPrimary" style="${tier==='primary'?ACT:''}">Primary · 1 per team (${pc})</button>
      <button class="btn btn-sm" id="ctSecondary" style="${tier==='secondary'?ACT:''}">Secondary (${sc})</button>
      <button class="btn btn-sm" id="ctAll" style="${tier==='all'?ACT:''}">All (${DATA.contacts.length})</button>
      <div class="spacer"></div><button class="btn btn-sm" data-new="contacts">+ Contact</button></div>
    <div class="table-wrap"><table><thead><tr>
      <th>Warmth</th><th>Company</th><th>Name</th><th>Title</th><th>Email</th><th>Phone</th><th>Telegram</th><th>Category</th><th>Context</th></tr></thead>
    <tbody>${rows.slice(0,400).map(c=>`<tr data-drawer="${esc(c.id)}" style="cursor:pointer">
      <td><span class="chip ${warmClass(c.warmth)}">${esc(c.warmth||'—')}</span></td>
      <td>${esc(c.company)}</td><td>${esc(c.name||'—')}</td><td>${esc(c.title||'')}</td>
      <td class="mono" style="font-size:11px">${esc(c.email||'')}</td>
      <td class="mono" style="font-size:11px">${esc(c.phone||'')}</td>
      <td class="mono" style="font-size:11px">${esc(c.telegram||'')}</td>
      <td>${catTag(c.category)}</td>
      <td style="max-width:260px;color:var(--faint)">${esc((c.context||'').slice(0,90))}</td></tr>`).join('')}
    </tbody></table></div>
    ${rows.length>400?`<div class="empty">Showing 400 of ${rows.length} — narrow the filter</div>`:''}`;
  document.getElementById('fContacts').oninput = e=>{ const p=e.target.selectionStart; FILT.contacts=e.target.value; renderContacts(); refocus('fContacts',p); };
  document.getElementById('ctPrimary').onclick = ()=>{ FILT.contactTier='primary'; renderContacts(); };
  document.getElementById('ctSecondary').onclick = ()=>{ FILT.contactTier='secondary'; renderContacts(); };
  document.getElementById('ctAll').onclick = ()=>{ FILT.contactTier='all'; renderContacts(); };
}

/* ---------- Finance — equity sponsors + debt financing ----------
   Capital-side counterparties for financing GPU clusters. They are ordinary
   contact records (same drawer, lookup and brain export) whose category is one
   of FIN_CATS; the legacy 'Financing / Capital' tag shows as Unclassified. */
const FIN_CATS = ['Equity Sponsor','Debt Financing','Downpayment Financing'];
const FIN_LEGACY = ['Financing / Capital'];
function isFinance(c){ return FIN_CATS.includes(c.category) || FIN_LEGACY.includes(c.category); }
function renderFinance(){
  const pane=document.getElementById('pane-finance'); if(!pane) return; loadDrive();
  const q=FILT.finance.toLowerCase(), type=FILT.financeType||'all';
  const all=DATA.contacts.filter(isFinance);
  const n=t=>t==='all'?all.length:t==='other'?all.filter(c=>!FIN_CATS.includes(c.category)).length:all.filter(c=>c.category===t).length;
  let rows=all.filter(c=>type==='all'||(type==='other'?!FIN_CATS.includes(c.category):c.category===type))
    .filter(c=>!q||[c.company,c.name,c.email,c.phone,c.title,c.context].some(v=>(v||'').toLowerCase().includes(q)));
  const order={HOT:0,WARM:1,COOL:2,DNE:3,'':4};
  rows.sort((a,b)=>(order[(a.warmth||'').toUpperCase()]??4)-(order[(b.warmth||'').toUpperCase()]??4)
    || (a.company||'~').toLowerCase().localeCompare((b.company||'~').toLowerCase()));
  const ACT='background:var(--ink);color:var(--on-ink);border-color:var(--ink)';
  const btn=(t,label)=>`<button class="btn btn-sm" data-fintype="${t}" style="${type===t?ACT:''}">${label} (${n(t)})</button>`;
  pane.innerHTML = `
    <div class="filter">${driveHeader('finance')}<input id="fFinance" placeholder="Filter financing contacts…" value="${esc(FILT.finance)}">
      ${btn('all','All')}${btn('Equity Sponsor','Equity Sponsors')}${btn('Debt Financing','Debt Financing')}${btn('Downpayment Financing','Downpayment')}
      ${n('other')?btn('other','Unclassified'):''}
      <div class="spacer"></div>
      <button class="btn btn-sm" data-new="contacts" data-cat="Equity Sponsor">+ Equity Sponsor</button>
      <button class="btn btn-sm" data-new="contacts" data-cat="Debt Financing">+ Debt Financing</button>
      <button class="btn btn-sm" data-new="contacts" data-cat="Downpayment Financing">+ Downpayment Financing</button></div>
    <div class="table-wrap"><table><thead><tr>
      <th>Type</th><th>Warmth</th><th>Company</th><th>Name</th><th>Title</th><th>Email</th><th>Phone</th><th>Last contact</th><th>Context</th></tr></thead>
    <tbody>${rows.map(c=>`<tr data-drawer="${esc(c.id)}" style="cursor:pointer">
      <td>${esc(c.category==='Debt Financing'?'Debt':c.category==='Equity Sponsor'?'Equity':c.category==='Downpayment Financing'?'Downpayment':c.category||'')}</td>
      <td><span class="chip ${warmClass(c.warmth)}">${esc(c.warmth||'—')}</span></td>
      <td>${esc(c.company||'')}</td><td>${esc(c.name||'—')}</td><td>${esc(c.title||'')}</td>
      <td class="mono" style="font-size:11px">${esc(c.email||'')}</td>
      <td class="mono" style="font-size:11px">${esc(c.phone||'')}</td>
      <td class="mono" style="font-size:11px">${esc(c.last_contact||'')}</td>
      <td style="max-width:320px;color:var(--faint)">${esc((c.context||'').slice(0,140))}</td></tr>`).join('')
      || `<tr><td colspan="9" class="empty">No finance contacts yet. Add an equity sponsor or a debt provider.</td></tr>`}
    </tbody></table></div>`;
  document.getElementById('fFinance').oninput=e=>{ const p=e.target.selectionStart; FILT.finance=e.target.value; renderFinance(); refocus('fFinance',p); };
  pane.querySelectorAll('[data-fintype]').forEach(b=>b.onclick=()=>{ FILT.financeType=b.dataset.fintype; renderFinance(); });
}

/* ---------- DeskaaS — desk-as-a-service provider accounts ----------
   Clouds / GPU providers whose deal desk we run (e.g. a GPU cloud without its own sales team). The pitch is desk OPERATIONS, not lead-gen: providers already
   have their own backlog, so we sell them the desk itself — intake, matching,
   pricing, contracts, source protection, execution — run as a service. They
   stay operator + merchant of record and keep all service revenue above bare
   metal; SCD earns a desk fee. Ordinary contact records flagged deskaas so an
   account can also carry a Supply category. */
function isDeskaas(c){ return c.deskaas===true || c.deskaas==='yes'; }
function renderDeskAAS(){
  const pane=document.getElementById('pane-deskaas'); if(!pane) return;
  const q=(FILT.deskaas||'').toLowerCase();
  let rows=DATA.contacts.filter(isDeskaas)
    .filter(c=>!q||[c.company,c.name,c.email,c.phone,c.title,c.context].some(v=>(v||'').toLowerCase().includes(q)));
  const order={HOT:0,WARM:1,COOL:2,DNE:3,'':4};
  rows.sort((a,b)=>(order[(a.warmth||'').toUpperCase()]??4)-(order[(b.warmth||'').toUpperCase()]??4)
    || (a.company||'~').toLowerCase().localeCompare((b.company||'~').toLowerCase()));
  loadDrive();
  const dAccts=workingAccounts('deskaas');
  pane.innerHTML = pipelineBoard('deskaas', dAccts, acctKCard('deskaas')) + `
    <div class="filter">${driveHeader('deskaas')}<input id="fDeskaas" placeholder="Filter DeskaaS accounts…" value="${esc(FILT.deskaas)}">
      <div class="spacer"></div>
      <button class="btn btn-sm" data-new="contacts" data-deskaas="1">+ DeskaaS account</button></div>
    <div class="table-wrap"><table><thead><tr>
      <th>Warmth</th><th>Company</th><th>Drive</th><th>Name</th><th>Title</th><th>Email</th><th>Phone</th><th>Last contact</th><th>Context</th></tr></thead>
    <tbody>${rows.map(c=>{ const df=driveFolderFor('deskaas',c.company); return `<tr data-drawer="${esc(c.id)}" style="cursor:pointer">
      <td><span class="chip ${warmClass(c.warmth)}">${esc(c.warmth||'—')}</span></td>
      <td>${esc(c.company||'')}</td><td>${df?`<a class="chip link" href="${esc(df.url)}" target="_blank" rel="noopener">📁</a>`:''}</td><td>${esc(c.name||'—')}</td><td>${esc(c.title||'')}</td>
      <td class="mono" style="font-size:11px">${esc(c.email||'')}</td>
      <td class="mono" style="font-size:11px">${esc(c.phone||'')}</td>
      <td class="mono" style="font-size:11px">${esc(c.last_contact||'')}</td>
      <td style="max-width:320px;color:var(--faint)">${esc((c.context||'').slice(0,140))}</td></tr>`; }).join('')
      || `<tr><td colspan="9" class="empty">No DeskaaS accounts yet. Flag an operator you run a deal desk for (tick “DeskaaS account” on their contact).</td></tr>`}
    </tbody></table></div>`;
  bindAccountCards(pane); wirePipeDnD(pane,'deskaas',renderDeskAAS); fetchAcctSummaries('deskaas', dAccts, renderDeskAAS);
  document.getElementById('fDeskaas').oninput=e=>{ const p=e.target.selectionStart; FILT.deskaas=e.target.value; renderDeskAAS(); refocus('fDeskaas',p); };
}

/* ---------- Working tabs: Supplier · Customer (+ Drive folders for all five) ----------
   Account = a company we actively work with: it has a sub-folder in the desk's Drive
   category folder (01-Supplier, 02-Customer, 03-DeskaaS, 04-Broker, 05-Financing — listed by
   scripts/conversation_sync.py into /api/drive-folders) or a HOT/WARM contact. Every card
   opens an account drawer with the all-channel timeline across its contacts. */
const WT = {
  supplier:{label:'Supplier', drive:'supplier', cats:['Supplier','Supply','GPU Supplier','Colo'], newCat:'Supplier'},
  customer:{label:'Customer', drive:'customer', cats:['Customer','Demand','Customer / Demand','Lead'], newCat:'Customer'},
  deskaas:{label:'DeskaaS', drive:'deskaas'}, finance:{label:'Financing', drive:'financing'}, brokers:{label:'Broker', drive:'broker'},
};
let DRIVE = null;
function loadDrive(){
  if(DRIVE!==null) return;
  DRIVE = {categories:{}};
  fetch('/api/drive-folders').then(r=>r.ok?r.json():null).then(d=>{ if(d&&d.categories){ DRIVE=d; renderAll(); } }).catch(()=>{});
}
// Memoized: the pipeline boards compare company names pairwise (sameCo) thousands of
// times per render, and the regex chain was ~half of a full renderAll.
const NORMCO_MEMO = new Map();
function normCo(x){ const k=String(x||''); let v=NORMCO_MEMO.get(k); if(v!==undefined) return v;
  v=k.toLowerCase().replace(/^\s*\d{1,2}\s*[-–.)]\s*/,'').replace(/\(.*?\)/g,'').replace(/\.(com|ai|at|io|xyz|net|co|ch|de|space|inc)\b/g,'')
  .replace(/\b(inc|ltd|gmbh|ag|llc|corp|sa)\b/g,'').replace(/[^a-z0-9]/g,'');
  if(NORMCO_MEMO.size>20000) NORMCO_MEMO.clear(); NORMCO_MEMO.set(k,v); return v; }
/* Drive sub-folders are ordered with a "01-" ordinal prefix (01-Example Supplier …);
   strip it for the card label so a folder tile collapses onto its plain-name tile. */
function acctName(s){ return String(s||'').replace(/^\s*\d{1,2}\s*[-–.)]\s*/,'').trim(); }
function sameCo(a,b){ a=normCo(a); b=normCo(b); if(!a||!b) return false;
  return a===b || (a.length>=4&&b.length>=4&&(a.startsWith(b)||b.startsWith(a))); }
function driveFolderFor(kind, name){
  const cat=(DRIVE&&DRIVE.categories&&DRIVE.categories[(WT[kind]||{}).drive])||{};
  return (cat.folders||[]).find(f=>sameCo(f.name,name));
}
function driveFolderAnywhere(name){
  for(const cat of Object.values((DRIVE&&DRIVE.categories)||{})){
    const f=(cat.folders||[]).find(f=>sameCo(acctName(f.name),name)); if(f) return f; }
  return null;
}
function driveCatUrl(kind){ const c=DRIVE&&DRIVE.categories&&DRIVE.categories[(WT[kind]||{}).drive]; return c&&c.url; }
function catTag(cat){
  const c=String(cat||''); if(!c) return '';
  const k=/supp|colo/i.test(c)?'sup':/cust|demand|lead/i.test(c)?'cus':/financ|equity|debt/i.test(c)?'fin':/broker/i.test(c)?'brk':'';
  return `<span class="cat-tag ${k}">${esc(c)}</span>`;
}
/* A DeskaaS account (we run its desk) is never a customer of the desk, even
   when it is the buyer on a deal (for example buying hardware from a supplier). Supply/
   Customer CRM categories are too noisy to use for this (a buyer can be tagged Supply). */
function notACustomer(company){
  return DATA.contacts.some(c=>c.company&&sameCo(c.company,company)&&isDeskaas(c));
}
function workingAccounts(kind){
  const cfg=WT[kind]; if(!cfg||(!cfg.cats&&kind!=='deskaas')) return [];
  const inCat=kind==='deskaas'?DATA.contacts.filter(isDeskaas):DATA.contacts.filter(c=>cfg.cats.includes(c.category));
  const accts=[];
  // the pipeline record's name wins over a Drive folder's ("Example Cloud", not "examplecloud.ai")
  const add=(name,folder)=>{ const r=pipeRec(kind,name); if(r&&r.name) name=r.name;
    let a=accts.find(x=>sameCo(x.name,name)); if(!a){ a={name,folder:null,contacts:[]}; accts.push(a);} if(folder&&!a.folder) a.folder=folder; return a; };
  const cat=(DRIVE&&DRIVE.categories&&DRIVE.categories[cfg.drive])||{};
  (cat.folders||[]).forEach(f=>add(acctName(f.name),f));
  const warm=kind==='deskaas' ? /./ : FILT[kind+'Warm'] ? /HOT|WARM/i : /HOT/i;
  inCat.filter(c=>c.company&&(warm.test(c.warmth||'-'))).forEach(c=>add(c.company));
  (DATA.accounts||[]).filter(r=>r.kind===kind&&r.name).forEach(r=>add(r.name));   // anything already in the pipeline
  if(kind==='customer') (DATA.deals||[]).filter(d=>d.customer&&!/Lost/.test(d.stage||'')&&!notACustomer(d.customer)).forEach(d=>add(d.customer));  // → "Deal" column
  // A folder filed under another category still belongs on the tile (e.g. a DeskaaS
  // folder that is also a supplier); then drop accounts removed from this board by hand.
  accts.forEach(a=>{ if(!a.folder) a.folder=driveFolderAnywhere(a.name); });
  for(let i=accts.length-1;i>=0;i--){ const r=pipeRec(kind,accts[i].name); if(r&&r.removed) accts.splice(i,1); }
  accts.forEach(a=>{ const pin=String((pipeRec(kind,a.name)||{}).contact_ids||'').split(',').map(x=>x.trim()).filter(Boolean);
    // contact_ids pins the tile's people (name matching pulls in look-alikes: Acme ≠ AcmeMath)
    a.contacts=pin.length ? DATA.contacts.filter(c=>pin.includes(c.id)) : DATA.contacts.filter(c=>c.company&&sameCo(c.company,a.name));
    const w=a.contacts.map(c=>(c.warmth||'').toUpperCase());
    a.warmth=w.includes('HOT')?'HOT':w.includes('WARM')?'WARM':w.includes('COOL')?'COOL':(w.find(Boolean)||'');
    a.last=a.contacts.map(c=>c.last_contact||'').sort().pop()||''; });
  const ord={HOT:0,WARM:1,COOL:2};
  return accts.sort((x,y)=>(!!y.folder-!!x.folder)||((ord[x.warmth]??3)-(ord[y.warmth]??3))||x.name.localeCompare(y.name));
}
const ACCT_CONVOS={};
function accountCard(kind,a){
  const cv=ACCT_CONVOS[kind+':'+a.name];
  const last=a.last||(cv&&cv.items&&cv.items[0]?cv.items[0].date.slice(0,10):'');
  const neg=cv&&cv.negotiations&&cv.negotiations[0];
  return `<div class="wt-card" data-acct="${esc(kind)}|${esc(a.name)}">
    <div class="bk-head"><b>${esc(a.name)}</b>${a.warmth?`<span class="chip ${warmClass(a.warmth)}">${esc(a.warmth)}</span>`:''}</div>
    ${neg?`<div style="margin-top:6px"><span class="chip cool">${esc(String(neg.stage||neg.status||'').slice(0,28))}</span> <span style="color:var(--muted)">${esc((neg.summary||'').slice(0,120))}${(neg.summary||'').length>120?'…':''}</span></div>`:''}
    <div class="wt-people">${a.contacts.slice(0,4).map(c=>esc(c.name||c.email||'')).join(' · ')||'<i>no contact on file</i>'}${a.contacts.length>4?` +${a.contacts.length-4}`:''}</div>
    <div class="bk-links">${a.folder?`<a class="chip link" href="${esc(a.folder.url)}" target="_blank" rel="noopener">📁 Drive</a>`:''}</div>
    <div class="bk-foot mono"><span>${last?'last '+esc(last):''}${cv&&cv.total?` · ${cv.total} msgs`:''}</span></div>
  </div>`;
}
// Addresses whose mail belongs on this tile: its people's e-mails plus any extra
// addresses / company domains pinned on the pipeline record ("x@corp.ai, @corp.ai").
function acctEmails(kind,a){
  // a bare "@corp.ai" works as a domain: the server matches mail on any address's domain
  const extra=String((pipeRec(kind,a.name)||{}).emails||'').split(',').map(x=>x.trim()).filter(Boolean);
  // a contact who only introduces the account (c.via, e.g. a broker) counts by exact address
  return [...new Set(a.contacts.filter(c=>c.email).map(c=>(c.via?'=':'')+c.email).concat(extra))].join(',');
}
function fetchAcctSummaries(kind, accts, rerender){
  const todo=accts.filter(a=>!ACCT_CONVOS[kind+':'+a.name]).slice(0,120);
  if(!todo.length) return;
  todo.forEach(a=>ACCT_CONVOS[kind+':'+a.name]={total:0});
  const accounts=todo.map(a=>({key:a.name, company:a.name, email:acctEmails(kind,a), aliases:(pipeRec(kind,a.name)||{}).aliases||''}));
  fetch('/api/conversations/summary?'+new URLSearchParams({accounts:JSON.stringify(accounts)}))
    .then(r=>r.ok?r.json():null).then(d=>{ if(!d||!d.accounts) return;
      Object.entries(d.accounts).forEach(([name,v])=>{ ACCT_CONVOS[kind+':'+name]={total:v.total,
        items:v.last?[{date:v.last}]:[], negotiations:v.negotiation?[v.negotiation]:[]}; });
      (rerender||(()=>renderWorkingTab(kind)))(); }).catch(()=>{});
}
function fetchAcctConvos(kind,a,after){
  const key=kind+':'+a.name; if(ACCT_CONVOS[key]) return;
  ACCT_CONVOS[key]={total:0};
  fetch('/api/conversations?'+new URLSearchParams({email:acctEmails(kind,a),company:a.name,aliases:(pipeRec(kind,a.name)||{}).aliases||''}))
    .then(r=>r.ok?r.json():null).then(d=>{ if(d){ ACCT_CONVOS[key]=d; after&&after(); } }).catch(()=>{});
}
function driveHeader(kind){
  const u=driveCatUrl(kind);
  return u?`<a class="chip link" href="${esc(u)}" target="_blank" rel="noopener">📁 Drive · ${esc(WT[kind].label)} folder</a>`:'';
}
function renderWorkingTab(kind){
  const pane=document.getElementById('pane-'+kind); if(!pane) return; loadDrive();
  const cfg=WT[kind], q=(FILT[kind]||'').toLowerCase();
  const accts=workingAccounts(kind).filter(a=>!q||[a.name].concat(a.contacts.map(c=>c.name+' '+c.email)).some(v=>(v||'').toLowerCase().includes(q)));
  const all=DATA.contacts.filter(c=>cfg.cats.includes(c.category))
    .filter(c=>!q||[c.company,c.name,c.email,c.title,c.context].some(v=>(v||'').toLowerCase().includes(q)));
  pane.innerHTML=`
    <div class="wt-head">${driveHeader(kind)}
      <input id="f_${kind}" placeholder="Filter ${esc(cfg.label.toLowerCase())} accounts…" value="${esc(FILT[kind]||'')}" style="max-width:260px">
      <button class="btn btn-sm" id="wtWarm_${kind}" style="${FILT[kind+'Warm']?'background:var(--ink);color:var(--on-ink);border-color:var(--ink)':''}">${FILT[kind+'Warm']?'Hide':'Show'} WARM accounts</button>
      <span style="color:var(--faint);font-size:11px">Active = Drive folder or HOT contact${FILT[kind+'Warm']?' or WARM':''}</span>
      <div class="spacer" style="flex:1"></div>
      <button class="btn btn-sm" data-new="contacts" data-cat="${esc(cfg.newCat)}">+ ${esc(cfg.label)} contact</button></div>
    ${pipelineBoard(kind, accts, acctKCard(kind))}
    <details class="wt-all"><summary class="section-h" style="cursor:pointer">All ${esc(cfg.label.toLowerCase())} contacts (${all.length})</summary>
    <div class="table-wrap"><table><thead><tr><th>Warmth</th><th>Company</th><th>Name</th><th>Title</th><th>Email</th><th>Category</th><th>Last contact</th></tr></thead>
    <tbody>${all.slice(0,400).map(c=>`<tr data-drawer="${esc(c.id)}" style="cursor:pointer">
      <td><span class="chip ${warmClass(c.warmth)}">${esc(c.warmth||'—')}</span></td><td>${esc(c.company||'')}</td>
      <td>${esc(c.name||'—')}</td><td>${esc(c.title||'')}</td><td class="mono" style="font-size:11px">${esc(c.email||'')}</td>
      <td>${catTag(c.category)}</td><td class="mono" style="font-size:11px">${esc(c.last_contact||'')}</td></tr>`).join('')}</tbody></table></div></details>`;
  document.getElementById('f_'+kind).oninput=e=>{ const p=e.target.selectionStart; FILT[kind]=e.target.value; renderWorkingTab(kind); refocus('f_'+kind,p); };
  document.getElementById('wtWarm_'+kind).onclick=()=>{ FILT[kind+'Warm']=!FILT[kind+'Warm']; renderWorkingTab(kind); };
  bindAccountCards(pane); wirePipeDnD(pane, kind, ()=>renderWorkingTab(kind));
  fetchAcctSummaries(kind, accts);
}
function bindAccountCards(root){
  root.querySelectorAll('[data-acct]').forEach(card=>card.onclick=ev=>{
    if(ev.target.closest('a,button')) return;
    drawerId='acct:'+card.dataset.acct; CONVO_FILTER='all'; renderDrawer();
    document.getElementById('drawer').classList.add('show');
  });
}
function renderAccountDrawer(){
  const [kind,name]=String(drawerId).slice(5).split('|');
  const a=(workingAccounts(kind).find(x=>x.name===name))||{name,contacts:DATA.contacts.filter(c=>sameCo(c.company,name)),folder:driveFolderFor(kind,name)};
  const pseudo={id:drawerId, company:name, _emails:a.contacts.map(c=>c.email).filter(Boolean).join(',')};
  document.getElementById('drawer').innerHTML=`
    <div class="drawer-head"><div><div class="drawer-name">${esc(name)}</div>
      <div class="drawer-sub">${esc((WT[kind]||{}).label||'')} account · ${a.contacts.length} contact${a.contacts.length===1?'':'s'}</div></div>
      <button class="btn btn-sm" id="dwClose">✕</button></div>
    <div class="drawer-row">${a.folder?`<a class="chip link" href="${esc(a.folder.url)}" target="_blank" rel="noopener">📁 Drive folder</a>`:'<span class="chip cool">no Drive folder</span>'}</div>
    <div class="bk-cts" style="font-size:12px">${a.contacts.map(c=>`<div data-drawer="${esc(c.id)}" style="cursor:pointer"><b>${esc(c.name||'—')}</b>${c.title?` · ${esc(c.title)}`:''}${c.email?` · <span class="mono">${esc(c.email)}</span>`:''} ${catTag(c.category)}</div>`).join('')}</div>
    ${PIPES[kind]?`<div class="drawer-row" style="margin-top:10px;gap:8px;align-items:center">
      <span class="section-h" style="margin:0">Stage</span>
      <select id="dwStage">${PIPES[kind].map(st=>`<option ${pipeStage(kind,name)===st?'selected':''}>${esc(st)}</option>`).join('')}</select></div>
      <div class="drawer-row" style="gap:8px"><input id="dwNext" placeholder="Next step…" value="${esc((pipeRec(kind,name)||{}).next_step||'')}" style="flex:1"></div>`:''}
    <div class="drawer-actions"><button class="btn btn-primary btn-sm" id="dwLog">+ Log activity</button></div>
    <div id="dwNeg"></div>
    ${pipeRec(kind,name)?historyBlock('accounts',pipeRec(kind,name).id):''}
    <div class="section-h" style="margin-top:16px">Timeline — ${esc(name)} · email · Slack · meetings</div>
    <div class="drawer-tl" id="dwTimeline">${contactTimeline(pseudo)}</div>`;
  document.getElementById('dwClose').onclick=closeDrawer;
  document.getElementById('dwLog').onclick=()=>openForm('activity',null,{company:name,contact:(a.contacts[0]||{}).name||''});
  const sel=document.getElementById('dwStage'); if(sel) sel.onchange=()=>{ setPipe(kind,name,{stage:sel.value}); renderAll(); };
  const nx=document.getElementById('dwNext'); if(nx) nx.onchange=()=>{ setPipe(kind,name,{next_step:nx.value.trim()}); renderAll(); };
  loadHistory(document.getElementById('drawer'));
  loadConvos(pseudo);
}
/* CRM = Contacts (tagged by category) + the Supply / Demand long-lists, one tab. */
let CRM_VIEW='contacts';
function renderCRMSwitch(){
  const sw=document.getElementById('crmSwitch'); if(!sw) return;
  const ACT='background:var(--ink);color:var(--on-ink);border-color:var(--ink)';
  const n={contacts:DATA.contacts.length, supply:(DATA.supply||[]).length, demand:(DATA.demand||[]).length};
  sw.innerHTML=[['contacts','Contacts'],['supply','Supply long-list'],['demand','Demand long-list']]
    .map(([k,l])=>`<button class="btn btn-sm" data-crmv="${k}" style="${CRM_VIEW===k?ACT:''}">${l} (${n[k]})</button>`).join('');
  ['contacts','supply','demand'].forEach(k=>{ const el=document.getElementById('pane-'+k); if(el) el.classList.toggle('active',CRM_VIEW===k); });
  sw.querySelectorAll('[data-crmv]').forEach(b=>b.onclick=()=>{ CRM_VIEW=b.dataset.crmv; renderCRMSwitch(); });
}

/* ---------- CRM Overview — how many counterparties am I actually in touch with ----------
   One row per board (Supplier · Customer · DeskaaS · Broker · Financing): the live
   accounts (not Archive), bucketed by last real touch = newest of the contacts'
   last_contact, the broker's last_interaction and the synced mail/Slack/meeting history. */
const OV_KINDS=[['supplier','Suppliers'],['customer','Customers'],['deskaas','DeskaaS'],['brokers','Brokers'],['finance','Financing']];
const OV_BUCKETS=[[14,'≤ 14 days'],[30,'15–30 days'],[90,'31–90 days'],[Infinity,'older / never']];
let OV_OPEN='';
function ovAccounts(kind){
  if(kind==='brokers') return (DATA.brokers||[]).filter(b=>b.name&&!b.removed).map(b=>{ const cv=BROKER_CONVOS[b.id];
    return {name:b.name, stage:pipeStage('brokers',b.name), last:[b.last_interaction||'', cv&&cv.items&&cv.items[0]?cv.items[0].date.slice(0,10):''].sort().pop()}; });
  let accts;
  if(kind==='finance'){ const by={};
    DATA.contacts.filter(c=>isFinance(c)&&c.company).forEach(c=>{ const k=normCo(c.company); (by[k]=by[k]||{name:c.company,contacts:[]}).contacts.push(c); });
    accts=Object.values(by).map(a=>Object.assign(a,{last:a.contacts.map(c=>c.last_contact||'').sort().pop()||''}));
  } else accts=workingAccounts(kind);
  return accts.map(a=>{ const cv=ACCT_CONVOS[kind+':'+a.name];
    return {name:a.name, contacts:a.contacts, stage:PIPES[kind]?pipeStage(kind,a.name):(a.contacts[0]||{}).category||'',
      last:[a.last||'', cv&&cv.items&&cv.items[0]?cv.items[0].date.slice(0,10):''].sort().pop()}; })
    .filter(a=>a.stage!=='Archive');
}
function ovBucket(last){ const d=last?daysSince(last):Infinity; return OV_BUCKETS.findIndex(([n])=>d<=n); }
function renderCRMOverview(){
  const pane=document.getElementById('pane-crmoverview'); if(!pane) return; loadDrive();
  const rows=OV_KINDS.map(([k,label])=>{ const a=ovAccounts(k); const b=OV_BUCKETS.map(()=>[]);
    a.forEach(x=>b[ovBucket(x.last)].push(x)); return {k,label,all:a,b}; });
  const tot=i=>rows.reduce((s,r)=>s+r.b[i].length,0);
  const live=rows.reduce((s,r)=>s+r.b[0].length+r.b[1].length,0);
  const cell=(r,i)=>`<td class="mono" style="text-align:right;cursor:pointer" data-ov="${r.k}:${i}">${r.b[i].length||'·'}</td>`;
  const open=OV_OPEN&&(()=>{ const [k,i]=OV_OPEN.split(':'); const r=rows.find(x=>x.k===k); if(!r) return '';
    const list=(i==='all'?r.all:r.b[+i]).slice().sort((x,y)=>(y.last||'').localeCompare(x.last||''));
    return `<div class="section-h" style="margin-top:18px">${esc(r.label)} · ${i==='all'?'all live':esc(OV_BUCKETS[+i][1])} (${list.length})</div>
      <div class="table-wrap"><table><thead><tr><th>Account</th><th>Stage</th><th>Last touch</th></tr></thead><tbody>
      ${list.map(x=>`<tr data-ovgo="${r.k}" style="cursor:pointer"><td>${esc(x.name)}</td><td>${esc(x.stage||'')}</td><td class="mono" style="font-size:11px">${esc(x.last||'—')}</td></tr>`).join('')}
      </tbody></table></div>`; })();
  // compact outreach summary; the full dashboard is CRM › Outreach (/linkedin)
  if(!OUT && !OUT_ERR && !pane.dataset.outReq){ pane.dataset.outReq='1'; loadOutreach(()=>{ if(pane.classList.contains('active')) renderCRMOverview(); }); }
  const ok=OUT&&OUT.kpi, ovOut=ok?`<div class="ov-out" id="ovOut" title="Open the outreach dashboard">
      <div><div class="k">Outreach today</div><div class="v">${ok.new_today}<span style="color:var(--faint);font-size:12px"> / ${OUT.targets.new} new</span></div></div>
      <div><div class="v">${ok.fu_today}<span style="color:var(--faint);font-size:12px"> / ${OUT.targets.followups} follow-ups</span></div><div class="k">${ok.due_today} due</div></div>
      <div><div class="k">LinkedIn acceptance · 30 d</div><div class="v">${outPct(ok.li_30d.acc_rate)}</div></div>
      <div><div class="k">Reply rate LI / email · 30 d</div><div class="v">${outPct(ok.li_30d.reply_rate)} / ${outPct(ok.email_30d.reply_rate)}</div></div>
      <div><div class="k">Added today · cust / supp</div><div class="v">${ok.research_today.customer} / ${ok.research_today.supplier}</div></div>
      <div class="spacer" style="flex:1"></div><span class="btn btn-sm">Open outreach →</span></div>`:'';
  pane.innerHTML=`${ovOut}
    <div class="stats" style="margin-bottom:14px">${rows.map(r=>`<div class="stat"><div class="stat-label">${esc(r.label)} in touch</div>
      <div class="stat-val">${r.b[0].length+r.b[1].length}</div><div class="stat-sub">last 30 days · ${r.all.length} live on board</div></div>`).join('')}</div>
    <div class="table-wrap"><table><thead><tr><th>Board</th>${OV_BUCKETS.map(([,l])=>`<th style="text-align:right">${l}</th>`).join('')}<th style="text-align:right">Live</th></tr></thead>
    <tbody>${rows.map(r=>`<tr><td><b>${esc(r.label)}</b></td>${OV_BUCKETS.map((_,i)=>cell(r,i)).join('')}
      <td class="mono" style="text-align:right;cursor:pointer" data-ov="${r.k}:all"><b>${r.all.length}</b></td></tr>`).join('')}
      <tr><td><b>Total</b></td>${OV_BUCKETS.map((_,i)=>`<td class="mono" style="text-align:right"><b>${tot(i)}</b></td>`).join('')}
      <td class="mono" style="text-align:right"><b>${rows.reduce((s,r)=>s+r.all.length,0)}</b></td></tr></tbody></table></div>
    <div style="color:var(--faint);font-size:11px;margin-top:6px">In touch = ${live} accounts with an email, Slack, meeting or logged contact in the last 30 days. Live = on a board and not archived. Click a number for the list.</div>
    ${open||''}`;
  pane.querySelectorAll('[data-ov]').forEach(td=>td.onclick=()=>{ OV_OPEN=OV_OPEN===td.dataset.ov?'':td.dataset.ov; renderCRMOverview(); });
  pane.querySelectorAll('[data-ovgo]').forEach(tr=>tr.onclick=()=>switchTab(tr.dataset.ovgo));
  const oo=document.getElementById('ovOut'); if(oo) oo.onclick=()=>switchTab('linkedin');
  // pull the synced conversation history so "last touch" is not only the hand-kept field
  const rr=()=>{ if(pane.classList.contains('active')) renderCRMOverview(); };
  ['supplier','customer','deskaas'].forEach(k=>fetchAcctSummaries(k, workingAccounts(k), rr));
  const fin={}; DATA.contacts.filter(c=>isFinance(c)&&c.company).forEach(c=>{ const k=normCo(c.company); (fin[k]=fin[k]||{name:c.company,contacts:[]}).contacts.push(c); });
  fetchAcctSummaries('finance', Object.values(fin), rr);
  const bt=(DATA.brokers||[]).filter(b=>!BROKER_CONVOS[b.id]);
  if(bt.length){ bt.forEach(b=>BROKER_CONVOS[b.id]={total:0});
    fetch('/api/conversations/summary?'+new URLSearchParams({accounts:JSON.stringify(bt.map(b=>({key:b.id, company:b.name||'', aliases:b.aliases||'',
      email:brokerContacts(b).map(c=>c.email).filter(Boolean).join(',')})))}))
      .then(r=>r.ok?r.json():null).then(d=>{ if(!d||!d.accounts) return;
        Object.entries(d.accounts).forEach(([id,v])=>{ BROKER_CONVOS[id]={total:v.total, items:v.last?[{date:v.last}]:[]}; }); rr(); }).catch(()=>{}); }
}

/* ---------- Account pipelines (Deals-style boards) ----------
   Supplier → Referral Agreement signed · Customer → Deal · DeskaaS → DeskaaS Agreement
   signed · Broker → Co-brokerage agreement signed. Stage lives in DATA.accounts
   ({id:kind::normalised-name, kind, name, stage, next_step}); brokers keep it on the
   broker record. Dropping a customer on "Deal" opens a pre-filled deal if none exists. */
const PIPES = {
  supplier:['Initial conversation','Capacity qualified','NDA signed','Dataroom created (MSA, SLA)','Referral agreement sent','Referral Agreement signed','Active supplier','Archive'],
  customer:['Initial conversation','Requirements qualified','Proposal / quote sent','LOI signed','Deal','Archive'],
  deskaas:['Initial conversation','Terms discussed','Agreement drafted','Sent for signature','DeskaaS Agreement signed','Archive'],
  brokers:['Initial conversation','Terms discussed','Agreement drafted','Sent for signature','Co-brokerage agreement signed'],
};
const PIPE_PILL = ['qual','match','terms','nego','won','lost'];
const BROKER_STAGE_MAP = {'Signed':'Co-brokerage agreement signed','Active deals':'Co-brokerage agreement signed'};
function pipeId(kind,name){ return kind+'::'+normCo(name); }
function pipeRec(kind,name){ return (DATA.accounts||[]).find(r=>r.id===pipeId(kind,name)); }
function pipeStage(kind,name){
  const st=PIPES[kind]; if(kind==='brokers'){ const b=(DATA.brokers||[]).find(x=>x.name===name);
    const v=b&&(BROKER_STAGE_MAP[b.stage]||b.stage); return st.includes(v)?v:st[0]; }
  const r=pipeRec(kind,name); if(r&&r.stage==='Archive'&&st.includes('Archive')) return 'Archive';  // parked by hand — wins over a live deal
  if(kind==='customer'&&!notACustomer(name)&&(DATA.deals||[]).some(d=>sameCo(d.customer,name)&&!/Lost/.test(d.stage||''))) return 'Deal';  // a live deal = finish line
  if(r&&st.includes(r.stage)) return r.stage;
  return st[0];
}
function setPipe(kind,name,patch){
  if(patch && patch.stage && !patch._why && pipeStage(kind,name)!==patch.stage){ const w=askWhy(name+': '+pipeStage(kind,name)+' → '+patch.stage); if(w) patch=Object.assign({},patch,{_why:w}); }
  if(kind==='brokers'){ const b=(DATA.brokers||[]).find(x=>x.name===name); if(!b) return;
    Object.assign(b,patch); recordOp({type:'upsert',collection:'brokers',row:b}); }
  else { DATA.accounts=DATA.accounts||[]; let r=pipeRec(kind,name);
    if(!r){ r={id:pipeId(kind,name),kind,name}; DATA.accounts.push(r); }
    Object.assign(r,patch,{updated:today()}); recordOp({type:'upsert',collection:'accounts',row:r}); }
  persist();
  if(kind==='customer'&&patch.stage==='Deal'&&!(DATA.deals||[]).some(d=>sameCo(d.customer,name))){
    toast('Create the deal for '+name,'ok'); openForm('deals',null,{customer:name,stage:'Qualification'}); }
}
function pipelineBoard(kind, accts, cardFn){
  const st=PIPES[kind];
  return `<div class="kanban" data-pkind="${kind}">${st.map((stage,i)=>{
    const col=accts.filter(a=>pipeStage(kind,a.name)===stage);
    return `<div class="kcol"><div class="kcol-head"><span class="pill ${PIPE_PILL[i]||'qual'}" data-board="${esc(kind)}" data-stage="${esc(stage)}"${EDITING?' contenteditable="true"':''}>${esc(stageLabel(kind,stage))}</span>
      <span class="kcol-sum">${col.length}</span></div>
      <div class="kcol-body" data-stage="${esc(stage)}">${col.map(cardFn).join('')||'<div class="kempty">—</div>'}</div></div>`;
  }).join('')}</div>`;
}
function wirePipeDnD(root, kind, rerender){
  let drag=null;
  root.querySelectorAll('.kanban .kcard[data-pname]').forEach(c=>{
    c.addEventListener('dragstart',e=>{ drag=c.dataset.pname; c.classList.add('dragging'); if(e.dataTransfer) e.dataTransfer.effectAllowed='move'; });
    c.addEventListener('dragend',()=>{ c.classList.remove('dragging'); root.querySelectorAll('.kcol-body.over').forEach(x=>x.classList.remove('over')); });
  });
  root.querySelectorAll('.kanban .kcol-body').forEach(col=>{
    col.addEventListener('dragover',e=>{ e.preventDefault(); col.classList.add('over'); });
    col.addEventListener('dragleave',()=>col.classList.remove('over'));
    col.addEventListener('drop',e=>{ e.preventDefault(); col.classList.remove('over');
      const name=drag; drag=null; if(!name) return; const stage=col.dataset.stage;
      if(pipeStage(kind,name)!==stage){ setPipe(kind,name,{stage}); rerender(); toast(name+' → '+stage,'ok'); } });
  });
}
function acctKCard(kind){ return a=>{
  const cv=ACCT_CONVOS[kind+':'+a.name];
  const last=a.last||(cv&&cv.items&&cv.items[0]?cv.items[0].date.slice(0,10):'');
  const neg=cv&&cv.negotiations&&cv.negotiations[0];
  const rec=pipeRec(kind,a.name);
  return `<div class="kcard" draggable="true" data-pname="${esc(a.name)}" data-acct="${esc(kind)}|${esc(a.name)}">
    <div class="kcard-t">${esc(a.name)} ${a.warmth?`<span class="chip ${warmClass(a.warmth)}" style="float:right">${esc(a.warmth)}</span>`:''}</div>
    <div class="kcard-who">${a.contacts.slice(0,3).map(c=>esc(c.name||c.email||'')).join(' · ')||'<i style="color:var(--faint)">no contact on file</i>'}${a.contacts.length>3?` +${a.contacts.length-3}`:''}</div>
    ${rec&&rec.next_step?`<div class="tl-next" style="margin-bottom:6px">→ ${esc(rec.next_step)}</div>`:
      neg?`<div style="font-size:11px;color:var(--muted);margin-bottom:6px">${esc((neg.summary||'').slice(0,110))}${(neg.summary||'').length>110?'…':''}</div>`:''}
    <div class="kcard-meta">${a.folder?`<a class="chip link" href="${esc(a.folder.url)}" target="_blank" rel="noopener">📁 Drive</a>`:''}</div>
    <div class="kcard-foot"><span class="kmeta mono">${last?esc(last):''}</span><span class="kmeta mono">${cv&&cv.total?cv.total+' msgs':''}</span></div>
  </div>`; }; }

/* ---------- Brokers — co-brokerage partner pipeline ----------
   Peer brokers we co-broker with (other brokerages): from the
   first conversation to a signed co-brokerage agreement and live deals. Default
   economics are 40/40/20 of the aggregate deal fee — 40% SCD · 40% partner broker ·
   20% to whichever party does the operational/execution work (reverts to 50/50
   when there is no separate execution party). */
const BROKER_STAGES = ['Initial conversation','Terms discussed','Agreement drafted','Sent for signature','Signed','Active deals'];
const AGREEMENT_STATES = ['','not started','draft','sent for signature','signed','countersigned'];
const BROKER_CONVOS = {};
function brokerContacts(b){
  return String(b.contacts||'').split('\n').map(l=>l.trim()).filter(Boolean).map(l=>{
    const [name,role,email,link]=l.split('|').map(x=>(x||'').trim());
    return {name,role,email,link};
  });
}
function splitBar(split){
  const parts=String(split||'40/40/20').split('/').map(x=>parseFloat(x)||0);
  const labels=parts.length===3?['SCD','Broker','Execution']:['SCD','Broker'];
  return `<div class="split-bar">${parts.map((v,i)=>`<span class="sb-${i}" style="flex:${v}">${labels[i]||''} ${v}%</span>`).join('')}</div>`;
}
// Master capacity overview (Google Sheet) — linked from every broker card, the Broker
// tab header and the Capacity tab; its "Brokers" tab links back to /brokers.
const CAPACITY_SHEET='';
const CAPACITY_SHEET_ANON='';
const CAPACITY_BROKER_VIEW='';
function brokerCard(b){
  const i=BROKER_STAGES.indexOf(b.stage);
  const signed=/signed/.test(b.agreement_status||'');
  const cts=brokerContacts(b);
  const cv=BROKER_CONVOS[b.id];
  return `<div class="kcard bk-card" draggable="true" data-pname="${esc(b.name)}" data-bdrawer="${esc(b.id)}">
    <div class="bk-head" data-edit="brokers:${esc(b.id)}" title="Edit">
      <b>${esc(b.name||'—')}</b>
      <span class="chip ${signed?'hot':'cool'}">${esc(b.agreement_status||'no agreement')}</span></div>
    ${b.split?`<div class="bk-split">${splitBar(b.split)}</div>`:''}
    ${cts.length?`<div class="bk-cts">${cts.map(c=>`<div>${esc(c.name)}${c.role?` <span class="bk-role">· ${esc(c.role)}</span>`:''}
        ${c.email?`<br><a href="mailto:${esc(c.email)}">${esc(c.email)}</a>`:''}
        ${c.link?` · <a href="${esc(/^https?:/.test(c.link)?c.link:'https://'+c.link)}" target="_blank" rel="noopener">link</a>`:''}</div>`).join('')}</div>`:''}
    <div class="bk-links">
      <a class="chip link" href="${CAPACITY_SHEET}" target="_blank" rel="noopener" title="SCD capacity overview — all active supplier clusters">📊 Capacity master</a>
      ${(()=>{ const c=CAPM.d&&CAPM.d.copies&&CAPM.d.copies[b.name]; return c?`<a class="chip link" href="https://docs.google.com/spreadsheets/d/${esc(c.id)}/edit" target="_blank" rel="noopener" title="This broker's view-only, auto-updating anonymized copy">👁 Broker copy ${esc(c.code)}</a>`:''; })()}
      ${brokerFolder(b)?`<a class="chip link" href="${esc(brokerFolder(b))}" target="_blank" rel="noopener">📁 Drive folder</a>`:''}
      ${b.agreement_file?`<a class="chip link" href="${esc(b.agreement_file)}" target="_blank" rel="noopener">📄 ${signed?'Signed agreement':'Agreement'}</a>`:''}
      ${b.website?`<a class="chip link" href="${esc(/^https?:/.test(b.website)?b.website:'https://'+b.website)}" target="_blank" rel="noopener">🌐 site</a>`:''}
    </div>
    ${b.next_step?`<div class="tl-next">→ ${esc(b.next_step)}</div>`:''}
    <div class="bk-foot mono">
      <span>${(()=>{const l=b.last_interaction||(cv&&cv.items&&cv.items[0]?cv.items[0].date.slice(0,10):'');return l?'last '+esc(l):'';})()}${cv&&cv.total?` · ${cv.total} msgs`:''}</span>
      <span></span>
    </div></div>`;
}
function brokerFolder(b){
  const df=driveFolderFor('brokers',b.name);
  const generic=/GENERIC_AGREEMENT_FOLDER_ID/.test(b.agreement_folder||'');
  return (df&&(!b.agreement_folder||generic))?df.url:(b.agreement_folder||'');
}
function renderBrokers(){
  const pane=document.getElementById('pane-brokers'); if(!pane) return; loadDrive();
  if(!CAPM.d&&!CAPM.busy){ CAPM.busy=true; capmLoad().then(()=>{ CAPM.busy=false; STALE.add('brokers'); if(activePane()==='brokers') renderPane('brokers'); }); }
  const q=(FILT.brokers||'').toLowerCase();
  const rows=(DATA.brokers||[]).filter(b=>!q||[b.name,b.contacts,b.notes,b.next_step].some(v=>(v||'').toLowerCase().includes(q)));
  pane.innerHTML = `
    <div class="bk-intro">
      <div><div class="section-h" style="margin:0 0 4px">Co-brokerage split</div>
        <div style="font-size:12px;color:var(--muted)">Aggregate deal fee: <b>40%</b> SCD · <b>40%</b> partner broker · <b>20%</b> execution party (operational work: structuring, data room, delivery, account mgmt). No separate execution party → 50/50.</div></div>
      <div style="min-width:260px">${splitBar('40/40/20')}</div>
    </div>
    <div class="filter">${driveHeader('brokers')}<input id="fBrokers" placeholder="Filter brokers…" value="${esc(FILT.brokers||'')}">
      <div class="spacer"></div>
      <a class="chip link" href="${CAPACITY_SHEET}" target="_blank" rel="noopener">📊 Capacity master sheet</a>
      <button class="btn btn-sm" data-new="brokers">+ Broker</button></div>
    ${pipelineBoard('brokers', rows.map(b=>({name:b.name,_b:b})), x=>brokerCard(x._b))}`;
  document.getElementById('fBrokers').oninput=e=>{ const p=e.target.selectionStart; FILT.brokers=e.target.value; renderBrokers(); refocus('fBrokers',p); };
  pane.querySelectorAll('[data-bdrawer]').forEach(card=>card.onclick=ev=>{
    if(ev.target.closest('a,button,[data-edit]')) return;
    drawerId='broker:'+card.dataset.bdrawer; CONVO_FILTER='all'; renderDrawer();
    document.getElementById('drawer').classList.add('show');
  });
  wirePipeDnD(pane,'brokers',renderBrokers);
  pane.querySelectorAll('[data-bmove]').forEach(btn=>btn.onclick=ev=>{
    ev.stopPropagation();
    const b=(DATA.brokers||[]).find(x=>x.id===btn.dataset.bmove); if(!b) return;
    const i=Math.max(0,BROKER_STAGES.indexOf(b.stage))+(+btn.dataset.dir);
    const ns=BROKER_STAGES[Math.min(BROKER_STAGES.length-1,Math.max(0,i))];
    if(ns!==b.stage){ const w=askWhy((b.name||'Broker')+': '+(b.stage||'—')+' → '+ns); if(w) b._why=w; }
    b.stage=ns;
    recordOp({type:'upsert',collection:'brokers',row:b}); persist(); renderBrokers(); renderStats();
  });
  const todo=rows.filter(b=>!BROKER_CONVOS[b.id]);
  if(todo.length){
    todo.forEach(b=>BROKER_CONVOS[b.id]={total:0});
    const accounts=todo.map(b=>({key:b.id, company:b.name||'', aliases:b.aliases||'',
      email:brokerContacts(b).map(c=>c.email).filter(Boolean).join(',')}));
    fetch('/api/conversations/summary?'+new URLSearchParams({accounts:JSON.stringify(accounts)}))
      .then(r=>r.ok?r.json():null).then(d=>{ if(!d||!d.accounts) return;
        Object.entries(d.accounts).forEach(([id,v])=>{ BROKER_CONVOS[id]={total:v.total, items:v.last?[{date:v.last}]:[]}; });
        renderBrokers(); }).catch(()=>{});
  }
}

function renderBrokerDrawer(){
  const b=(DATA.brokers||[]).find(x=>'broker:'+x.id===drawerId); if(!b) return closeDrawer();
  const cts=brokerContacts(b);
  const pseudo={id:drawerId, company:b.name, _aliases:b.aliases||'', _emails:cts.map(c=>c.email).filter(Boolean).join(',')};
  document.getElementById('drawer').innerHTML = `
    <div class="drawer-head">
      <div><div class="drawer-name">${esc(b.name||'—')}</div>
        <div class="drawer-sub">Broker · ${esc(pipeStage('brokers',b.name))} · split ${esc(b.split||'40/40/20')}</div></div>
      <button class="btn btn-sm" id="dwClose">✕</button>
    </div>
    <div class="drawer-row"><span class="chip ${/signed/.test(b.agreement_status||'')?'hot':'cool'}">${esc(b.agreement_status||'no agreement')}${b.signed_date?' · '+esc(b.signed_date):''}</span>
      ${brokerFolder(b)?`<a class="chip link" href="${esc(brokerFolder(b))}" target="_blank" rel="noopener">📁 Drive folder</a>`:''}
      ${b.agreement_file?`<a class="chip link" href="${esc(b.agreement_file)}" target="_blank" rel="noopener">📄 Agreement</a>`:''}</div>
    <div class="bk-split" style="margin:10px 0">${splitBar(b.split)}</div>
    ${cts.length?`<div class="bk-cts" style="font-size:12px">${cts.map(c=>`<div><b>${esc(c.name)}</b>${c.role?` · ${esc(c.role)}`:''}${c.email?` · <a href="mailto:${esc(c.email)}">${esc(c.email)}</a>`:''}</div>`).join('')}</div>`:''}
    ${b.next_step?`<div class="tl-next" style="margin-top:8px">→ ${esc(b.next_step)}</div>`:''}
    ${b.notes?`<div class="drawer-context" style="white-space:pre-line">${esc(b.notes)}</div>`:''}
    <div class="drawer-actions">
      <button class="btn btn-primary btn-sm" id="dwLog">+ Log activity</button>
      <button class="btn btn-sm" id="dwEdit">Edit</button>
    </div>
    <div id="dwNeg"></div>
    ${historyBlock('brokers',b.id)}
    <div class="section-h" style="margin-top:16px">Timeline — ${esc(b.name||'')} · email · Slack · meetings</div>
    <div class="drawer-tl" id="dwTimeline">${contactTimeline(pseudo)}</div>`;
  document.getElementById('dwClose').onclick = closeDrawer;
  document.getElementById('dwEdit').onclick = ()=>openForm('brokers', b.id);
  document.getElementById('dwLog').onclick = ()=>openForm('activity', null, {company:b.name||'', contact:(cts[0]||{}).name||''});
  loadHistory(document.getElementById('drawer'));
  loadConvos(pseudo);
}

/* ---------- Contact drawer (the CRM record: links · timeline · follow-up) ---------- */
let drawerId = null;
const WARM_CYCLE = ['HOT','WARM','COOL','DNE'];
function contactLinks(c){
  const tg = (c.telegram||'').trim().replace(/^@/,'');
  const url = u => /^https?:\/\//.test(u) ? u : 'https://'+u;
  return [
    c.email    && ['✉ '+c.email, 'mailto:'+c.email],
    c.phone    && ['✆ '+c.phone, 'tel:'+String(c.phone).replace(/[^\d+]/g,'')],
    tg         && ['✈ @'+tg, 'https://t.me/'+tg],
    c.linkedin && ['in LinkedIn', url(c.linkedin)],
    c.website  && ['🌐 '+c.website.replace(/^https?:\/\//,''), url(c.website)],
  ].filter(Boolean).map(([label,href])=>
    `<a class="chip link" href="${esc(href)}" target="_blank" rel="noopener">${esc(label)}</a>`).join('');
}
function loggedActivity(c){
  const co=(c.company||'').trim().toLowerCase();
  return (DATA.activity||[]).filter(a=>(a.company||'').trim().toLowerCase()===co && co);
}
/* Conversation history across channels (email · Slack · Granola meetings), served by
   /api/conversations from the feed scripts/conversation_sync.py writes every 15 min.
   Merged with manually logged activity into one timeline. */
const CONVO_CACHE = {};
let CONVO_FILTER = 'all';
const CH_LABEL = {email:'✉ email', slack:'# slack', meeting:'◉ meeting', logged:'✎ logged'};
function contactTimeline(c, convo){
  const rows = loggedActivity(c).map(a=>({date:a.date||'', ch:'logged', a}))
    .concat(((convo&&convo.items)||[]).map(e=>({date:e.date||'', ch:e.channel, e})));
  const counts = rows.reduce((m,r)=>(m[r.ch]=(m[r.ch]||0)+1,m),{});
  const shown = rows.filter(r=>CONVO_FILTER==='all'||r.ch===CONVO_FILTER)
    .sort((x,y)=>y.date.localeCompare(x.date)).slice(0,60);
  const tabs = ['all','email','slack','meeting','logged'].filter(k=>k==='all'||counts[k])
    .map(k=>`<span class="chip ${CONVO_FILTER===k?'hot':'cool'}" data-cf="${k}" style="cursor:pointer">${k==='all'?'All '+rows.length:esc(CH_LABEL[k])+' '+counts[k]}</span>`).join(' ');
  const head = rows.length ? `<div class="drawer-row" style="margin:4px 0 6px">${tabs}</div>` : '';
  if(!shown.length) return head + `<div class="empty" style="padding:18px">${convo?'No interactions yet':'Loading conversations…'}</div>`;
  return head + shown.map(r=>{
    if(r.ch==='logged'){ const a=r.a; return `
    <div class="tl-item" data-edit="activity:${esc(a.id)}">
      <div class="tl-date mono">${esc(a.date||'')}</div>
      <div class="tl-body"><span class="chip ${a.type==='followup'?'warm':'cool'}">${esc(a.type||'call')}</span>
        ${a.contact?`<b>${esc(a.contact)}</b> · `:''}${esc(a.notes||'')}
        ${a.next_action?`<div class="tl-next">→ ${esc(a.next_action)}${a.due_date?` <span class="mono">(${esc(a.due_date)})</span>`:''}</div>`:''}
      </div></div>`; }
    const e=r.e, who=(e.from||'').replace(/\s*<.*>$/,'');
    return `
    <div class="tl-item tl-convo">
      <div class="tl-date mono">${esc((e.date||'').slice(0,10))}</div>
      <div class="tl-body"><span class="chip cool">${esc(CH_LABEL[e.channel]||e.channel)}</span>
        <b>${esc(e.title||'')}</b>${who?` · ${esc(who)}`:''}
        <div class="tl-snip">${esc((e.snippet||'').slice(0,240))}${(e.snippet||'').length>240?'…':''}</div>
        ${e.link?`<a class="tl-src" href="${esc(e.link)}" target="_blank" rel="noopener">open ↗</a>`:''}
      </div></div>`;
  }).join('');
}
function negotiationBox(convo){
  const ns=(convo&&convo.negotiations)||[]; if(!ns.length) return '';
  return ns.map(n=>`
    <div class="neg-box">
      <div class="neg-head"><b>${esc(n.company)}</b>
        <span class="chip ${n.status==='active'?'warm':'cool'}">${esc(n.status||'—')}</span>
        ${n.stage?`<span class="chip cool">${esc(n.stage)}</span>`:''}
        ${n.waiting_on?`<span class="chip cool">waiting on: ${esc(n.waiting_on)}</span>`:''}
        <span class="mono" style="font-size:10px;color:var(--faint);margin-left:auto">${esc(n.last_activity||'')}</span></div>
      <div class="neg-sum">${esc(n.summary||'')}</div>
      ${n.next_step?`<div class="tl-next">→ ${esc(n.next_step)}</div>`:''}
      ${n.open_points&&n.open_points.length?`<ul class="neg-open">${n.open_points.map(o=>`<li>${esc(o)}</li>`).join('')}</ul>`:''}
    </div>`).join('');
}
async function loadConvos(c){
  const emails=c._emails||c.email||'';
  const key=emails.toLowerCase()+'|'+(c.company||'')+'|'+(c._aliases||'');
  let d=CONVO_CACHE[key];
  if(!d){
    try{
      const r=await fetch('/api/conversations?'+new URLSearchParams({email:emails,company:c.company||'',aliases:c._aliases||''}));
      d=r.ok?await r.json():{items:[],negotiations:[]};
    }catch(e){ d={items:[],negotiations:[]}; }
    CONVO_CACHE[key]=d;
  }
  if(drawerId!==c.id) return;
  const tl=document.getElementById('dwTimeline'), nb=document.getElementById('dwNeg');
  if(nb) nb.innerHTML=negotiationBox(d);
  if(tl){ tl.innerHTML=contactTimeline(c,d); bindTimeline(c,d); }
}
function bindTimeline(c,d){
  document.querySelectorAll('#dwTimeline [data-cf]').forEach(el=>el.onclick=()=>{
    CONVO_FILTER=el.dataset.cf; const tl=document.getElementById('dwTimeline');
    tl.innerHTML=contactTimeline(c,d); bindTimeline(c,d); });
}
function openDrawer(id){
  drawerId = id; CONVO_FILTER = 'all'; renderDrawer();
  document.getElementById('drawer').classList.add('show');
}
function closeDrawer(){ drawerId=null; document.getElementById('drawer').classList.remove('show'); }
function renderDrawer(){
  if(String(drawerId).startsWith('broker:')) return renderBrokerDrawer();
  if(String(drawerId).startsWith('acct:')) return renderAccountDrawer();
  const c = DATA.contacts.find(x=>x.id===drawerId); if(!c) return closeDrawer();
  document.getElementById('drawer').innerHTML = `
    <div class="drawer-head">
      <div>
        <div class="drawer-name">${esc(c.name||c.company||'—')}</div>
        <div class="drawer-sub">${esc(c.company||'')}${c.title?' · '+esc(c.title):''}${c.category?' · '+esc(c.category):''}</div>
      </div>
      <button class="btn btn-sm" id="dwClose">✕</button>
    </div>
    <div class="drawer-row">
      <span class="chip ${warmClass(c.warmth)}" id="dwWarm" style="cursor:pointer" title="Click to cycle">${esc(c.warmth||'set warmth')}</span>
      ${c.last_contact?`<span class="chip">last: ${esc(c.last_contact)}</span>`:''}
    </div>
    <div class="drawer-row">${contactLinks(c)||'<span class="chip cool">no contact channels on file</span>'}</div>
    ${c.context?`<div class="drawer-context">${esc(c.context)}</div>`:''}
    <div class="drawer-actions">
      <button class="btn btn-primary btn-sm" id="dwLog">+ Log activity</button>
      <button class="btn btn-sm" id="dwEdit">Edit</button>
    </div>
    <div id="dwNeg"></div>
    <div class="section-h" style="margin-top:16px">Timeline — ${esc(c.company||'')} · email · Slack · meetings</div>
    <div class="drawer-tl" id="dwTimeline">${contactTimeline(c)}</div>`;
  loadConvos(c);
  document.getElementById('dwClose').onclick = closeDrawer;
  document.getElementById('dwEdit').onclick = ()=>openForm('contacts', c.id);
  document.getElementById('dwLog').onclick = ()=>openForm('activity', null, {company:c.company||'', contact:c.name||''});
  document.getElementById('dwWarm').onclick = ()=>{
    const i = WARM_CYCLE.indexOf((c.warmth||'').toUpperCase());
    c.warmth = WARM_CYCLE[(i+1) % WARM_CYCLE.length];
    recordOp({type:'upsert', collection:'contacts', row:c});
    persist(); renderDrawer(); renderContacts(); renderFinance(); renderDeskAAS();
  };
}

/* ---------- Activity ---------- */
// Follow-ups: activity rows carrying a next_action with a due_date. Clear the
// next_action (edit the row) to mark it done — no extra "task" entity needed.
function dueFollowups(){
  const t = today();
  return (DATA.activity||[]).filter(a=>(a.next_action||'').trim() && a.due_date && a.due_date<=t)
    .sort((a,b)=>(a.due_date||'').localeCompare(b.due_date||''));
}
/* ---------- Board Manager (publishes to example.com) ---------- */
let boardEdit = null;
// Map a public-board inbound (Request/Offer this cluster) into a draft order.
// request = a buyer wants a Supply cluster -> Bid (demand); offer = a supplier
// answers a Demand cluster -> Offer (supply). SKU/qty/region are best-effort
// parsed from the cluster title + message; the desk reviews before saving.
let inboundPending = null;
function inboundToOrder(r){
  const t = ((r.board_title||'')+' '+(r.message||''));
  const qtyM = t.match(/(\d[\d,]*)\s*[×xX]\b/) || t.match(/\b(\d{2,6})\s*(?:gpus?|cards?|units?|nodes?)\b/i);
  const skuM = t.match(/\b(GB300|GB200|B300|B200|H200|H100|H800|A100|A800|L40S|L40|MI300X|MI300|H20)\b/i);
  const regM = t.match(/\b(EU[-\s]?[A-Za-z]+|US[-\s]?[A-Za-z]+|APAC|Asia|Europe|Nordics?|Iceland|Finland|Norway|Germany|UAE|Middle East|North America)\b/i);
  const side = r.action==='offer' ? 'Offer' : 'Bid';
  return {
    side,
    status: 'Indicative',
    company: r.company||'',
    contact: r.name||'',
    sku: skuM ? skuM[1].toUpperCase() : '',
    cards: r.cards||'',
    nodes: r.nodes||'',
    quantity: r.quantity || (qtyM ? qtyM[1].replace(/,/g,'') : ''),
    region: regM ? regM[1].replace(/\s+/,'-') : '',
    hard_req: side==='Bid' ? (r.hard_req||'') : '',
    additional_info: side==='Offer' ? (r.additional_info||'') : '',
    quoted: today(),
    source: 'Public board · '+(r.action||'')+' · '+(r.board_title||''),
    comment: [r.message||'', '',
      '— from public board inbound '+(r.id||''),
      'Contact: '+(r.name||'')+(r.email?' <'+r.email+'>':'')+(r.phone?' · '+r.phone:'')].join('\n').trim()
  };
}
/* ---------- Capacity = master disclosure view of supplier offers ----------
   One table across your core suppliers. Rows come from the curated master (state/capacity_master.json,
   via /api/capacity/master) plus any live Offer order for those suppliers the master
   doesn't already link (order_id). "Disclosure" mode is the customer-safe version:
   supplier → alias, no SCD fees / restrictions / notes / sources, and rows marked
   disclosure:"none" are dropped. Only disclosure/status/alias/notes are editable. */
const CAPM = {d:null, mode:'internal', sup:'', gpu:'', busy:false};
const CAPM_SUP = [];   // [['Supplier name', /regex/i], …] for your own core suppliers
function capmSup(name){ const m=CAPM_SUP.find(([,re])=>re.test(name||'')); return m?m[0]:null; }
async function capmLoad(){
  try{ const r=await fetch('api/capacity/master',{cache:'no-store'}); CAPM.d=await r.json(); }
  catch(e){ CAPM.d={ok:false,offers:[],suppliers:{}}; }
  STALE.add('capacity'); if(activePane()==='capacity') renderPane('capacity');
}
function capmRows(){
  const offers=(CAPM.d&&CAPM.d.offers||[]).map(o=>Object.assign({},o,{supplier:capmSup(o.supplier)||o.supplier}));
  const linked=new Set(offers.map(o=>o.order_id).filter(Boolean));
  bookOrders().forEach(o=>{
    const sup=o.side==='Offer'&&!['Closed','Cancelled','Expired'].includes(o.status)&&capmSup(o.company);
    if(!sup||linked.has(o.id)) return;
    offers.push({id:o.id, order_id:o.id, supplier:sup, offer_name:o.region||o.sku, gpu:o.sku, gpu_count:o.quantity,
      location:o.region, availability:o.availability, term_months:o.term_months, price:o.price, price_unit:o.price?'$/GPU-hr':'',
      interconnect:o.interconnect, status:(o.status||'').toLowerCase(), disclosure:'anonymous', notes:o.comment,
      source:'Order book '+o.id, live_order:true});
  });
  const rank={live:0,active:0,indicative:1,stale:2,expired:3};
  return offers.sort((a,b)=>(a.supplier||'').localeCompare(b.supplier||'')||((rank[a.status]??1)-(rank[b.status]??1)));
}
function capmAlias(rows){
  // stable "Supplier A/B/…" per supplier unless the offer sets its own alias
  const order=[...new Set(rows.map(r=>r.supplier))]; return r=>r.alias||('Supplier '+String.fromCharCode(65+order.indexOf(r.supplier)));
}
// Disclosure mode: free-text fields still name suppliers/counterparties ("Offtake into
// Example SPV", "Acme holds ROFR") — swap suppliers for their alias, other parties for "—".
const CAPM_PARTIES=/\b(Example Party)\b/g;   // names to redact in broker views
function capmScrub(t,alias){ let v=String(t||'');
  CAPM_SUP.forEach(([n,re])=>{ v=v.replace(new RegExp(re.source,'gi'),alias({supplier:n})); });
  return v.replace(CAPM_PARTIES,'—'); }
function capmGpus(r){ const n=num(r.gpu_count)||num(r.nodes)*(num(r.gpus_per_node)||8); return n||0; }
function capmPrice(r){ if(r.price==null||r.price==='') return '—'; const u=r.price_unit||'';
  return `${/^\$/.test(u)||!u?'$':''}${esc(r.price)}${u?` <span class="sub" style="display:inline">${esc(u.replace(/^\$/,''))}</span>`:''}`; }
function capmPill(st){ st=(st||'').toLowerCase(); return `<span class="pill ${st==='live'||st==='active'?'won':st==='indicative'?'match':st==='expired'?'lost':'qual'}">${esc(st||'—')}</span>`; }
function renderCapacity(){
  const pane=document.getElementById('pane-capacity'); if(!pane) return;
  if(!CAPM.d){ pane.innerHTML='<div class="section-h" style="margin-top:0">Capacity master — loading…</div>'; capmLoad(); return; }
  const disc=CAPM.mode==='disclosure', all=capmRows(), alias=capmAlias(all);
  let rows=all.filter(r=>(!CAPM.sup||r.supplier===CAPM.sup)&&(!CAPM.gpu||(r.gpu||'')===CAPM.gpu));
  if(disc) rows=rows.filter(r=>r.disclosure!=='none'&&r.status!=='expired');
  const gpus=[...new Set(all.map(r=>r.gpu).filter(Boolean))].sort();
  const tot=rows.reduce((s,r)=>s+capmGpus(r),0);
  const acct=n=>(DATA.accounts||[]).find(a=>a.kind==='supplier'&&capmSup(a.name)===n);
  const tiles=CAPM_SUP.map(([n])=>{ const rs=all.filter(r=>r.supplier===n), g=rs.reduce((s,r)=>s+capmGpus(r),0);
    const ps=rs.map(r=>num(r.price)).filter(p=>p>0&&p<50), a=acct(n), S=(CAPM.d.suppliers||{})[n]||{};
    return `<div class="wt-card" data-capmsup="${esc(n)}" style="${CAPM.sup===n?'outline:2px solid var(--accent, #4a6cf7)':''}">
      <div class="bk-head"><b>${esc(disc?alias({supplier:n}):n)}</b>${!disc&&a?`<span class="chip cool">${esc(a.stage||'')}</span>`:''}</div>
      <div class="kcard-meta" style="margin-top:6px"><span class="kmeta mono">${rs.length} offer${rs.length===1?'':'s'}</span>${g?`<span class="kmeta mono">${g.toLocaleString()} GPUs</span>`:''}${ps.length?`<span class="kmeta mono">$${Math.min(...ps).toFixed(2)}${Math.max(...ps)!==Math.min(...ps)?'–'+Math.max(...ps).toFixed(2):''}/GPU-hr</span>`:''}</div>
      ${!disc&&S.relationship?`<div class="sub" style="margin-top:6px">${esc(S.relationship)}</div>`:''}</div>`; }).join('');
  const th=disc?['Supplier','GPU','GPUs','Nodes','Location','Ready','Term','Indicative price','Down payment','Fabric / storage','Structure','Status']
    :['Supplier','Offer','GPU','GPUs','Nodes','Location','Ready','Term','Price','Down / fee','Fabric / storage','Structure','Status','Disclosure','Source / notes'];
  // Disclosure shows the region only (US / Europe / APAC / Middle East), never the site, state or country.
  const capmRegion=t=>/\b(US|USA|United States|Arizona|Pennsylvania|Missouri|Nebraska|Tennessee|Texas|Florida|Oregon|California)\b/i.test(t||'')?'US'
    :/Saudi|KSA|UAE|Middle East/i.test(t||'')?'Middle East':/India|APAC|Asia|Japan|Korea|Singapore|Australia/i.test(t||'')?'APAC'
    :/Europe|EU\b|Luxembourg|Austria|Vienna|Berlin|Germany|Poland|Pozna|Nordic|Sweden|Norway|Finland/i.test(t||'')?'Europe':'—';
  const loc=r=>disc?capmRegion(r.location):r.location;
  const tr=r=>{ const g=capmGpus(r), nodes=r.nodes||(g&&r.gpus_per_node?'':'');
    const fab=[r.interconnect,r.storage].filter(Boolean).map(esc).join(' · ')||'—';
    const term=r.term_months?esc(r.term_months)+' mo':'—';
    if(disc){ const sc=t=>esc(r.disclosure==='named'?t:capmScrub(t,alias)||'—');
      return `<tr><td><b>${esc(r.disclosure==='named'?r.supplier:alias(r))}</b></td><td><span class="chip sku">${esc(r.gpu||'—')}</span></td>
      <td class="mono">${g?g.toLocaleString():'—'}</td><td class="mono">${sc(nodes||'—')}</td><td>${sc(loc(r)||'—')}</td><td>${sc(r.availability||'—')}</td>
      <td>${term}</td><td class="mono">${capmPrice(r)}</td><td>${sc(r.down_payment||'—')}</td><td class="sub">${sc([r.interconnect,r.storage].filter(Boolean).join(' · ')||'—')}</td><td>${sc(r.contract_type||'—')}</td><td>${capmPill(r.status)}</td></tr>`; }
    return `<tr><td><b>${esc(r.supplier)}</b><div class="sub">${esc(alias(r))}</div></td><td>${esc(r.offer_name||'—')}${r.live_order?' <span class="chip cool" title="Live Offer in the order book, not yet in the master">order book</span>':''}</td>
      <td><span class="chip sku">${esc(r.gpu||'—')}</span></td><td class="mono">${g?g.toLocaleString():'—'}</td><td class="mono">${esc(nodes||'—')}</td>
      <td>${esc(r.location||'—')}${r.datacenter?`<div class="sub">${esc(r.datacenter)}</div>`:''}</td><td>${esc(r.availability||'—')}</td><td>${term}</td>
      <td class="mono">${capmPrice(r)}${r.price_basis?`<div class="sub">${esc(r.price_basis)}</div>`:''}</td>
      <td class="sub" style="max-width:180px">${esc([r.down_payment,r.scd_fee].filter(Boolean).join(' · ')||'—')}</td><td class="sub">${fab}</td><td>${esc(r.contract_type||'—')}</td>
      <td>${capmPill(r.status)}${r.confidence?`<div class="sub">conf. ${esc(r.confidence)}</div>`:''}</td>
      <td>${r.live_order?'<span class="sub">anonymous</span>':`<select data-capmdisc="${esc(r.id)}" style="font-size:11px">${['named','anonymous','none'].map(v=>`<option${(r.disclosure||'anonymous')===v?' selected':''}>${v}</option>`).join('')}</select>`}
        ${r.nda_or_disclosure_restrictions?`<div class="sub" style="max-width:200px;color:var(--rose-ink)">${esc(r.nda_or_disclosure_restrictions)}</div>`:''}</td>
      <td class="sub" style="max-width:280px">${r.notes?`<div style="white-space:pre-wrap">${esc(r.notes)}</div>`:''}<div class="mono" style="font-size:10px;color:var(--faint)">${esc(r.source||'')}${r.offer_date?' · '+esc(r.offer_date):''}</div></td></tr>`; };
  const D=CAPM.d, ACT='background:var(--ink,#111);color:var(--bg,#fff)';
  pane.innerHTML=`
    <div class="wt-head" style="margin-top:0">
      <div class="section-h" style="margin:0">Capacity master · ${rows.length} offer${rows.length===1?'':'s'} · ${tot.toLocaleString()} GPUs${D.generated?` · compiled ${esc(D.generated)}`:''}</div>
      <button class="btn btn-sm" data-capmmode="internal" style="${!disc?ACT:''}">Internal</button>
      <button class="btn btn-sm" data-capmmode="disclosure" style="${disc?ACT:''}">Disclosure (customer-safe)</button>
      <select id="capmGpu" style="font-size:12px"><option value="">All GPUs</option>${gpus.map(g=>`<option${CAPM.gpu===g?' selected':''}>${esc(g)}</option>`).join('')}</select>
      ${CAPM.sup?`<button class="btn btn-sm" data-capmsup="">✕ ${esc(disc?alias({supplier:CAPM.sup}):CAPM.sup)}</button>`:''}
      <div class="spacer" style="flex:1"></div>
      <a class="chip link" href="${CAPACITY_SHEET}" target="_blank" rel="noopener">📊 Master sheet</a>
      <button class="btn btn-sm" id="capmReload">↻ Reload</button>
      ${disc?'<button class="btn btn-sm" id="capmCopy">Copy as text</button><button class="btn btn-primary btn-sm" id="capmPrint">Print / PDF</button>':''}</div>
    ${disc?'<div class="sub" style="margin:-4px 0 10px">Customer-safe: supplier names aliased unless marked “named”, no fees, sources or internal notes; “none” and expired offers hidden. All clusters are built to order: delivery is timed from signature / down payment. Indicative, subject to availability and contract.</div>':''}
    <div class="wt-grid">${tiles}</div>
    <div class="table-wrap" id="capmTable"><table><thead><tr>${th.map(h=>`<th>${h}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(tr).join('')||`<tr><td colspan="${th.length}" class="empty">No offers${D.ok===false?' — could not load the capacity master':''}.</td></tr>`}</tbody></table></div>`;
  pane.querySelectorAll('[data-capmmode]').forEach(b=>b.onclick=()=>{ CAPM.mode=b.dataset.capmmode; renderCapacity(); });
  pane.querySelectorAll('[data-capmsup]').forEach(b=>b.onclick=()=>{ const s=b.dataset.capmsup; CAPM.sup=CAPM.sup===s?'':s; renderCapacity(); });
  document.getElementById('capmGpu').onchange=e=>{ CAPM.gpu=e.target.value; renderCapacity(); };
  document.getElementById('capmReload').onclick=()=>{ CAPM.d=null; renderCapacity(); };
  pane.querySelectorAll('[data-capmdisc]').forEach(s=>s.onchange=async()=>{
    try{ const r=await fetch('api/capacity/master',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:s.dataset.capmdisc,disclosure:s.value})});
      const j=await r.json(); if(!j.ok) throw new Error(j.error||r.status);
      const o=CAPM.d.offers.find(x=>x.id===s.dataset.capmdisc); if(o) o.disclosure=s.value; toast('Disclosure → '+s.value,'ok');
    }catch(e){ toast('Save failed: '+e.message,'err'); renderCapacity(); } });
  if(disc){
    document.getElementById('capmCopy').onclick=()=>{
      const txt=[th.join(' | ')].concat([...document.querySelectorAll('#capmTable tbody tr')].map(tr=>[...tr.cells].map(c=>c.innerText.replace(/\s+/g,' ').trim()).join(' | '))).join('\n');
      navigator.clipboard.writeText('Counter — available capacity (indicative)\n\n'+txt).then(()=>toast('Copied','ok'),()=>toast('Copy failed','err')); };
    document.getElementById('capmPrint').onclick=()=>{
      const w=window.open('','_blank'); if(!w) return;
      w.document.write(`<!doctype html><meta charset="utf-8"><title>Available capacity</title><style>body{font:12px Geist,system-ui,sans-serif;margin:28px;color:#111}h1{font-size:18px;margin:0 0 4px}p{color:#555;margin:0 0 16px}table{border-collapse:collapse;width:100%}th,td{border-bottom:1px solid #ddd;padding:6px 8px;text-align:left;vertical-align:top}th{font-size:10px;text-transform:uppercase;letter-spacing:.04em;color:#666}.sub{color:#666}select{display:none}</style>
        <h1>Counter — Available capacity</h1><p>Indicative as of ${new Date().toISOString().slice(0,10)} · all clusters are built to order · subject to availability, NDA and final contract.</p>${document.getElementById('capmTable').innerHTML}`);
      w.document.close(); w.focus(); w.print(); };
  }
}
/* ---------- Board = live capacity on www.example.com/available-capacity ----------
   Edits the catalog the site bundles (swiss-compute-desk/api/clusters/_data/catalog.json,
   via serve/clusters_admin.py) and "Push live" runs the Vercel deploy. The badge compares
   the local catalog with what the live site is serving right now. */
const CAP = {cat:null, fields:null, live:null, edit:null, pub:null, busy:false};
function capPill(st){ return `<span class="pill ${st==='available'?'won':st==='upcoming'?'match':'qual'}">${esc(st||'—')}</span>`; }
function capHTML(){
  if(!CAP.cat) return '<div class="section-h" style="margin-top:0">Live capacity — loading…</div>';
  const cl=CAP.cat.clusters||[], L=CAP.live, P=CAP.pub;
  const badge = !L ? '<span class="chip cool">checking live site…</span>'
    : !L.ok ? `<span class="chip warm">live check failed: ${esc(L.error||'')}</span>`
    : L.in_sync ? '<span class="pill won">✓ live site in sync</span>'
    : `<span class="pill nego" title="${esc(L.diffs.map(d=>(d.id?d.id+': ':'')+d.change).join('\n'))}">${L.diffs.length} change${L.diffs.length===1?'':'s'} not live yet</span>`;
  const pubTxt = P&&P.state==='running' ? '<span class="chip warm">deploying to Vercel…</span>'
    : P&&P.state==='error' ? `<span class="chip hot" title="${esc(P.log||'')}">last push failed</span>`
    : P&&P.finished ? `<span class="chip cool">last push ${esc(P.finished.slice(0,16).replace('T',' '))} UTC</span>` : '';
  const ed = CAP.edit!=null ? capEditorHTML() : '';
  return `
    <div class="wt-head" style="margin-top:0">
      <div class="section-h" style="margin:0">Live capacity · <a href="https://www.example.com/available-capacity" target="_blank" rel="noopener">example.com/available-capacity</a> · ${cl.length} listed</div>
      ${badge} ${pubTxt}<div class="spacer" style="flex:1"></div>
      <button class="btn btn-sm" id="capRefresh">↻ Re-check</button>
      <button class="btn btn-sm" id="capNew">+ Capacity</button>
      <button class="btn btn-primary btn-sm" id="capPush" ${P&&P.state==='running'?'disabled':''}>Push live</button></div>
    ${ed}
    <div class="wt-grid">${cl.map((c,i)=>{ const u=c.public||{};
      const d=(L&&L.diffs||[]).find(x=>x.id===c.id);
      return `<div class="wt-card" style="cursor:default">
        <div class="bk-head"><b>${esc(u.title||c.id)}</b>${capPill(c.status)}</div>
        <div class="mono" style="font-size:10px;color:var(--faint);margin-top:2px">${esc(c.id)}${c.sku?' · '+esc(c.sku):''}</div>
        ${u.headline?`<div style="margin-top:6px;line-height:1.45">${esc(u.headline)}</div>`:''}
        <div class="kcard-meta" style="margin-top:8px">${['gpus','region','availability','term','interconnect','indicative'].filter(k=>u[k]).map(k=>`<span class="kmeta mono">${esc(u[k])}</span>`).join('')}</div>
        ${d?`<div class="tl-next" style="margin-top:6px">● ${esc(d.change)}</div>`:''}
        ${(c.reviewers||[]).length?`<div class="sub" style="margin-top:6px" title="${esc(c.reviewers.join(', '))}">👁 ${c.reviewers.length} supplier reviewer${c.reviewers.length>1?'s':''}</div>`:''}
        <div class="bk-foot"><span></span><span>
          <button class="btn btn-sm" data-capup="${i}" ${i===0?'disabled':''}>↑</button>
          <button class="btn btn-sm" data-capdown="${i}" ${i===cl.length-1?'disabled':''}>↓</button>
          <button class="btn btn-sm" data-capedit="${i}">Edit</button></span></div>
      </div>`; }).join('')||'<div class="empty">No capacity listed.</div>'}</div>`;
}
function capEditorHTML(){
  const F=CAP.fields||{public:[],dataroom:[],statuses:['available','upcoming','paused']};
  const isNew=CAP.edit===-1, c=isNew?{id:'',sku:'B300',status:'upcoming',public:{},dataroom:{}}:CAP.cat.clusters[CAP.edit];
  const fld=(grp,[k,label,ta])=>{ const v=(c[grp]||{})[k]||'';
    return `<label class="${ta?'wide':''}" style="display:flex;flex-direction:column;gap:3px;font-size:11px;color:var(--muted)">${esc(label)}
      ${ta?`<textarea data-cf="${grp}.${k}" rows="2">${esc(v)}</textarea>`:`<input data-cf="${grp}.${k}" value="${esc(v)}">`}</label>`; };
  return `<div class="neg-box" style="margin:0 0 14px">
    <div class="neg-head"><b>${isNew?'New capacity listing':'Edit · '+esc(c.id)}</b><span style="margin-left:auto;font-size:11px;color:var(--faint)">Public fields show to everyone · data-room fields only after NDA</span></div>
    <div class="cap-grid">
      <label style="display:flex;flex-direction:column;gap:3px;font-size:11px;color:var(--muted)">ID<input data-cf="id" value="${esc(c.id)}" placeholder="CL-B300-US-03"></label>
      <label style="display:flex;flex-direction:column;gap:3px;font-size:11px;color:var(--muted)">SKU<input data-cf="sku" value="${esc(c.sku||'')}"></label>
      <label style="display:flex;flex-direction:column;gap:3px;font-size:11px;color:var(--muted)">Status<select data-cf="status">${F.statuses.map(s=>`<option ${c.status===s?'selected':''}>${esc(s)}</option>`).join('')}</select></label>
      <label class="wide" style="display:flex;flex-direction:column;gap:3px;font-size:11px;color:var(--muted)">Supplier reviewers · emails, comma-separated · they can preview this listing exactly as buyers see it at example.com/clusters/review (addresses never leave the desk)
        <input data-cf="reviewers" value="${esc((c.reviewers||[]).join(', '))}" placeholder="ops@supplier.com"></label>
      ${F.public.map(f=>fld('public',f)).join('')}
    </div>
    <details style="margin-top:8px"><summary class="section-h" style="cursor:pointer">Data room (under NDA)</summary>
      <div class="cap-grid">${F.dataroom.map(f=>fld('dataroom',f)).join('')}</div></details>
    <div class="drawer-actions" style="margin-top:10px">
      <button class="btn btn-primary btn-sm" id="capSave">Save</button>
      <button class="btn btn-sm" id="capCancel">Cancel</button>
      ${isNew?'':'<button class="btn btn-sm" id="capDel" style="margin-left:auto">Remove from site</button>'}</div>
  </div>`;
}
function capRender(){ const el=document.getElementById('capBoard'); if(el){ el.innerHTML=capHTML(); wireCap(); } }
async function loadCap(fresh){
  try{
    const [cat,fields,pub]=await Promise.all([
      fetch('/api/clusters/catalog-admin').then(r=>r.json()),
      CAP.fields?Promise.resolve(null):fetch('/api/clusters/fields').then(r=>r.json()),
      fetch('/api/clusters/publish-status').then(r=>r.json()).catch(()=>null)]);
    if(cat&&cat.catalog) CAP.cat=cat.catalog; if(fields) CAP.fields=fields; CAP.pub=pub;
    capRender();
    // live check runs in a server-side thread; poll until it reports
    for(let i=0;i<8;i++){
      CAP.live=await fetch('/api/clusters/live-status'+(fresh&&i===0?'?fresh=1':'')).then(r=>r.json()).catch(e=>({ok:false,error:String(e)}));
      if(!CAP.live.pending) break; CAP.live=null; capRender(); await new Promise(r=>setTimeout(r,1500));
    }
    capRender();
    if(CAP.pub&&CAP.pub.state==='running') setTimeout(pollPublish,3000);
  }catch(e){ const el=document.getElementById('capBoard'); if(el) el.innerHTML='<div class="empty">Capacity catalog unavailable (DealDesk server offline?).</div>'; }
}
async function saveCap(msg){
  const r=await fetch('/api/clusters/catalog-admin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(CAP.cat)});
  const j=await r.json().catch(()=>({ok:false,error:'bad response'}));
  if(!j.ok){ toast('Save failed: '+(j.error||r.status),'err'); return false; }
  CAP.cat=j.catalog; toast(msg||'Saved · press Push live to publish','ok'); loadCap(false); return true;
}
async function pollPublish(){
  CAP.pub=await fetch('/api/clusters/publish-status').then(r=>r.json()).catch(()=>CAP.pub); capRender();
  if(CAP.pub&&CAP.pub.state==='running') return setTimeout(pollPublish,3000);
  if(CAP.pub&&CAP.pub.state==='done'){ toast('Live on example.com','ok'); setTimeout(()=>loadCap(true),4000); }
  else if(CAP.pub&&CAP.pub.state==='error') toast('Push failed — see status','err');
}
function wireCap(){
  const $=id=>document.getElementById(id);
  if($('capRefresh')) $('capRefresh').onclick=()=>{ CAP.live=null; capRender(); loadCap(true); };
  if($('capNew')) $('capNew').onclick=()=>{ CAP.edit=-1; capRender(); };
  if($('capPush')) $('capPush').onclick=async()=>{
    if(!await askConfirm('Push the capacity listings live to example.com?',{sub:'Runs vercel deploy --prod for the public site.',yes:'Push live',cancel:'Not yet'})) return;
    const j=await fetch('/api/clusters/publish',{method:'POST'}).then(r=>r.json()).catch(e=>({ok:false,error:String(e)}));
    if(!j.ok){ toast('Push failed: '+(j.error||''),'err'); return; }
    CAP.pub={state:'running'}; capRender(); setTimeout(pollPublish,3000); };
  document.querySelectorAll('[data-capedit]').forEach(b=>b.onclick=()=>{ CAP.edit=+b.dataset.capedit; capRender(); window.scrollTo({top:0,behavior:'smooth'}); });
  const move=(i,d)=>{ const cl=CAP.cat.clusters; const j=i+d; if(j<0||j>=cl.length) return; [cl[i],cl[j]]=[cl[j],cl[i]]; saveCap('Order saved · press Push live to publish'); };
  document.querySelectorAll('[data-capup]').forEach(b=>b.onclick=()=>move(+b.dataset.capup,-1));
  document.querySelectorAll('[data-capdown]').forEach(b=>b.onclick=()=>move(+b.dataset.capdown,1));
  if($('capCancel')) $('capCancel').onclick=()=>{ CAP.edit=null; capRender(); };
  if($('capSave')) $('capSave').onclick=async()=>{
    const isNew=CAP.edit===-1;
    const c=isNew?{public:{},dataroom:{}}:JSON.parse(JSON.stringify(CAP.cat.clusters[CAP.edit]));
    document.querySelectorAll('#capBoard [data-cf]').forEach(el=>{ const k=el.dataset.cf, v=el.value.trim();
      if(k==='reviewers'){ c.reviewers=[...new Set(v.split(/[\s,;]+/).map(x=>x.toLowerCase()).filter(x=>/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(x)))]; return; }
      if(k.includes('.')){ const [g,f]=k.split('.'); c[g]=c[g]||{}; if(v) c[g][f]=v; else delete c[g][f]; } else c[k]=v; });
    if(!c.id){ toast('ID required (e.g. CL-B300-US-03)','err'); return; }
    if(isNew) CAP.cat.clusters.push(c); else CAP.cat.clusters[CAP.edit]=c;
    if(await saveCap()) CAP.edit=null; else if(isNew) CAP.cat.clusters.pop(); };
  if($('capDel')) $('capDel').onclick=async()=>{
    const c=CAP.cat.clusters[CAP.edit];
    if(!await askConfirm('Remove this listing from the site?',{sub:(c.public&&c.public.title)||c.id,yes:'Remove',cancel:'Keep'})) return;
    CAP.cat.clusters.splice(CAP.edit,1); CAP.edit=null; saveCap('Removed · press Push live to take it off the site'); };
}

function renderBoard(){
  const items = (DATA.board||[]).slice().sort((a,b)=>(b.updatedAt||'').localeCompare(a.updatedAt||''));
  const e = boardEdit ? (DATA.board||[]).find(x=>x.id===boardEdit) : null;
  const f = e || {title:'',shortSummary:'',detailedContent:'',status:'draft'};
  const k = e ? (f.kind||'General') : 'Supply';   // new items default to Supply; existing untagged = General
  const pub = items.filter(b=>b.status==='published').length;
  const inb = (DATA.board_inbound||[]).slice();   // newest-first (server inserts at 0)
  document.getElementById('pane-board').innerHTML = `
    <div id="capBoard">${capHTML()}</div>
    <div class="section-h">Inbound Requests / Offers${inb.length?` · ${inb.length}`:''} <span class="bf-hint" style="text-transform:none;letter-spacing:0">from visitors clicking “Request / Offer this cluster” on the public board</span></div>
    <div class="table-wrap"><table><thead><tr><th>Type</th><th>Cluster</th><th>From</th><th>Size / Reqs</th><th>Message</th><th>When</th><th></th></tr></thead>
    <tbody>${inb.length?inb.map(r=>{
      const sizeBits=[r.cards&&`${esc(r.cards)} cards`,r.nodes&&`${esc(r.nodes)} nodes`,r.quantity&&`${esc(r.quantity)} GPU`].filter(Boolean).join(' · ');
      const req=r.hard_req||r.additional_info; const reqLabel=r.hard_req?'Hard req':'Info';
      return `<tr>
      <td><span class="pill ${r.kind==='Supply'?'supply':(r.kind==='Demand'?'demand':'qual')}">${esc(r.action==='request'?'Request':r.action==='offer'?'Offer':r.action==='change'?'Change request':(r.action||'—'))}</span></td>
      <td>${esc(r.board_title||'—')}</td>
      <td>${esc(r.name||'')}${r.company?` · ${esc(r.company)}`:''}<div class="sub">${esc(r.email||'')}${r.phone?` · ${esc(r.phone)}`:''}</div></td>
      <td style="max-width:200px">${sizeBits||'—'}${req?`<div class="sub"><b>${reqLabel}:</b> ${esc(req)}</div>`:''}</td>
      <td style="max-width:300px"><div class="sub" style="white-space:pre-wrap">${esc(r.message||'')}</div></td>
      <td class="mono">${esc((r.ts||'').slice(0,10))}</td>
      <td style="white-space:nowrap">${r.added?`<span class="pill won" title="Order ${esc(r.orderId||'')}">✓ In book</span>`:`<button class="btn btn-sm btn-primary" data-inadd="${esc(r.id)}">→ Order book</button>`} <button class="btn btn-sm" data-indel="${esc(r.id)}">Clear</button></td></tr>`;}).join('')
      :'<tr><td colspan="7" class="empty">No inbound yet. When a visitor clicks “Request / Offer this cluster”, it lands here and is emailed to you@example.com.</td></tr>'}</tbody></table></div>
    ${items.length?`<details style="margin-top:18px"><summary class="section-h" style="cursor:pointer">Old board items · ${items.length} · not on the live site (retired July feed)</summary>
    <div class="table-wrap"><table><thead><tr><th>Title</th><th>Summary</th><th>Updated</th><th></th></tr></thead><tbody>${items.map(b=>`<tr>
      <td>${b.kind&&b.kind!=='General'?`<span class="pill ${b.kind==='Supply'?'supply':'demand'}">${esc(b.kind)}</span> `:''}<strong>${esc(b.title)}</strong></td>
      <td class="sub">${esc(b.shortSummary||'')}</td><td class="mono">${esc((b.updatedAt||'').slice(0,10))}</td>
      <td><button class="btn btn-sm" data-bdel="${esc(b.id)}">Archive</button></td></tr>`).join('')}</tbody></table></div></details>`:''}`;
  wireCap(); loadCap();
  document.querySelectorAll('[data-bdel]').forEach(b=>b.onclick=async()=>{
    const item=(DATA.board||[]).find(x=>x.id===b.dataset.bdel)||{};
    if(!await askConfirm('Move this board item to the Archive?',{sub:item.title||b.dataset.bdel,yes:'Archive',cancel:'Keep'})) return;
    softDelete('board',b.dataset.bdel);persist();renderAll();toast('Moved to Archive');});
  document.querySelectorAll('[data-indel]').forEach(b=>b.onclick=async()=>{
    if(!await askConfirm('Move this inbound request to the Archive?',{yes:'Archive',cancel:'Keep'})) return;
    softDelete('board_inbound',b.dataset.indel);persist();renderAll();toast('Moved to Archive');});
  document.querySelectorAll('[data-inadd]').forEach(b=>b.onclick=()=>{
    const r=(DATA.board_inbound||[]).find(x=>x.id===b.dataset.inadd); if(!r) return;
    inboundPending = r.id;
    const side = r.action==='offer' ? 'Offer (supply)' : 'Bid (demand)';
    openForm('orders', null, inboundToOrder(r),
      {banner:`From public board inbound · ${esc(r.name||'')}${r.company?' · '+esc(r.company):''} — review and Save to add this ${side} to the live order book.`});
  });
}

/* ---------- Newsletter ---------- */
// Compose a branded newsletter from Board items and send it AS you@example.com
// to a contact list. Highlight Supply/Demand you pick, add an intro + market notes,
// send a test to yourself, then send for real (BCC fan-out via /api/newsletter/send).
let NL = { subject:'', intro:'', insights:'', recipients:'', test:'you@example.com',
           mode:'all', selected:null };
function contactEmails(){
  const seen=new Set(), out=[];
  (DATA.contacts||[]).forEach(c=>{ const e=(c.email||'').trim();
    if(e && e.includes('@') && !seen.has(e.toLowerCase())){ seen.add(e.toLowerCase()); out.push(e); } });
  return out;
}
function renderNewsletter(){
  const pane=document.getElementById('pane-newsletter'); if(!pane) return;
  const board=(DATA.board||[]).slice().sort((a,b)=>(b.updatedAt||'').localeCompare(a.updatedAt||''));
  // default selection: published Supply/Demand items
  if(NL.selected===null){ NL.selected=new Set(board.filter(b=>b.status==='published'&&(b.kind==='Supply'||b.kind==='Demand')).map(b=>b.id)); }
  const allEmails=contactEmails();
  if(NL.mode==='all') NL.recipients=allEmails.join(', ');
  const hist=(DATA.newsletters||[]);
  const cnt=document.getElementById('c-newsletter'); if(cnt) cnt.textContent=hist.length||'';
  const itemRow=b=>{
    const tag=b.kind&&b.kind!=='General'?`<span class="pill ${b.kind==='Supply'?'supply':'demand'}">${esc(b.kind)}</span> `:'';
    const pub=b.status==='published'?'':' <span class="sub" style="color:var(--faint)">(draft)</span>';
    return `<label class="nl-pick" style="display:flex;gap:9px;align-items:flex-start;padding:8px 10px;border:1px solid var(--border);border-radius:6px;margin-bottom:6px;cursor:pointer">
      <input type="checkbox" data-nlitem="${esc(b.id)}" ${NL.selected.has(b.id)?'checked':''} style="margin-top:3px">
      <span><strong>${tag}${esc(b.title||'')}</strong>${pub}${b.shortSummary?`<div class="sub">${esc(b.shortSummary)}</div>`:''}</span></label>`;
  };
  pane.innerHTML=`
    <div class="section-h" style="margin-top:0">Newsletter — compose &amp; send from <b>you@example.com</b> (with signature + logo)</div>
    <div style="display:grid;grid-template-columns:1fr 340px;gap:20px;align-items:start">
      <div>
        <label style="display:block;margin-bottom:10px">Subject
          <input id="nlSubject" value="${esc(NL.subject)}" placeholder="Counter — this week on the desk" style="width:100%"></label>
        <label style="display:block;margin-bottom:10px">Intro
          <textarea id="nlIntro" rows="3" placeholder="A line or two to open…" style="width:100%">${esc(NL.intro)}</textarea></label>
        <div class="section-h" style="margin:14px 0 8px">Highlight from the board <span class="bf-hint" style="text-transform:none;letter-spacing:0">tick the supply / demand to feature</span></div>
        ${board.length?board.map(itemRow).join(''):'<div class="empty">No board items yet — publish some under the Board tab.</div>'}
        <label style="display:block;margin:14px 0 10px">Market notes <span class="bf-hint">optional — your take on the market</span>
          <textarea id="nlInsights" rows="5" placeholder="What you're seeing in AI compute this week…" style="width:100%">${esc(NL.insights)}</textarea></label>
      </div>
      <div>
        <div class="section-h" style="margin-top:0">Recipients</div>
        <label style="display:block;margin-bottom:6px"><input type="radio" name="nlmode" value="all" ${NL.mode==='all'?'checked':''}> All contacts with email (${allEmails.length})</label>
        <label style="display:block;margin-bottom:8px"><input type="radio" name="nlmode" value="custom" ${NL.mode==='custom'?'checked':''}> Custom list</label>
        <textarea id="nlRecipients" rows="6" ${NL.mode==='all'?'readonly':''} placeholder="emails, comma or newline separated" style="width:100%;font-family:var(--mono);font-size:11px">${esc(NL.recipients)}</textarea>
        <div class="sub" id="nlCount" style="margin:6px 0 14px"></div>
        <div class="section-h">Send a test</div>
        <input id="nlTest" value="${esc(NL.test)}" placeholder="you@company.com" style="width:100%;margin-bottom:8px">
        <button class="btn btn-sm" id="nlSendTest" style="width:100%;margin-bottom:14px">Send test to this address</button>
        <button class="btn btn-primary" id="nlSend" style="width:100%">Send newsletter →</button>
        <div id="nlMsg" class="sub" style="margin-top:10px"></div>
      </div>
    </div>
    ${hist.length?`<div class="section-h" style="margin-top:24px">Sent</div>
      <div class="table-wrap"><table><thead><tr><th>When</th><th>Subject</th><th>Recipients</th><th>Items</th></tr></thead>
      <tbody>${hist.map(h=>`<tr><td class="mono">${esc((h.ts||'').slice(0,16).replace('T',' '))}</td><td>${esc(h.subject||'')}</td><td class="mono">${esc(String(h.sent||h.recipients||0))}</td><td class="mono">${esc(String(h.item_count||0))}</td></tr>`).join('')}</tbody></table></div>`:''}
  `;
  const recipCount=()=>{ const list=parseRecipients(document.getElementById('nlRecipients').value); const el=document.getElementById('nlCount'); if(el) el.textContent=list.length+' recipient'+(list.length===1?'':'s'); return list; };
  document.getElementById('nlSubject').oninput=e=>{const p=e.target.selectionStart;NL.subject=e.target.value;refocus('nlSubject',p);};
  document.getElementById('nlIntro').oninput=e=>{NL.intro=e.target.value;};
  document.getElementById('nlInsights').oninput=e=>{NL.insights=e.target.value;};
  document.getElementById('nlTest').oninput=e=>{NL.test=e.target.value;};
  const recEl=document.getElementById('nlRecipients');
  recEl.oninput=e=>{ NL.recipients=e.target.value; recipCount(); };
  document.querySelectorAll('[name=nlmode]').forEach(r=>r.onchange=e=>{ NL.mode=e.target.value; if(NL.mode==='all')NL.recipients=allEmails.join(', '); renderNewsletter(); });
  document.querySelectorAll('[data-nlitem]').forEach(c=>c.onchange=e=>{ const id=e.target.dataset.nlitem; if(e.target.checked)NL.selected.add(id); else NL.selected.delete(id); });
  document.getElementById('nlSendTest').onclick=()=>sendNewsletter(true);
  document.getElementById('nlSend').onclick=()=>sendNewsletter(false);
  recipCount();
}
function parseRecipients(s){ return (s||'').split(/[\s,;]+/).map(x=>x.trim()).filter(x=>x.includes('@')); }
function nlPayload(){
  const board=(DATA.board||[]);
  const items=[...NL.selected].map(id=>board.find(b=>b.id===id)).filter(Boolean)
    .map(b=>({kind:b.kind||'General', title:b.title||'', summary:b.shortSummary||'', detail:b.detailedContent||''}));
  return { subject:(NL.subject||'').trim(), intro:(NL.intro||'').trim(),
           insights:(NL.insights||'').trim(), items };
}
async function sendNewsletter(test){
  const msg=document.getElementById('nlMsg');
  const payload=nlPayload();
  if(!payload.subject){ msg.textContent='Add a subject first.'; msg.style.color='var(--rose)'; return; }
  let recipients;
  if(test){ recipients=parseRecipients(NL.test); if(!recipients.length){ msg.textContent='Enter a valid test address.'; msg.style.color='var(--rose)'; return; } }
  else{
    recipients=parseRecipients(document.getElementById('nlRecipients').value);
    if(!recipients.length){ msg.textContent='No valid recipients.'; msg.style.color='var(--rose)'; return; }
    if(!confirm(`Send "${payload.subject}" to ${recipients.length} recipient(s)?`)) return;
  }
  payload.recipients=recipients; payload.test=!!test;
  msg.style.color='var(--muted)'; msg.textContent=test?'Sending test…':'Sending…';
  try{
    const r=await fetch('api/newsletter/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const j=await r.json();
    if(j.ok){ msg.style.color='var(--emerald,#2c8a5e)'; msg.textContent=(test?'Test sent':'Sent')+` to ${j.sent} recipient(s)`+(j.batches>1?` in ${j.batches} batches`:'')+'.';
      if(!test){ toast('Newsletter sent to '+j.sent,'ok'); loadState().then(renderAll); } }
    else{ msg.style.color='var(--rose)'; msg.textContent='Failed: '+((j.errors&&j.errors.join('; '))||j.error||'unknown'); }
  }catch(e){ msg.style.color='var(--rose)'; msg.textContent='Could not reach the desk: '+e.message; }
}

/* ---------- Market ---------- */
let charts = {};
/* ---------- Market ----------
   Live GPU & datacenter market dashboard. Data comes from the market-pricing
   pipeline (~/Dev/work/gpu-market-dashboard) via publish_market_metrics.py,
   served same-origin as assets/market_metrics.json (+ market_history.jsonl for
   sparklines/trend). Fully isolated from the Board/Kanban and the rest of the
   desk — this pane owns nothing but its own feed. Green = price up, red = down
   (same convention as the public ticker). Feed drop degrades gracefully. */
const MKT_SEC_LABEL = { h100_dispersion:'floor', h100_hyperscaler_spread:'hyperscaler' };
const MKT_INFRA = ['colo_rate_na','dc_vacancy_na','power_price_us_industrial','dram_spot'];

function mktParts(v,unit){                      // -> {big, small} for value + unit label
  if(v==null || v===undefined) return {big:'—', small:unit||''};
  unit = unit||'';
  if(unit[0]==='$') return {big:(v<0?'−$':'$')+Math.abs(v).toFixed(2), small:unit.slice(1)};
  if(unit.indexOf('%')>=0) return {big:v.toFixed(1)+'%', small:''};
  if(unit.indexOf('¢')>=0) return {big:v.toFixed(2)+'¢', small:unit.replace('¢','')};
  return {big:v.toFixed(2), small:unit};
}
function mktChip(days,delta){                    // green/red directional % chip
  if(delta==null || delta===undefined) return '';
  const dir = delta>0?'up':delta<0?'down':'flat';
  const sign = delta>0?'▲ +':delta<0?'▼ −':'± ';
  return `<span class="mkt-chip ${dir}">${days}d ${sign}${Math.abs(delta).toFixed(1)}%</span>`;
}
function mktSpark(points){                        // inline SVG sparkline from history
  if(points.length<3) return '';
  const w=200,h=34,pad=3, vals=points.map(p=>p.value);
  const min=Math.min(...vals), max=Math.max(...vals), span=(max-min)||1;
  const x=i=>pad+i*(w-2*pad)/(points.length-1);
  const y=v=>h-pad-(v-min)*(h-2*pad)/span;
  const d=vals.map((v,i)=>`${i?'L':'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
  const last=vals.length-1, up=vals[last]>=vals[0], col=up?'#2C8A5E':'#C1497A';
  return `<svg class="mkt-spark" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" role="img" aria-label="trend">`
    + `<path d="${d}" fill="none" stroke="${col}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>`
    + `<circle cx="${x(last).toFixed(1)}" cy="${y(vals[last]).toFixed(1)}" r="3" fill="${col}"/></svg>`;
}
function mktStale(m){
  if(m.stale) return true;
  if(m.cadence==='daily' && m.fetched_at) return (Date.now()-Date.parse(m.fetched_at))>48*3600*1000;
  return false;
}
function mktCard(id,m,history){
  const p=mktParts(m.value,m.unit), stale=mktStale(m);
  const secL=MKT_SEC_LABEL[id]||'';
  const sec=(m.value_secondary!=null&&m.value_secondary!==undefined)
    ? `<span class="mkt-sec">${secL?esc(secL)+' ':''}${mktParts(m.value_secondary,m.unit).big}</span>` : '';
  const chips=[mktChip(7,m.delta_7d),mktChip(30,m.delta_30d)].filter(Boolean).join('');
  const spark=mktSpark(history.filter(e=>e.id===id&&e.value!=null).slice(-30));
  return `<div class="mkt-card${stale?' stale':''}">
    <div class="mkt-top"><span class="mkt-sku">${esc(m.label)}</span>${stale?`<span class="mkt-stale" title="${esc(m.error||'last fetch older than 48h')}">⚠ stale</span>`:''}</div>
    <div class="mkt-medrow"><span class="mkt-med">${p.big}</span>${p.small?`<span class="mkt-unit">${esc(p.small)}</span>`:''}${sec}</div>
    ${m.note?`<div class="mkt-note">${esc(m.note)}</div>`:''}
    ${chips?`<div class="mkt-deltas">${chips}</div>`:''}
    ${spark}
    <div class="mkt-foot"><a href="${esc(safeHref(m.source_url))}" target="_blank" rel="noopener">${esc(m.source_name)}</a><span>${m.as_of?'as of '+esc(m.as_of):'no data yet'}</span></div>
  </div>`;
}
function mktHero(metrics){
  const spotIds=['h100_neocloud_spot','h200_spot','b200_spot'];
  const vals=spotIds.filter(i=>metrics[i]&&metrics[i].value!=null&&!metrics[i].stale).map(i=>metrics[i].value);
  const idx=vals.length?(vals.reduce((a,b)=>a+b,0)/vals.length):null;
  const cards=[`<div class="mkt-hcard idx"><div class="mkt-hlabel">Frontier Index</div>
    <div class="mkt-hval">${idx!=null?'$'+idx.toFixed(2):'—'}</div><div class="mkt-hunit">avg H100·H200·B200 · $/GPU-hr</div></div>`];
  [['h100_neocloud_spot','H100 neo-cloud'],['b200_spot','B200 spot'],['b300_od_median','B300 on-demand']].forEach(([id,lbl])=>{
    const m=metrics[id]; if(!m) return;
    const d=(m.delta_7d!=null?m.delta_7d:m.delta_30d), dir=d>0?'up':d<0?'down':'', p=mktParts(m.value,m.unit);
    cards.push(`<div class="mkt-hcard ${dir}"><div class="mkt-hlabel">${esc(lbl)}</div>
      <div class="mkt-hval">${p.big}</div><div class="mkt-hunit">${esc(p.small||m.unit)}${(d!=null&&d!==0)?' · '+(d>0?'+':'−')+Math.abs(d).toFixed(1)+'% 7d':''}</div></div>`);
  });
  return `<div class="mkt-hero">${cards.join('')}</div>`;
}
function paintMarket(pane,doc,history){
  const metrics=doc.metrics||{}, ids=Object.keys(metrics);
  const fresh=ids.filter(i=>!mktStale(metrics[i])).length, stale=ids.length-fresh;
  const gen=(doc.generated_at||'').replace('T',' ').replace('Z',' UTC');
  const gpuIds=ids.filter(i=>MKT_INFRA.indexOf(i)<0), infraIds=ids.filter(i=>MKT_INFRA.indexOf(i)>=0);
  pane.innerHTML=`
    <div class="mkt-head">
      <div><div class="mkt-title">Live GPU &amp; datacenter market</div>
        <div class="mkt-meta"><span class="mkt-fresh">${fresh} fresh</span>${stale?` <span class="dot">·</span> <span class="mkt-staleN">${stale} stale</span>`:''} <span class="dot">·</span> indicative, sources per card <span class="dot">·</span> generated ${esc(gen)}</div></div>
      <button class="btn btn-sm mkt-refresh" id="mktRefresh">↻ Refresh</button>
    </div>
    ${mktHero(metrics)}
    <div class="chart-box"><h3>Frontier $/GPU-hr over time</h3><div class="chart-canvas-wrap"><canvas id="mktChart"></canvas></div></div>
    <div class="section-h">GPU rental &amp; forward market</div>
    <div class="mkt-grid">${gpuIds.map(i=>mktCard(i,metrics[i],history)).join('')||'<div class="empty">No data</div>'}</div>
    <div class="section-h">Datacenter &amp; power</div>
    <div class="mkt-grid">${infraIds.map(i=>mktCard(i,metrics[i],history)).join('')||'<div class="empty">No data</div>'}</div>`;
  const rb=document.getElementById('mktRefresh'); if(rb) rb.onclick=()=>{ pane.dataset.loaded=''; renderMarket(); };
  drawMarketChart(history);
}
async function loadMarketFeed(){
  const mResp=await fetch('assets/market_metrics.json',{cache:'no-store'});
  if(!mResp.ok) throw new Error('HTTP '+mResp.status);
  const doc=await mResp.json();
  let history=[];
  try{ const h=await fetch('assets/market_history.jsonl',{cache:'no-store'});
    if(h.ok) history=(await h.text()).split('\n').filter(Boolean).map(l=>{try{return JSON.parse(l);}catch(e){return null;}}).filter(Boolean);
  }catch(e){}
  return {doc,history};
}
/* ---------- LinkedIn prospecting ---------- */
var LI_SUM=null, liSortK='confidence', liSortDir=1;   // default: highest-confidence first
var LI_STATUSES=['connected','messaged','invite-sent','invite-received','viewed'];
var LI_CONF_RANK={high:0,med:1,low:2};
function liConf(v){ return LI_CONF_RANK[v]===undefined?3:LI_CONF_RANK[v]; }
function renderLinkedin(){
  // Combined outreach view (30 Nov 2026): daily numbers from scripts/outreach_metrics.py,
  // the order-book matches (ex top-level Matches tab), the LinkedIn network summary and
  // the old manual worklist (collapsed). Copies of the retired tabs: docs/archive/.
  const pane=document.getElementById('pane-linkedin'); if(!pane) return;
  if(pane.dataset.loaded!=='2'){
    pane.innerHTML=`<div id="out-dash"><div class="empty" style="color:var(--muted)">Loading outreach numbers…</div></div>
      <div class="section-h">Order-book matches</div>
      <div class="sub" style="margin:-4px 0 10px">Bids and offers on the book that cross on price, term, quantity and region. Formerly the Matches tab.</div>
      <div id="out-matches"></div>
      <div id="li-body"><div class="empty" style="color:var(--muted)">Loading LinkedIn summary…</div></div>
      <details class="out-legacy"><summary>Manual demand worklist (legacy, HeyReach sends the invites now)</summary><div id="li-worklist"></div></details>`;
    pane.dataset.loaded='2';
  }
  if(OUT) paintOutreach();
  loadOutreach(paintOutreach);
  try{ renderMatches(); }catch(e){ console.error('matches', e); }
  renderWorklist();                                   // independent of the summary feed
  fetch('/api/linkedin/summary').then(r=>r.json()).then(s=>{ LI_SUM=s; liPaint(); }).catch(err=>{
    const b=document.getElementById('li-body');
    if(b) b.innerHTML=`<div class="mkt-err" style="margin:14px 0">Could not load LinkedIn summary (${esc(err.message||err)}). Has the prospecting agent run yet?</div>`;
  });
}

/* ---------- Outreach numbers (campaign follower) ----------
   Target (30 Nov 2026): 30 new people reached a day + 30 follow-ups a day, 3–5
   follow-ups each. Data: /api/outreach-metrics, rebuilt hourly by scripts/outreach_metrics.py
   from HeyReach (LinkedIn), jan@ Gmail (email) and the desk / radar (research). */
var OUT=null, OUT_ERR='', OUT_AT=0;
function loadOutreach(cb, force){
  if(!force && OUT && Date.now()-OUT_AT<60000){ if(cb) cb(); return; }
  fetch('/api/outreach-metrics').then(r=>r.json()).then(d=>{ OUT_AT=Date.now();
    if(d && d.ok){ OUT=d; OUT_ERR=''; } else OUT_ERR=(d&&d.error)||'not ready';
    const c=document.getElementById('c-linkedin'); if(c&&OUT) c.textContent=OUT.kpi.due_today||'';
  }).catch(e=>{ OUT_ERR=e.message||String(e); }).finally(()=>{ if(cb) cb(); });
}
const outPct=v=>v==null?'—':Math.round(v*100)+'%';
function outAgo(iso){ if(!iso) return '—'; const m=Math.round((Date.now()-new Date(iso).getTime())/60000);
  return m<1?'just now':m<60?m+' min ago':m<1440?Math.round(m/60)+' h ago':Math.round(m/1440)+' d ago'; }
function outTile(label, val, sub, target){
  const n=+val||0, pct=target?Math.min(100,Math.round(n/target*100)):null;
  return `<div class="stat"><div class="stat-label">${label}</div>
    <div class="stat-val">${val==null?'—':val}${target?`<span style="font-size:13px;color:var(--faint)"> / ${target}</span>`:''}</div>
    ${target?`<div class="out-meter${n>=target?' ok':''}"><i style="width:${pct}%"></i></div>`:''}
    <div class="stat-sub">${sub||''}</div></div>`;
}
function paintOutreach(){
  const box=document.getElementById('out-dash'); if(!box) return;
  if(!OUT){ box.innerHTML=`<div class="mkt-err" style="margin:6px 0 14px">Outreach numbers not available${OUT_ERR?' ('+esc(OUT_ERR)+')':''}. The sync runs hourly: scripts/outreach_metrics.py.</div>`; return; }
  const o=OUT, k=o.kpi, t=o.targets, hr=o.heyreach||{};
  const sum3=x=>(x.customer||0)+(x.supplier||0)+(x.other||0);
  const stale=(Date.now()-new Date(o.generated).getTime())>3*3600e3;
  const connect = hr.status==='missing'
    ? `<div class="out-connect"><b>Connect HeyReach: add API key.</b> LinkedIn numbers (invites, acceptance, replies, campaigns) stay empty until then. In HeyReach: Settings → Integrations → API → generate key, then on the box save it as <span class="mono">~/.config/scd/token-heyreach.json</span> = <span class="mono">{"api_key": "…"}</span> with <span class="mono">chmod 600</span>. The next hourly sync picks it up.</div>`
    : hr.status==='error' ? `<div class="out-connect"><b>HeyReach sync failed:</b> ${esc(hr.error||'')}</div>` : '';
  const li7=k.li_7d, li30=k.li_30d, e7=k.email_7d, e30=k.email_30d;
  const aw=k.awaiting||{}, awTxt=[0,1,2,3,4].filter(i=>aw[i]).map(i=>`${aw[i]} after ${i?i+' follow-up'+(i>1?'s':''):'first touch'}`).join(' · ');
  const camps=(hr.campaigns||[]);
  const campRows=camps.map(c=>`<tr><td><b>${esc(c.name)}</b><div class="sub">${esc(String(c.status||'').toLowerCase())}</div></td>
      <td class="mono">${c.leads??'—'}</td><td class="mono">${c.sent}</td><td class="mono">${c.accepted}</td><td class="mono">${outPct(c.acc_rate)}</td>
      <td class="mono">${c.messages}</td><td class="mono">${c.replies}</td><td class="mono">${outPct(c.reply_rate)}</td></tr>`).join('');
  const q=o.queue||[];
  const qRows=q.map(x=>`<tr><td><b>${esc(x.name)}</b>${x.email?`<div class="sub mono">${esc(x.email)}</div>`:''}</td><td>${esc(x.company||'—')}</td>
      <td><span class="chip">${x.channel==='linkedin'?'LinkedIn':'Email'}</span></td>
      <td class="mono">#${x.touch}<div class="sub">${x.followups} follow-up${x.followups===1?'':'s'} so far</div></td>
      <td class="mono">${esc(x.last)}</td><td class="mono">${x.overdue_days>0?`<span style="color:var(--rose-ink)">${x.overdue_days} d late</span>`:'today'}</td>
      <td class="wrap">${esc(x.subject||'')}</td>
      <td>${x.link?`<a class="sub" href="${esc(safeHref(x.link))}" target="_blank" rel="noopener">thread↗</a>`:x.url?`<a class="sub" href="${esc(safeHref(x.url))}" target="_blank" rel="noopener">profile↗</a>`:''}</td></tr>`).join('')
    || '<tr><td colspan="8" class="empty">Nobody is due for a follow-up today.</td></tr>';
  const runs=(o.match_runs||[]).map(r=>`<tr><td class="mono">${esc(r.at||'')}</td><td>${esc(r.kind||'')}</td>
      <td class="wrap">${esc(r.what||'')}</td><td class="wrap">${(r.top||[]).map(p=>`<span class="chip" style="margin:1px 3px 1px 0">${esc(p.party)} <span class="mono" style="color:var(--faint)">${p.score}</span></span>`).join('')}</td></tr>`).join('')
    || '<tr><td colspan="4" class="empty">No scd-match runs yet.</td></tr>';
  const radar=(o.radar_pending||[]).map(r=>`<tr><td><b>${esc(r.name)}</b></td><td>${esc(r.kind||'')}</td>
      <td class="mono">${r.amount_usd?'$'+Math.round(r.amount_usd/1e6)+'M':'—'}${r.round?' · '+esc(r.round):''}</td><td>${esc(r.need||'')}</td>
      <td class="mono">${esc(r.first_seen||'')}</td><td>${r.drafted?'<span class="pill nego">draft in #admin</span>':'<span class="pill qual">new</span>'}</td></tr>`).join('')
    || '<tr><td colspan="6" class="empty">No open radar prospects.</td></tr>';
  box.innerHTML=`
    <div class="filter"><div class="section-h" style="margin:0">Outreach · today ${esc(o.today)}</div><div class="spacer"></div>
      <span class="sub"${stale?' style="color:var(--rose-ink)"':''}>synced ${outAgo(o.generated)} · hourly</span>
      <button class="btn btn-sm" id="outRefresh">↻ Refresh</button></div>
    ${connect}
    <div class="out-kpis">
      ${outTile('New people reached today', k.new_today, `7-day avg ${k.new_7d_avg} · email + LinkedIn invites`, t.new)}
      ${outTile('Follow-ups today', k.fu_today, `7-day avg ${k.fu_7d_avg} · ${k.due_today} due now`, t.followups)}
      ${outTile('LinkedIn acceptance', outPct(li30.acc_rate), `30 d · ${li30.accepted} of ${li30.sent} invites`)}
      ${outTile('Reply rate LinkedIn', outPct(li30.reply_rate), `30 d · ${li30.replies} replies`)}
      ${outTile('Reply rate email', outPct(e30.reply_rate), `30 d · ${e30.replied} of ${e30.reached} people`)}
      ${outTile('Customers added', k.research_today.customer, `today · ${k.research_7d.customer} in 7 d`)}
      ${outTile('Suppliers added', k.research_today.supplier, `today · ${k.research_7d.supplier} in 7 d`)}
      ${outTile('Other added', k.research_today.other, `today · ${k.research_7d.other} in 7 d (brokers, DeskaaS, …)`)}
    </div>
    <div class="out-grid">
      <div class="chart-box"><h3>People reached per day · new + follow-ups · last 30 days</h3><div style="position:relative;height:210px"><canvas id="outChart" aria-label="New and follow-up touches per day"></canvas></div>
        <div class="out-note">Dashed line: target ${t.new} new + ${t.followups} follow-ups = ${t.new+t.followups} a day. Dotted: 7-day average.</div></div>
      <div class="chart-box"><h3>Research: companies added per day · last 30 days</h3><div style="position:relative;height:210px"><canvas id="outResChart" aria-label="Companies added per day"></canvas></div>
        <div class="out-note">First time a company shows up on the desk, in the compute radar or in a HeyReach lead list${o.research_tracked_since?` (tracked since ${esc(o.research_tracked_since)})`:''}.</div></div>
    </div>
    <div class="section-h">By channel</div>
    <div class="table-wrap"><table><thead><tr><th>Channel</th><th>Window</th><th style="text-align:right">New reached</th><th style="text-align:right">Follow-ups</th>
      <th style="text-align:right">Accepted</th><th style="text-align:right">Acceptance</th><th style="text-align:right">Replies</th><th style="text-align:right">Reply rate</th></tr></thead><tbody>
      ${[['LinkedIn (HeyReach)','7 d',li7],['','30 d',li30]].map(([n,w,x])=>`<tr><td><b>${n}</b></td><td>${w}</td><td class="mono" style="text-align:right">${x.sent}</td><td class="mono" style="text-align:right">${x.messages}</td>
        <td class="mono" style="text-align:right">${x.accepted}</td><td class="mono" style="text-align:right">${outPct(x.acc_rate)}</td><td class="mono" style="text-align:right">${x.replies}</td><td class="mono" style="text-align:right">${outPct(x.reply_rate)}</td></tr>`).join('')}
      ${[['Email (jan@)','7 d',e7],['','30 d',e30]].map(([n,w,x])=>`<tr><td><b>${n}</b></td><td>${w}</td><td class="mono" style="text-align:right">${x.reached}</td><td class="mono" style="text-align:right">${x.followups}</td>
        <td class="mono" style="text-align:right">—</td><td class="mono" style="text-align:right">—</td><td class="mono" style="text-align:right">${x.replied}</td><td class="mono" style="text-align:right">${outPct(x.reply_rate)}</td></tr>`).join('')}
    </tbody></table></div>
    <div class="out-note">LinkedIn: new = connection requests sent, follow-ups = messages sent, reply rate = replies ÷ conversations started (HeyReach's definition). Email: people whose first cold email went out in the window; a reply anywhere from them counts.</div>
    ${camps.length?`<div class="section-h">HeyReach campaigns · last 60 days</div><div class="table-wrap"><table><thead><tr><th>Campaign</th><th>Leads</th><th>Invites</th><th>Accepted</th><th>Acceptance</th><th>Messages</th><th>Replies</th><th>Reply rate</th></tr></thead><tbody>${campRows}</tbody></table></div>`:''}
    <div class="section-h">Follow-ups due today (${k.due_today}${q.length<k.due_today?', showing '+q.length:''})</div>
    <div class="sub" style="margin:-4px 0 10px">Spacing ${t.gaps.join(', ')} days after the previous touch, at most ${t.max_followups} follow-ups, stops on any reply.${awTxt?' Waiting for a reply: '+awTxt+'.':''}</div>
    <div class="table-wrap"><table><thead><tr><th>Name</th><th>Company</th><th>Channel</th><th>Touch</th><th>Last touch</th><th>Due</th><th>Thread</th><th></th></tr></thead><tbody>${qRows}</tbody></table></div>
    <div class="section-h">Supply → buyer matching (scd-match, latest runs)</div>
    <div class="table-wrap"><table><thead><tr><th>Run</th><th>Side</th><th>Offer / ask</th><th>Top parties</th></tr></thead><tbody>${runs}</tbody></table></div>
    <div class="section-h">Compute radar: prospects not contacted yet</div>
    <div class="table-wrap"><table><thead><tr><th>Company</th><th>Kind</th><th>Raised</th><th>Need</th><th>Found</th><th>Status</th></tr></thead><tbody>${radar}</tbody></table></div>
    ${(o.errors||[]).length?`<div class="out-note" style="color:var(--rose-ink)">Sync warnings: ${o.errors.map(esc).join(' · ')}</div>`:''}`;
  document.getElementById('outRefresh').onclick=()=>loadOutreach(paintOutreach, true);
  drawOutreachCharts(o);
}
function drawOutreachCharts(o){
  if(!window.Chart) return;
  const css=getComputedStyle(document.documentElement), v=(n,f)=>(css.getPropertyValue(n)||f).trim();
  const muted=v('--faint','#9C9B90'), ink=v('--ink','#0B0C0D'), c1=v('--gold','#2F6E8F'), c2=v('--brass','#6FA6C9'),
        mint=v('--mint-ink','#2C8A5E'), rose=v('--rose-ink','#C1497A');
  const s=(o.series||[]).slice(-30), labels=s.map(d=>d.d.slice(5));
  const tot=s.map(d=>d.new+d.fu), all=(o.series||[]).map(d=>d.new+d.fu), off=(o.series||[]).length-s.length;
  const avg=s.map((_,i)=>{ const j=off+i, w=all.slice(Math.max(0,j-6),j+1); return +(w.reduce((a,b)=>a+b,0)/w.length).toFixed(1); });
  const target=o.targets.new+o.targets.followups;
  const scales={x:{stacked:true,ticks:{color:muted,maxTicksLimit:10,font:{size:10}},grid:{display:false}},
    y:{stacked:true,beginAtZero:true,ticks:{color:muted,precision:0,font:{size:10}},grid:{color:'rgba(127,127,127,0.12)'}}};
  const legend={display:true,position:'bottom',labels:{color:muted,boxWidth:10,font:{size:10}}};
  const el=document.getElementById('outChart');
  if(el){ if(charts.out) charts.out.destroy();
    charts.out=new Chart(el,{type:'bar',data:{labels,datasets:[
      {label:'New people',data:s.map(d=>d.new),backgroundColor:c1,borderRadius:3,maxBarThickness:16,stack:'a',order:2},
      {label:'Follow-ups',data:s.map(d=>d.fu),backgroundColor:c2,borderRadius:3,maxBarThickness:16,stack:'a',order:2},
      {label:'Target '+target,type:'line',data:s.map(()=>target),borderColor:rose,borderDash:[5,4],borderWidth:1.5,pointRadius:0,stack:'t',order:1},
      {label:'7-day avg',type:'line',data:avg,borderColor:ink,borderDash:[2,3],borderWidth:1.5,pointRadius:0,stack:'v',order:1}]},
      options:{responsive:true,maintainAspectRatio:false,animation:false,plugins:{legend,
        tooltip:{callbacks:{footer:items=>{ const d=s[items[0].dataIndex]; return `email ${d.email_new} new / ${d.email_fu} fu · LinkedIn ${d.li_sent} invites / ${d.li_messages} msgs · total ${tot[items[0].dataIndex]}`; }}}},scales}}); }
  const el2=document.getElementById('outResChart');
  if(el2){ if(charts.outRes) charts.outRes.destroy();
    charts.outRes=new Chart(el2,{type:'bar',data:{labels,datasets:[
      {label:'Customers',data:s.map(d=>d.res_co.customer),backgroundColor:mint,borderRadius:3,maxBarThickness:16},
      {label:'Suppliers',data:s.map(d=>d.res_co.supplier),backgroundColor:c1,borderRadius:3,maxBarThickness:16},
      {label:'Other',data:s.map(d=>d.res_co.other),backgroundColor:muted,borderRadius:3,maxBarThickness:16}]},
      options:{responsive:true,maintainAspectRatio:false,animation:false,plugins:{legend,
        tooltip:{callbacks:{footer:items=>{ const d=s[items[0].dataIndex], p=d.res_people, src=Object.entries(d.res_src||{}).map(([a,b])=>a.replace(/_/g,' ')+' '+b).join(', ');
          return `people added: ${p.customer+p.supplier+p.other}${src?'\n'+src:''}`; }}}},scales}}); }
}
function liPaint(){
  const s=LI_SUM, b=document.getElementById('li-body'); if(!s||!b) return;
  const chip=(l,v)=>`<div class="li-chip"><div class="li-chip-n">${v==null?'—':v}</div><div class="li-chip-l">${l}</div></div>`;
  const gen=s.generatedAt?new Date(s.generatedAt).toLocaleString():'—';
  b.innerHTML=`
    <div class="li-head">
      <div class="li-title">LinkedIn network (from your LinkedIn exports)</div>
      <div class="li-actions">
        <a class="btn btn-sm" href="/linkedin/overview" target="_blank" rel="noopener">Full overview ↗</a>
        <a class="btn btn-sm" href="/linkedin/followups" target="_blank" rel="noopener">Follow-ups ↗</a>
      </div>
    </div>
    <div class="li-chips">
      ${chip('people',s.total)}${chip('GPU-relevant',s.gpuRelevant)}${chip('two-way DMs',s.twoWay)}
      ${chip('review queue',s.pending)}${chip('to greet',s.greet)}${chip('to nudge',s.nudge)}
    </div>
    <div class="li-foot">Overview generated ${esc(gen)} · refreshed daily</div>`;
}
function liOverride(body, msg){
  fetch('/api/linkedin/override',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
    .then(r=>r.json()).then(d=>{
      if(!d.ok){ toast('LinkedIn: '+(d.error||'edit failed'),'err'); return; }
      toast('LinkedIn: '+msg,'ok');
      renderLinkedin();   // re-fetch so the change (and re-derived counts) show
    }).catch(e=>toast('LinkedIn: '+(e.message||e),'err'));
}

/* ---------- Daily demand worklist (interactive tick-off) ----------
   The top demand contacts, SF-first, each with two tick-boxes: connection
   request sent + DM sent. A tick writes a timestamp straight to the demand
   mirror AND the master .xlsx (api/longlist-edit, fields conn_sent / dm_sent),
   so it shows in the /demand sheet too and survives the next sync. */
var WL_SFRE=/san franc|bay area|palo alto|menlo|mountain view|sunnyvale|santa clara|berkeley|oakland|stanford|redwood city|san mateo|san jose|cupertino/i;
// Worklist day follows YOUR local (browser) clock — it resets at your midnight,
// which is the correct behaviour. One-day floor at 2026-09-08 so today can
// preview the next-day reset ahead of the local rollover; from tomorrow the
// floor is a no-op and it's pure browser clock.
function wlServerDate(){ const d=new Date(),p=n=>String(n).padStart(2,'0');
  const b=d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate());
  return b<'2026-09-08'?'2026-09-08':b; }
function wlStamp(){ const d=new Date(), p=n=>String(n).padStart(2,'0');
  return wlServerDate()+' '+p(d.getHours())+':'+p(d.getMinutes()); }
function wlToday(){ return wlServerDate(); }
// Tick label next to a box: today's ticks read "07:40 · jan" in a fixed-width slot,
// so ticking never changes the column widths (the boxes used to jump sideways).
function wlTickLabel(v){ v=String(v||'').trim(); const t=wlToday(); return v.startsWith(t+' ')?v.slice(t.length+1):v; }
function wlTickDate(v){ const m=String(v||'').match(/(\d{4}-\d{2}-\d{2})/); return m?m[1]:''; }
// Split the demand book into: TOP = contacts still to reach out to (unworked),
// filled up to 50 minus whatever was completed today; BOTTOM = contacts reached
// out to TODAY. Both derive from the tick timestamps, so the bottom section
// clears itself when the local date rolls over (yesterday's completed become
// plain "worked" rows and drop out of both lists — still counted in the totals).
// Offtake priority score — mirrors scripts/daily_outreach.py so the dashboard
// worklist and the daily email rank identically.
var WL_US=/united states|,\s*ca\b|california|new york|boston|seattle|austin|los angeles/i;
var WL_FRONT=/model lab|foundation model|frontier|physical ai|robot/i, WL_EDGE=/edge|silicon|storage|egress|tiny/i;
function wlFundingM(notes){ let best=0,m; const re=/\$\s?(\d+(?:\.\d+)?)\s*([bm])/gi;
  while((m=re.exec(notes||''))){ const v=parseFloat(m[1])*(m[2].toLowerCase()==='b'?1000:1); if(v>best) best=v; }
  return best; }
function offtakeTier(r){ const n=(r.notes||'').toLowerCase();
  if(n.includes('supply-side')||n.includes('off-icp')) return 'X';
  if(wlFundingM(n)>=200) return 'A';
  if(WL_FRONT.test(r.segment||'')) return 'A';
  if(WL_EDGE.test(r.segment||'')) return 'C';
  return 'B'; }
function offtakeScore(r){ const loc=r.location||'', tr=(r.tier||'').toUpperCase();
  return (WL_SFRE.test(loc)?40:(WL_US.test(loc)?12:0))+({A:40,B:20,C:0,X:-1000}[offtakeTier(r)])
    +Math.min(15,wlFundingM(r.notes)/40)+(tr==='HOT'?8:tr==='WARM'?4:0)+((r.linkedin||'').trim()?4:0); }
const wlWorked=r=>!!(String(r.conn_sent||'').trim()||String(r.dm_sent||'').trim());
// One visit = from opening the worklist until you leave the tab. Within a visit
// nothing moves: a row you tick keeps its slot (WL_KEEP) and the ranking is frozen
// (WL_RANK), so the row under the cursor is always the one you were working on.
// Ticked rows join "Completed" the next time the tab is opened.
let WL_KEEP=new Set(), WL_RANK=new Map();
function wlNewVisit(){ WL_KEEP=new Set(); WL_RANK=new Map(); }
function worklistData(){
  const supRE=/supply-side|off-icp/i, today=wlToday();
  const pool=(DATA.demand||[]).filter(r=>(r.company||r.domain)&&!supRE.test(r.notes||'')&&!String(r.archived||'').trim());
  const doneToday=r=>wlTickDate(r.conn_sent)===today||wlTickDate(r.dm_sent)===today;
  const kept=r=>WL_KEEP.has(r.id);
  const completed=pool.filter(r=>wlWorked(r)&&doneToday(r)&&!kept(r))
    .sort((a,b)=>String(b.dm_sent||b.conn_sent||'').localeCompare(String(a.dm_sent||a.conn_sent||'')));
  const open=pool.filter(r=>!wlWorked(r)||kept(r));
  open.forEach(r=>{ if(!WL_RANK.has(r.id)) WL_RANK.set(r.id, offtakeScore(r)); r._ws=WL_RANK.get(r.id); });
  open.sort((a,b)=>b._ws-a._ws||(a.company||'').localeCompare(b.company||'', undefined,{sensitivity:'base'}));
  return {top:open.slice(0, Math.max(0, 50-completed.length)), completed,
          doneN:pool.filter(r=>wlWorked(r)&&doneToday(r)).length};
}
// Personalised LinkedIn connection note for a worklist row. Kept well under
// LinkedIn's ~300-char invite-note cap. Evergreen on purpose: no events, news or
// dates, so a note is never stale. Personalisation comes from the row itself —
// first name, role bucket (from the title), company and offtake tier — and the
// phrasing rotates deterministically per person (hash of the row id) so a day's
// 50 invites don't all read identically. No brokering / SCD wording; the ask is
// simply to connect and exchange on compute. Paired with the "Copy note" button.
function wlFirstName(name){ const toks=String(name||'').trim().split(/\s+/).filter(t=>!/^(dr|mr|mrs|ms|prof|sir|mx)\.?$/i.test(t));
  const p=toks[0]||''; return /^[A-Za-z][A-Za-z'\-]+$/.test(p)?p:''; }
function wlHash(s){ let h=0; for(const c of String(s)) h=(h*31+c.charCodeAt(0))>>>0; return h; }
function wlConnNote(r){
  const fn=wlFirstName(r.name), hi=fn?`Hi ${fn}`:'Hi';
  const co=String(r.company||'').trim(), t=String(r.title||'').toLowerCase();
  const tier=offtakeTier(r), h=wlHash(r.id||co||r.name||'');
  const role = /found|ceo|cto|coo|chief|vp|vice|head|director/.test(t) ? 'exec'
             : /infra|platform|sre|devops|gpu|hpc|cloud|hardware|systems/.test(t) ? 'infra'
             : /research|scientist|science|ml engineer|machine learning/.test(t) ? 'research' : '';
  const hooks={
    exec:    co?[`what you're building at ${co} looks really interesting`,
                 `I've been following what ${co} is doing and wanted to reach out`]
               :[`I enjoy connecting with people building in AI`],
    infra:     [`always great to meet people running GPU infrastructure hands-on`,
                `I like comparing notes with people close to the metal on AI infrastructure`],
    research:co?[`the work coming out of ${co} caught my eye`,
                 `your work on the research side caught my eye`]
               :[`your work on the research side caught my eye`],
    '':      co?[`came across your profile and ${co} stood out to me`,
                 `I'm building out my network in AI infrastructure and ${co} stood out`]
               :[`I'm building out my network in AI infrastructure`]};
  const asks={
    A:["I'd love to connect and exchange on compute capacity for large-scale training",
       "would love to swap perspectives on securing training capacity at scale"],
    B:["I'd love to connect and exchange on compute capacity and potential synergies",
       "happy to share what I'm seeing in the GPU capacity market — would be great to connect"],
    C:["I'd love to connect and exchange on compute for inference and the edge",
       "would be great to connect and compare notes on inference/edge compute"]};
  // h is unsigned: shift with >>> (>> turns the upper half negative → index -1 → no phrase)
  const pool=asks[tier]||asks.B;
  const hook=hooks[role][h%hooks[role].length], ask=pool[(h>>>3)%pool.length];
  let note=`${hi}, ${hook}. ${ask.charAt(0).toUpperCase()+ask.slice(1)}.`;
  if(note.length>300) note=`${hi}, I'm building out my network in AI infrastructure. I'd love to connect and exchange on compute capacity and potential synergies.`;
  return note;
}
function renderWorklist(){
  const box=document.getElementById('li-worklist'); if(!box) return;
  const {top, completed, doneN}=worklistData();
  const todo=top.filter(r=>!wlWorked(r)).length, held=top.length-todo;
  // all-time totals across the whole demand book, split by who reached out
  let oT=0,oJ=0,oM=0,oArch=0;
  (DATA.demand||[]).forEach(r=>{ const c=String(r.conn_sent||''),m=String(r.dm_sent||'');
    if(c.trim()||m.trim()) oT++;
    if(String(r.archived||'').trim()) oArch++;
    const s=(c+' '+m).toLowerCase();
    if(/·\s*me/.test(s)) oJ++; if(/·\s*partner/.test(s)) oM++; });
  const dstr=new Date(wlServerDate()+'T12:00:00').toLocaleDateString(undefined,{weekday:'short',day:'numeric',month:'short',year:'numeric'});
  const tierPill=t=>({HOT:'won',WARM:'nego',COLD:'qual'}[(t||'').toUpperCase()]||'qual');
  const stat=(n,l)=>`<div class="li-chip"><div class="li-chip-n">${n}</div><div class="li-chip-l">${l}</div></div>`;
  const chk=(r,f)=>{ const on=!!String(r[f]||'').trim();
    return `<label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;white-space:nowrap">`
      +`<input type="checkbox" data-id="${esc(r.id)}" data-field="${f}"${on?' checked':''}>`
      +`<span title="${on?esc(String(r[f])):''}" style="display:inline-block;width:66px;overflow:hidden;text-overflow:ellipsis;font-size:10px;color:var(--muted)">${on?esc(wlTickLabel(r[f])):''}</span></label>`; };
  const fitColor={A:'#137333',B:'#1a56db',C:'#999'};
  const rowHtml=r=>{ const ot=offtakeTier(r); return `<tr${wlWorked(r)&&WL_KEEP.has(r.id)?' style="opacity:.5"':''}>
        <td><strong>${esc(r.company||r.domain)}</strong></td>
        <td>${esc(r.name||'—')}${r.title?`<div class="sub">${esc(r.title)}</div>`:''}</td>
        <td>${esc(r.location||'—')}</td>
        <td>${r.tier?`<span class="pill ${tierPill(r.tier)}">${esc(r.tier)}</span>`:'—'}</td>
        <td><strong style="color:${fitColor[ot]||'#999'}" title="Offtake fit: A=frontier/foundation lab, B=applied AI buyer, C=edge">${ot}</strong></td>
        <td>${r.linkedin
          ? `<a href="${esc(safeHref(r.linkedin))}" target="_blank" rel="noopener" class="sub">open↗</a>`
          : `<input class="wl-li" data-id="${esc(r.id)}" placeholder="paste LinkedIn URL…" style="font:11px inherit;padding:2px 5px;border:1px solid var(--border2);border-radius:5px;background:var(--surface);color:var(--text);width:148px">`}</td>
        <td><button class="wl-copy" data-id="${esc(r.id)}" title="Copy the personalised connection note — paste it into the LinkedIn invite" style="font:11px inherit;padding:3px 8px;border:1px solid var(--border2);border-radius:6px;background:var(--surface);color:var(--text);cursor:pointer;white-space:nowrap">⧉ Copy note</button></td>
        <td>${chk(r,'conn_sent')}</td><td>${chk(r,'dm_sent')}</td>
        <td><span class="wl-arch" data-id="${esc(r.id)}" title="Can't find / not a fit — archive &amp; remove from the list" style="cursor:pointer;color:var(--faint);font-size:11px;white-space:nowrap">archive ✕</span></td></tr>`; };
  const table=(rows,empty)=>`<div class="table-wrap"><table><thead><tr>
      <th>Company</th><th>Contact</th><th>Location</th><th>Tier</th><th>Fit</th><th>LinkedIn</th><th>Note</th><th>Conn req</th><th>DM</th><th></th></tr></thead>
      <tbody>${rows.map(rowHtml).join('')||`<tr><td colspan="10" class="empty">${empty}</td></tr>`}</tbody></table></div>`;
  box.innerHTML=`
    <div class="li-chips" style="margin:2px 0 16px">
      ${stat(oT,'reached out (total)')}${stat(doneN+' / 50','worked today')}${stat(oArch,'archived')}
    </div>
    <div class="li-head"><div class="li-title">Daily demand worklist — ${esc(dstr)}</div></div>
    <div class="li-sub">${todo} still to reach out to${held?` · ${held} ticked just now stay in place and move to Completed when you reopen this tab`:''}</div>
    ${table(top,'All caught up — nothing left to reach out to today.')}
    <div class="li-head" style="margin-top:22px"><div class="li-title">Completed demand worklist — ${esc(dstr)}</div></div>
    <div class="li-sub">${completed.length} reached out today · clears when the date changes</div>
    ${table(completed,'Nothing completed yet today.')}`;
  box.querySelectorAll('input[type=checkbox][data-field]').forEach(cb=>cb.addEventListener('change',()=>saveWorklistTick(cb)));
  box.querySelectorAll('input.wl-li').forEach(inp=>{
    inp.addEventListener('keydown',e=>{ if(e.key==='Enter'){ e.preventDefault(); inp.blur(); }});
    inp.addEventListener('change',()=>saveWorklistLinkedin(inp)); });
  box.querySelectorAll('.wl-arch').forEach(el=>el.addEventListener('click',()=>saveWorklistArchive(el.dataset.id)));
  box.querySelectorAll('.wl-copy').forEach(el=>el.addEventListener('click',()=>copyWorklistNote(el)));
}
// Copy the personalised connection note to the clipboard so it's one paste into
// the LinkedIn invite. Uses the async Clipboard API where available (HTTPS /
// localhost) and falls back to execCommand for plain-http desk access, or when
// the browser refuses the API (tab not focused, permission blocked).
async function copyWorklistNote(btn){
  const id=btn.dataset.id, row=(DATA.demand||[]).find(r=>r.id===id);
  if(!row){ toast('Copy failed: row not found — reload the desk','err'); return; }
  const old=btn.textContent;
  try{
    const note=wlConnNote(row);
    let done=false;
    if(navigator.clipboard&&navigator.clipboard.writeText){ try{ await navigator.clipboard.writeText(note); done=true; }catch(e){} }
    if(!done){ const ta=document.createElement('textarea'); ta.value=note; ta.style.position='fixed'; ta.style.top='-1000px'; ta.style.opacity='0';
      document.body.appendChild(ta); ta.focus(); ta.select(); done=document.execCommand('copy'); document.body.removeChild(ta); }
    if(!done) throw new Error('the browser blocked clipboard access');
    btn.textContent='Copied ✓'; setTimeout(()=>{ btn.textContent=old; },1400);
    toast('Connection note copied — paste it into the LinkedIn invite','ok');
  }catch(e){ toast('Copy failed: '+e.message,'err'); }
}
// Worklist saves. A tick, an archive or a pasted LinkedIn URL shows at once and is
// saved in the background, one request at a time: every save rewrites the master
// .xlsx (~5 s). Waiting for it used to freeze the box and then redraw the table
// under the cursor, so the next click landed on a different contact.
let wlChain=Promise.resolve(), wlPending=0;
function wlSave(id, field, value, what, renderDelay){
  const find=()=>(DATA.demand||[]).find(r=>r.id===id);
  const row=find(); if(!row) return;
  const prev=row[field]||'';
  row[field]=value;                                    // optimistic
  wlPending++; setSync('local','saving '+wlPending+'…');
  if(renderDelay) setTimeout(renderWorklist, renderDelay); else renderWorklist();
  wlChain=wlChain.then(async()=>{
    let err='', j=null;
    try{
      const r=await fetch('api/longlist-edit',{method:'POST',
        headers:{'Content-Type':'text/plain;charset=utf-8'},
        body:JSON.stringify({collection:'demand',id,field,value})});
      j=await r.json().catch(()=>null);
      if(!r.ok||!j||!j.ok) err=(j&&j.error)||('HTTP '+r.status);
    }catch(e){ err=e.message; }
    wlPending--;
    const cur=find(), mine=cur&&(cur[field]||'')===value;   // false once it was changed again
    if(err){
      if(mine) cur[field]=prev;
      toast(what+' not saved: '+err,'err'); renderWorklist();
    }else{
      if(j.rev!=null) REV=j.rev;                           // keep our base rev in step
      if(mine&&j.value!=null){ cur[field]=j.value; wlStampCell(id,field,j.value); }   // server appends "· who"
      saveSnapshot();
      if(!(j.master&&j.master.ok)) toast(what+' saved on desk — master write failed, reverts on next sync','err');
    }
    setSync(wlPending?'local':'online', wlPending?'saving '+wlPending+'…':'saved');
  });
}
// A finished save only touches the one timestamp label — no table redraw mid-work.
function wlStampCell(id, field, value){
  document.querySelectorAll('#li-worklist input[type=checkbox]').forEach(cb=>{
    const el=cb.nextElementSibling;
    if(cb.dataset.id===id&&cb.dataset.field===field&&el){ el.textContent=wlTickLabel(value); el.title=value; } });
}
window.addEventListener('beforeunload', e=>{ if(wlPending){ e.preventDefault(); e.returnValue=''; } });
function saveWorklistTick(cb){
  WL_KEEP.add(cb.dataset.id);                          // the row stays where it is
  wlSave(cb.dataset.id, cb.dataset.field, cb.checked?wlStamp():'', cb.dataset.field==='conn_sent'?'Connection request':'DM');
}
// Paste a LinkedIn URL into a blank worklist row -> saves to the demand mirror
// AND the master sheet (field linkedin, via api/longlist-edit), then the row
// re-renders with a live profile link. The redraw waits a moment so the click
// that took focus out of the box (usually a tick box) still lands.
function saveWorklistLinkedin(inp){
  const value=(inp.value||'').trim();
  if(value) wlSave(inp.dataset.id, 'linkedin', value, 'LinkedIn URL', 300);
}
// Archive a contact you can't find / that's not a fit — drops it off the
// worklist + daily email. Stamped who/when to the master sheet; reversible by
// clearing the Archived cell in the Demand tab.
function saveWorklistArchive(id){
  wlSave(id, 'archived', wlStamp(), 'Archive');
  toast('Archived — removed from outreach (undo in the Demand tab)','ok');
}
function renderMarket(){
  const pane=document.getElementById('pane-market'); if(!pane) return;
  if(pane.dataset.loaded!=='1')
    pane.innerHTML=`<div class="mkt-head"><div class="mkt-title">Live GPU &amp; datacenter market</div></div><div class="empty" style="padding:22px 2px;color:var(--muted)">Loading live market data…</div>`;
  loadMarketFeed().then(({doc,history})=>{ pane.dataset.loaded='1'; paintMarket(pane,doc,history); })
    .catch(err=>{ if(pane.dataset.loaded!=='1')
      pane.innerHTML=`<div class="mkt-head"><div class="mkt-title">Live GPU &amp; datacenter market</div></div>
        <div class="mkt-err">Could not load the market feed (${esc(err.message||err)}). The pipeline may not have published yet — run <code>publish_market_metrics.py</code> or check the daily refresh.</div>`; });
}
function drawMarketChart(history){
  const el=document.getElementById('mktChart'); if(!el||!window.Chart) return;
  const series=[['h100_neocloud_spot','H100','#5A51C4'],['h200_spot','H200','#2E70B6'],
                ['b200_spot','B200','#C1497A'],['b300_od_median','B300','#2C8A5E']];
  const ok=new Set(series.map(s=>s[0]));
  const dates=[...new Set(history.filter(h=>ok.has(h.id)).map(h=>h.date))].sort();
  const box=el.closest('.chart-box');
  if(dates.length<2){ if(box) box.innerHTML='<h3>Frontier $/GPU-hr over time</h3><div class="mkt-note" style="padding:6px 0 2px">History builds daily — the trend chart appears once there are at least two days of readings.</div>'; return; }
  const ds=series.map(([id,label,color])=>({label,borderColor:color,backgroundColor:'transparent',tension:.3,
    borderWidth:2,pointRadius:0,spanGaps:true,
    data:dates.map(d=>{const h=history.find(x=>x.date===d&&x.id===id);return h?num(h.value):null;})}));
  if(charts.mkt) charts.mkt.destroy();
  charts.mkt=new Chart(el,{type:'line',data:{labels:dates,datasets:ds},
    options:{responsive:true,maintainAspectRatio:false,animation:false,resizeDelay:120,
      plugins:{legend:{labels:{color:'#6B6A61',boxWidth:12,font:{size:11}}}},
      scales:{x:{ticks:{color:'#9C9B90',maxTicksLimit:8,font:{size:10}},grid:{color:'rgba(23,22,15,0.06)'}},
        y:{ticks:{color:'#9C9B90',font:{size:10},callback:v=>'$'+v},grid:{color:'rgba(23,22,15,0.06)'}}}}});
}

/* ---------- Economics: deal commission & liquidity calculator ----------
   One deal in, SCD's commission out, and when the cash actually lands.
   Commission is pay-when-paid: SCD earns its share of every customer payment the
   supplier receives (downpayment first, then the monthly invoices), invoices the
   supplier N days after that payment lands and is paid on the supplier's terms.
   Scenarios save as desk records (DATA.economics), so they sync to every device. */
const ECO_GPU = {B300:{g:8,p:4.00}, GB300:{g:4,p:4.50}, B200:{g:8,p:3.50}, H200:{g:8,p:2.80}, H100:{g:8,p:2.10}, Other:{g:8,p:2.50}};
// A broker-referral model: a marginal fee on Total Contract Value,
// each rate applying only to the slice of TCV inside its band (caps in $M : rate %).
// Editable per provider, so any tiered counterparty can be modelled and compared.
const ECO_TIERS_DEFAULT = '25:2.00, 100:1.00, 250:0.50, ∞:0.25';
const ECO_DEFAULT = {name:'32× B300 · 36 mo · $0.05', gpu:'B300', nodes:32, gpn:8, price:4.00, tcv:'', term:36,
  mode:'hr', rate:0.05, pct:2, tiers:ECO_TIERS_DEFAULT, provider:'', signed:'2026-10-01', dp:20, dpDate:'2026-10-15', start:'2026-11-01',
  custNet:0, dpMode:'spread', invLag:5, net:30};
// distinct series colours for the provider-comparison overlay
const ECO_CMP_COLORS = ['#0B0C0D','#6FA6C9','#C98B3A','#5B8C5A','#9C6FB0','#B0545A','#3A7CA5','#C9A23A'];
let ECO = null;

// Parse "cap:rate" tier bands ($M cap : % rate; ∞/inf/blank = top band) into [[capUSD,rateFrac],…].
function ecoParseTiers(str){
  const bands = [];
  String(str==null?ECO_TIERS_DEFAULT:str).split(/[,\n;]+/).forEach(seg=>{
    const p = seg.split(':'); if(p.length<2) return;
    const capRaw = p[0].trim().toLowerCase(), rate = parseFloat(p[1]);
    const cap = (capRaw==='∞'||capRaw==='inf'||capRaw===''||capRaw==='-') ? Infinity : parseFloat(capRaw)*1e6;
    if(!isNaN(rate) && !isNaN(cap)) bands.push([cap, rate/100]);
  });
  bands.sort((a,b)=>a[0]-b[0]);
  if(!bands.length || bands[bands.length-1][0]!==Infinity) bands.push([Infinity, bands.length?bands[bands.length-1][1]:0]);
  return bands;
}
// Marginal tiered fee on a contract value: each band's rate applies only to its slice.
function ecoTieredFee(tcv, bands){
  let fee = 0, prev = 0;
  for(const [cap, rate] of bands){ if(tcv>prev){ fee += (Math.min(tcv,cap)-prev)*rate; prev = cap; } else break; }
  return fee;
}
// Human label for a scenario's commission basis (used in comparison + invoices).
function ecoBasisLabel(s){
  if(s.mode==='pct')  return f2(num(s.pct))+'% of TCV';
  if(s.mode==='tier') return 'Tiered on TCV'+(s.provider?' · '+s.provider:'');
  return '$'+num(s.rate).toFixed(4).replace(/0+$/,'').replace(/\.$/,'')+'/GPU-hr';
}

const ecoD = s => { const [y,m,d] = String(s||'').split('-').map(Number); return (y&&m&&d) ? new Date(Date.UTC(y,m-1,d)) : null; };
const ecoISO = d => d ? d.toISOString().slice(0,10) : '';
const ecoAddDays = (d,n) => d ? new Date(d.getTime() + num(n)*86400000) : null;
const ecoAddMonths = (d,n) => { if(!d) return null; const y=d.getUTCFullYear(), m=d.getUTCMonth()+n, day=d.getUTCDate();
  const last = new Date(Date.UTC(y, m+1, 0)).getUTCDate(); return new Date(Date.UTC(y, m, Math.min(day,last))); };
const ecoFmt = d => d ? d.toLocaleDateString('en-GB',{day:'2-digit',month:'short',year:'numeric',timeZone:'UTC'}) : '–';
const ecoMon = d => d ? d.toLocaleDateString('en-GB',{month:'short',year:'numeric',timeZone:'UTC'}) : '–';
const usd = n => '$'+f0(Math.round(n||0));

function ecoLoad(){
  if(ECO) return ECO;
  let saved=null; try{ saved = JSON.parse(localStorage.getItem('scd_eco_last')||'null'); }catch(e){}
  ECO = Object.assign({}, ECO_DEFAULT, saved||{});
  return ECO;
}

function ecoCalc(s){
  const gpus = num(s.nodes)*num(s.gpn), term = Math.max(1, Math.round(num(s.term)));
  const hrs = gpus*HOURS_PER_MONTH*term;
  let price = num(s.price), tcv = hrs*price;
  if(num(s.tcv)>0){ tcv = num(s.tcv); price = hrs ? tcv/hrs : 0; }
  const comm = s.mode==='pct'  ? tcv*num(s.pct)/100
             : s.mode==='tier' ? ecoTieredFee(tcv, ecoParseTiers(s.tiers))
             : hrs*num(s.rate);
  const share = tcv>0 ? comm/tcv : 0;
  const dpAmt = tcv*Math.min(100,Math.max(0,num(s.dp)))/100;
  const rows = [];
  const add = (label, payDate, amt, kind) => {
    if(amt<=0.005) return;
    const inv = ecoAddDays(payDate, s.invLag), cash = ecoAddDays(inv, s.net);
    rows.push({label, kind, payDate, amt, c: amt*share, inv, cash});
  };
  if(dpAmt>0) add('Downpayment ('+f0(num(s.dp))+'%)', ecoD(s.dpDate)||ecoD(s.signed), dpAmt, 'dp');
  const start = ecoD(s.start)||ecoD(s.signed);
  const full = tcv/term; let billed = 0;
  for(let m=0; m<term; m++){
    let amt;
    if(s.dpMode==='last'){ amt = Math.max(0, Math.min(full, (tcv-dpAmt) - billed)); }
    else amt = (tcv-dpAmt)/term;
    billed += amt;
    const svc = ecoAddMonths(start, m);
    const r = {label:'Month '+(m+1)+' · '+ecoMon(svc), kind:'m', svc};
    if(amt>0.005){ add(r.label, ecoAddDays(svc, s.custNet), amt, 'm'); rows[rows.length-1].svc = svc; }
    else rows.push({label:r.label, kind:'covered', svc, payDate:null, amt:0, c:0, inv:null, cash:null});
  }
  let cum = 0; rows.forEach(r=>{ cum += r.c; r.cum = cum; });
  const paid = rows.filter(r=>r.c>0);
  const signed = ecoD(s.signed);
  const first = paid.length ? paid.reduce((a,b)=> a.cash<=b.cash?a:b) : null;
  const byMonth = {};
  paid.forEach(r=>{ const k = ecoISO(r.cash).slice(0,7); byMonth[k] = (byMonth[k]||0) + r.c; });
  const months = Object.keys(byMonth).sort();
  const yearEnd = signed ? new Date(Date.UTC(signed.getUTCFullYear(),11,31)) : null;
  const in12 = signed ? ecoAddMonths(signed,12) : null;
  const sumTo = d => paid.filter(r=>d && r.cash<=d).reduce((a,r)=>a+r.c,0);
  const monthly = paid.filter(r=>r.kind==='m');
  return {gpus, term, hrs, price, tcv, comm, share, dpAmt, rows, paid, first, signed, byMonth, months,
    yearEnd, cashYE: sumTo(yearEnd), cash12: sumTo(in12), monthlyC: monthly.length ? monthly[0].c : 0,
    dpRow: rows.find(r=>r.kind==='dp'), last: paid.length ? paid[paid.length-1] : null};
}

function ecoField(k, label, type, extra){
  const v = ECO[k]==null ? '' : ECO[k];
  return `<div class="fld${extra&&extra.wide?' wide':''}"><label>${label}</label>
    <input data-eco="${k}" type="${type||'number'}" ${type==='number'||!type?'step="any" inputmode="decimal"':''} value="${esc(v)}" ${extra&&extra.ph?'placeholder="'+esc(extra.ph)+'"':''}></div>`;
}
function ecoSelect(k, label, opts, extra){
  return `<div class="fld${extra&&extra.wide?' wide':''}"><label>${label}</label><select data-eco="${k}">${
    opts.map(([v,l])=>`<option value="${esc(v)}"${String(ECO[k])===String(v)?' selected':''}>${esc(l)}</option>`).join('')}</select></div>`;
}

function renderEconomics(){
  const pane = document.getElementById('pane-economics'); if(!pane) return;
  ecoLoad();
  const saved = (DATA.economics||[]).slice().sort((a,b)=>String(b.updated_at||'').localeCompare(String(a.updated_at||'')));
  const deals = (DATA.deals||[]);
  pane.innerHTML = `
    <div class="section-h">Deal economics · commission &amp; liquidity calculator</div>
    <div class="eco-wrap">
      <div class="eco-form">
        <div class="eco-box">
          <div class="eco-box-h">Scenario</div>
          <div class="form-grid">
            ${ecoField('name','Scenario name','text',{wide:1})}
            ${deals.length?`<div class="fld wide"><label>Linked deal (prefills from the deal)</label><select id="eco-deal"><option value="">Not linked to a deal</option>${
              deals.map(d=>`<option value="${esc(d.id)}"${ECO.deal_id===d.id?' selected':''}>${esc(dealName(d))}</option>`).join('')}</select></div>`:''}
          </div>
          ${saved.length?`<div class="eco-saved-h">Saved scenarios · click to load</div><div class="eco-saved">${saved.map(x=>`<span class="eco-chip${ECO._id===x.id?' on':''}" data-eco-load="${esc(x.id)}" title="${ECO._id===x.id?'Loaded':'Load this scenario'}">${esc(x.name||'Untitled')}<b data-eco-del="${esc(x.id)}" title="Delete scenario">×</b></span>`).join('')}</div>`:''}
        </div>
        <div class="eco-box">
          <div class="eco-box-h">Deal</div>
          <div class="form-grid">
            ${ecoSelect('gpu','GPU',Object.keys(ECO_GPU).map(k=>[k,k]))}
            ${ecoField('nodes','Nodes')}
            ${ecoField('gpn','GPUs per node')}
            ${ecoField('term','Term (months)')}
            ${ecoField('price','Customer price $/GPU-hr')}
            ${ecoField('tcv','TCV override ($)','number',{ph:'auto from price'})}
          </div>
        </div>
        <div class="eco-box">
          <div class="eco-box-h">SCD commission</div>
          <div class="form-grid">
            ${ecoField('provider','Provider / counterparty (optional)','text',{wide:1,ph:'e.g. the supplier'})}
            ${ecoSelect('mode','Commission basis',[['hr','$ per GPU-hour'],['pct','% of TCV'],['tier','Tiered % of TCV']])}
            ${ECO.mode==='pct' ? ecoField('pct','Commission % of TCV')
              : ECO.mode==='tier' ? ecoField('tiers','Fee tiers · $M cap : % (∞ = top band)','text',{wide:1})
              : ecoField('rate','Commission $/GPU-hr (0.05 = 5¢)')}
            ${ECO.mode==='tier' ? `<div class="fld wide eco-sub">Marginal bands on TCV — each rate applies only to the slice of TCV inside that band. Blended % and effective $/GPU-hr are shown in the results.</div>` : ''}
          </div>
        </div>
        <div class="eco-box">
          <div class="eco-box-h">Compare providers / scenarios <span class="eco-h-note">overlay saved scenarios as secondary</span></div>
          ${saved.length
            ? `<div class="eco-saved">${saved.map(x=> x.id===ECO._id
                ? `<span class="eco-chip on" style="cursor:default" title="Current scenario — shown as the primary series">${esc(x.name||'Untitled')} · primary</span>`
                : `<span class="eco-chip${(ECO._compare||[]).includes(x.id)?' on':''}" data-eco-cmp="${esc(x.id)}" title="Toggle as a secondary scenario">${esc(x.name||'Untitled')}</span>`
              ).join('')}</div>
              <div class="eco-sub">The current scenario is the primary series; toggle any other saved scenario to overlay it. (Save at least two scenarios, then toggle one.)</div>`
            : `<div class="eco-sub">Save scenarios (e.g. one per provider or fee model) to overlay them against the current one here.</div>`}
        </div>
        <div class="eco-box">
          <div class="eco-box-h">Dates &amp; downpayment</div>
          <div class="form-grid">
            ${ecoField('signed','Contract signed','date')}
            ${ecoField('start','Service start (month 1)','date')}
            ${ecoField('dp','Downpayment % of TCV')}
            ${ecoField('dpDate','Downpayment lands at supplier','date')}
            ${ecoSelect('dpMode','Downpayment is credited',[['spread','against every monthly invoice'],['last','as the final months of the term']],{wide:1})}
          </div>
        </div>
        <div class="eco-box">
          <div class="eco-box-h">Invoicing &amp; payout timeline</div>
          <div class="form-grid">
            ${ecoField('custNet','Customer pays monthly invoice (days after month start)')}
            ${ecoField('invLag','SCD invoices supplier (days after customer payment lands)')}
            ${ecoField('net','Supplier pays SCD invoice (net days)')}
          </div>
        </div>
        <div class="eco-actions">
          <button class="btn btn-primary btn-sm" id="eco-save">Save scenario</button>
          <button class="btn btn-sm" id="eco-share">Share with partner</button>
          <button class="btn btn-sm" id="eco-csv">Export schedule CSV</button>
          <button class="btn btn-sm" id="eco-import">Import scenario</button>
          <button class="btn btn-sm" id="eco-reset">Reset to example</button>
        </div>
      </div>
      <div class="eco-out" id="eco-out"></div>
    </div>
    <div id="eco-deals"></div>
    <div id="eco-pipeline"></div>`;
  pane.querySelectorAll('[data-eco]').forEach(el=>{
    el.addEventListener('input', ()=>ecoInput(el));
    el.addEventListener('change', ()=>ecoInput(el, true));
  });
  const dealSel = document.getElementById('eco-deal');
  if(dealSel) dealSel.addEventListener('change', ()=>{
    ecoLoad();
    const d = (DATA.deals||[]).find(x=>x.id===dealSel.value);
    if(!d){ delete ECO.deal_id; ecoStore(); renderEconomics(); return; }
    const gpusTotal = num(d.quantity);
    Object.assign(ECO, {name: dealName(d), deal_id: d.id,
      nodes: gpusTotal && num(ECO.gpn) ? +(gpusTotal/num(ECO.gpn)).toFixed(2) : ECO.nodes,
      term: num(d.term_months) || ECO.term,
      rate: num(d.margin_per_gpuhr) || ECO.rate, mode: num(d.margin_per_gpuhr) ? 'hr' : ECO.mode,
      tcv: num(d.amount) || ''});
    ecoStore(); renderEconomics(); toast('Prefilled from '+dealName(d),'ok');
  });
  pane.querySelectorAll('[data-eco-load]').forEach(el=>el.addEventListener('click', e=>{
    if(e.target.dataset.ecoDel) return;
    const x = (DATA.economics||[]).find(r=>r.id===el.dataset.ecoLoad); if(!x) return;
    ECO = Object.assign({}, ECO_DEFAULT, x.inputs||{}, {name:x.name}); ECO._id = x.id;
    ecoStore(); renderEconomics();
  }));
  pane.querySelectorAll('[data-eco-cmp]').forEach(el=>el.addEventListener('click', ()=>{
    if(!ECO._compare) ECO._compare = [];
    const id = el.dataset.ecoCmp, i = ECO._compare.indexOf(id);
    if(i>=0) ECO._compare.splice(i,1); else ECO._compare.push(id);
    ecoStore(); renderEconomics();
  }));
  pane.querySelectorAll('[data-eco-del]').forEach(el=>el.addEventListener('click', e=>{
    e.stopPropagation();
    const id = el.dataset.ecoDel, x = (DATA.economics||[]).find(r=>r.id===id);
    if(!x || !confirm('Delete scenario "'+(x.name||'Untitled')+'"?')) return;
    DATA.economics = DATA.economics.filter(r=>r.id!==id);
    recordOp({type:'delete', collection:'economics', id}); persist();
    if(ECO._id===id) delete ECO._id;
    renderEconomics(); toast('Scenario deleted','ok');
  }));
  document.getElementById('eco-save').onclick = ecoSave;
  document.getElementById('eco-csv').onclick = ecoCsv;
  document.getElementById('eco-share').onclick = ecoShareModal;
  document.getElementById('eco-import').onclick = ecoImport;
  document.getElementById('eco-reset').onclick = ()=>{ ECO = Object.assign({}, ECO_DEFAULT); ecoStore(); renderEconomics(); };
  ecoRenderOut();
  const dealsBox = document.getElementById('eco-deals');
  dealsBox.innerHTML = invDealsHtml(); invBind(dealsBox);
  document.getElementById('eco-pipeline').innerHTML = ecoPipelineHtml();
}

function ecoStore(){ try{ localStorage.setItem('scd_eco_last', JSON.stringify(ECO)); }catch(e){} }

function ecoInput(el, commit){
  const k = el.dataset.eco;
  ECO[k] = el.type==='number' ? (el.value==='' ? '' : el.value) : el.value;
  if(k==='gpu' && ECO_GPU[el.value]){ ECO.gpn = ECO_GPU[el.value].g; ECO.price = ECO_GPU[el.value].p; }
  ecoStore();
  if(commit && (k==='gpu' || k==='mode')){ renderEconomics(); return; }
  ecoRenderOut();
}

function ecoSave(){
  const inputs = Object.assign({}, ECO); delete inputs.name;
  Object.keys(inputs).forEach(k=>{ if(k[0]==='_') delete inputs[k]; });   // drop _id, _compare, etc.
  if(!DATA.economics) DATA.economics = [];
  let row = ECO._id && DATA.economics.find(r=>r.id===ECO._id);
  if(row && (row.name||'') !== (ECO.name||'')) row = null;         // renamed → save as new scenario
  if(!row){ row = {id: uid('ECO'), created_at: nowISO()}; DATA.economics.unshift(row); ECO._id = row.id; }
  const r = ecoCalc(ECO);
  Object.assign(row, {name: ECO.name||'Untitled', inputs, updated_at: nowISO(),
    tcv: Math.round(r.tcv), commission: Math.round(r.comm), gpus: r.gpus, term_months: r.term});
  recordOp({type:'upsert', collection:'economics', row}); persist(); ecoStore();
  renderEconomics(); toast('Scenario saved','ok');
}

function ecoCsv(){
  const r = ecoCalc(ECO);
  const lines = [['Line','Service month','Customer pays','Customer amount','SCD invoice','SCD cash in','SCD commission','Cumulative SCD cash']];
  r.rows.forEach(x=>lines.push([x.label, x.svc?ecoISO(x.svc):'', ecoISO(x.payDate), x.amt.toFixed(2), ecoISO(x.inv), ecoISO(x.cash), x.c.toFixed(2), (x.cum||0).toFixed(2)]));
  const csv = lines.map(l=>l.map(v=>/[",\n]/.test(String(v))?'"'+String(v).replace(/"/g,'""')+'"':v).join(',')).join('\n');
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([csv],{type:'text/csv'}));
  a.download = (ECO.name||'scd-economics').replace(/[^\w.-]+/g,'_')+'.csv';
  document.body.appendChild(a); a.click(); setTimeout(()=>{ URL.revokeObjectURL(a.href); a.remove(); }, 1000);
}

/* ---------- Economics: share a scenario with partners ----------
   The desk is private, so partners get a standalone file: an branded
   scenario sheet (HTML, prints cleanly to PDF) with the inputs embedded as JSON,
   so a returned file can be loaded back via "Import scenario". */
const ECO_SHARE_KEYS = Object.keys(ECO_DEFAULT).concat(['deal_id']);

function ecoShareModal(){
  const st = (()=>{ try{ return JSON.parse(localStorage.getItem('scd_eco_share')||'{}'); }catch(e){ return {}; } })();
  const chk = (k,label,on) => `<label class="eco-chk"><input type="checkbox" data-sh="${k}"${on?' checked':''}> ${label}</label>`;
  invModal('Share scenario with a partner', `<div class="form-grid">
      ${invFld('title','Sheet title (what the partner sees)',ECO.name||'',{wide:1})}
      ${invFld('partner','Prepared for (partner / company)',st.partner||'',{wide:1})}
      ${invFld('note','Note to the partner (optional)','',{wide:1,area:1,rows:3})}
    </div>
    <div class="eco-chks">
      ${chk('comm','Show SCD commission (total, % of TCV, per GPU-hr)', st.comm!==false)}
      ${chk('sched','Include payment &amp; payout schedule', st.sched!==false)}
      ${chk('cust','Show customer price and contract value', st.cust!==false)}
    </div>
    <div class="eco-sub" style="margin-top:10px">Creates a standalone branded sheet — no link into the desk. Linked deal and internal notes are never included.</div>`,
    [{label:'Cancel'},
     {label:'Copy summary', run:ov=>{ const o=ecoShareOpts(ov);
        const txt = ecoShareText(o);
        (navigator.clipboard ? navigator.clipboard.writeText(txt) : Promise.reject()).then(()=>toast('Summary copied — paste into email/Telegram','ok'),
          ()=>{ prompt('Copy the summary:', txt); });
        return false; }},
     {label:'Download PDF', run:ov=>{ ecoSharePdf(ecoShareOpts(ov)); }},
     {label:'Download file', primary:1, run:ov=>{ const o=ecoShareOpts(ov);
        const a = document.createElement('a');
        a.href = URL.createObjectURL(new Blob([ecoShareHtml(o, false)],{type:'text/html'}));
        a.download = ecoShareName(o)+'.html';
        document.body.appendChild(a); a.click(); setTimeout(()=>{ URL.revokeObjectURL(a.href); a.remove(); }, 1000);
        toast('Scenario sheet downloaded','ok'); }}]);
}

const ecoShareName = o => 'SCD_Scenario_'+((o.title||'scenario')+(o.partner?'_'+o.partner:'')).replace(/[^\w.-]+/g,'_');

// Server renders the PDF (same Playwright path as invoices). If the desk is opened
// without the server (file://), fall back to the browser's print-to-PDF.
async function ecoSharePdf(o){
  toast('Rendering PDF…','ok');
  try{
    const r = await fetch('api/scenario/pdf', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({html: ecoShareHtml(o, false), filename: ecoShareName(o)})});
    if(!r.ok) throw new Error((await r.json().catch(()=>({}))).error || ('HTTP '+r.status));
    const a = document.createElement('a');
    a.href = URL.createObjectURL(await r.blob()); a.download = ecoShareName(o)+'.pdf';
    document.body.appendChild(a); a.click(); setTimeout(()=>{ URL.revokeObjectURL(a.href); a.remove(); }, 1000);
    toast('PDF downloaded','ok');
  }catch(e){
    const w = window.open('', '_blank');
    if(!w){ toast('PDF failed: '+e.message,'err'); return; }
    w.document.open(); w.document.write(ecoShareHtml(o, true)); w.document.close();
  }
}

function ecoShareOpts(ov){
  const o = invRead(ov);
  ov.querySelectorAll('[data-sh]').forEach(el=>o[el.dataset.sh]=el.checked);
  try{ localStorage.setItem('scd_eco_share', JSON.stringify({partner:o.partner, comm:o.comm, sched:o.sched, cust:o.cust})); }catch(e){}
  return o;
}

function ecoShareText(o){
  const r = ecoCalc(ECO), L = [];
  L.push('Counter · Deal scenario: '+(o.title||'Deal scenario')+(o.partner?' (prepared for '+o.partner+')':''));
  L.push(f0(r.gpus)+'× '+ECO.gpu+' ('+f0(num(ECO.nodes))+' nodes) · '+r.term+' months · '+f0(r.hrs)+' GPU-hrs');
  if(o.cust) L.push('Customer price $'+f2(r.price)+'/GPU-hr · TCV '+usd(r.tcv));
  if(num(ECO.dp)) L.push('Downpayment '+f0(num(ECO.dp))+'% on '+ecoFmt(ecoD(ECO.dpDate)||r.signed));
  L.push('Signed '+ecoFmt(r.signed)+' · service start '+ecoFmt(ecoD(ECO.start)||r.signed));
  if(o.comm) L.push('SCD commission '+usd(r.comm)+' ('+(r.share*100).toFixed(2)+'% of TCV · $'+(r.hrs?r.comm/r.hrs:0).toFixed(4)+'/GPU-hr), invoiced '+f0(num(ECO.invLag))+' days after each customer payment, net '+f0(num(ECO.net)));
  if(o.note) L.push('', o.note);
  L.push('', 'Indicative scenario, not an offer. Generated '+ecoFmt(new Date())+'.');
  return L.join('\n');
}

function ecoShareHtml(o, autoPrint){
  const r = ecoCalc(ECO);
  const inputs = {}; ECO_SHARE_KEYS.forEach(k=>{ if(k!=='deal_id' && k!=='name' && ECO[k]!=null) inputs[k]=ECO[k]; });
  if(!o.cust){ delete inputs.price; delete inputs.tcv; }
  if(!o.comm){ delete inputs.rate; delete inputs.pct; delete inputs.mode; }
  const payload = JSON.stringify({scd_scenario:1, name:o.title||'Deal scenario', exported_at:nowISO(), inputs}).replace(/</g,'\\u003c');
  const fonts = ([...document.querySelectorAll('style')].map(s=>s.textContent).join('\n').match(/@font-face\{[^}]*\}/g)||[]).join('\n');
  const kv = (k,v) => `<div class="kv"><span>${k}</span><b${/^[$\d]/.test(v)?' class="m"':''}>${v}</b></div>`;
  const dp = r.dpRow, m1 = r.rows.find(x=>x.kind==='m');
  const cards = [
    [`${f0(r.gpus)}× ${esc(ECO.gpu)}`, `${f0(num(ECO.nodes))} nodes · ${f0(num(ECO.gpn))} GPUs/node`],
    [`${r.term} months`, `${f0(r.hrs)} GPU-hours`],
    o.cust ? [usd(r.tcv), `TCV · $${f2(r.price)}/GPU-hr`] : null,
    o.comm ? [usd(r.comm), `SCD commission · ${(r.share*100).toFixed(2)}% of TCV`] : null,
  ].filter(Boolean);
  const cols = ['<th>Line</th><th>Customer pays</th>'];
  if(o.cust) cols.push('<th class="n">Customer amount</th>');
  if(o.comm) cols.push('<th>SCD invoice</th><th>SCD paid</th><th class="n">SCD commission</th>');
  const rows = r.rows.map(x=>`<tr${x.kind==='dp'?' class="dp"':''}><td>${esc(x.label)}</td><td class="m">${x.payDate?ecoFmt(x.payDate):'covered by downpayment'}</td>${
    o.cust?`<td class="m n">${x.amt?usd(x.amt):'–'}</td>`:''}${
    o.comm?`<td class="m">${x.inv?ecoFmt(x.inv):'–'}</td><td class="m">${x.cash?ecoFmt(x.cash):'–'}</td><td class="m n">${x.c?usd(x.c):'–'}</td>`:''}</tr>`).join('');
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Counter · ${esc(o.title||'Deal scenario')}</title>
<style>${fonts}
*{box-sizing:border-box}body{margin:0;background:#F6F5F0;color:#17160F;font:14px/1.5 'Geist','Inter',system-ui,sans-serif}
.page{max-width:880px;margin:32px auto;background:#fff;padding:44px 48px;border:1px solid #E4E2D8}

.m,.card b{font-family:'Geist Mono',ui-monospace,monospace}
header{display:flex;justify-content:space-between;align-items:flex-start;border-bottom:1px solid #17160F;padding-bottom:16px;margin-bottom:24px}
.brand{font-weight:600;letter-spacing:.02em}.brand small{display:block;font-weight:400;color:#6B6A61;font-size:12px}
.meta{text-align:right;font-size:12px;color:#6B6A61}h1{font-size:26px;font-weight:600;margin:0 0 4px;letter-spacing:-.01em}
.for{color:#6B6A61;margin-bottom:24px}.note{background:#F6F5F0;border-left:3px solid #17160F;padding:12px 16px;margin:0 0 24px;white-space:pre-wrap}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:28px}
.card{border:1px solid #E4E2D8;padding:14px 16px}.card b{display:block;font-size:20px;font-weight:500}.card span{font-size:12px;color:#6B6A61}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:#6B6A61;font-weight:500;margin:28px 0 10px}
.kvs{display:grid;grid-template-columns:1fr 1fr;gap:0 32px}.kv{display:flex;justify-content:space-between;border-bottom:1px solid #EEECE4;padding:6px 0;font-size:13px}.kv span{color:#6B6A61}.kv b{font-weight:500}
table{width:100%;border-collapse:collapse;font-size:12px}th{text-align:left;font-weight:500;color:#6B6A61;border-bottom:1px solid #17160F;padding:6px 8px}
td{border-bottom:1px solid #EEECE4;padding:5px 8px}.n{text-align:right}tr.dp td{background:#F6F5F0;font-weight:500}
footer{margin-top:32px;font-size:11px;color:#9C9B90;border-top:1px solid #E4E2D8;padding-top:12px}
td.m{white-space:nowrap}
@media print{body{background:#fff;font-size:12px}.page{margin:0;border:0;padding:0;max-width:none;width:auto}tr{break-inside:avoid}thead{display:table-header-group}
.cards{grid-template-columns:repeat(${cards.length},minmax(0,1fr));gap:8px}.card{padding:10px 12px}.card b{font-size:16px}
.kvs{gap:0 20px}table{font-size:10.5px}th,td{padding:4px 5px}h1{font-size:22px}}
@page{margin:16mm}
</style></head><body><div class="page">
<header><div class="brand">Counter<small>example.com</small></div><div class="meta">Deal scenario<br>${ecoFmt(new Date())}</div></header>
<h1>${esc(o.title||'Deal scenario')}</h1>
<div class="for">${o.partner?'Prepared for '+esc(o.partner):'Indicative deal economics'}</div>
${o.note?`<div class="note">${esc(o.note)}</div>`:''}
<div class="cards">${cards.map(c=>`<div class="card"><b>${c[0]}</b><span>${c[1]}</span></div>`).join('')}</div>
<h2>Terms</h2><div class="kvs">
${kv('Contract signed', ecoFmt(r.signed))}${kv('Service start', ecoFmt(ecoD(ECO.start)||r.signed))}
${kv('Downpayment', num(ECO.dp)?f0(num(ECO.dp))+'%'+(o.cust?' · '+usd(r.dpAmt):''):'none')}${kv('Downpayment date', dp?ecoFmt(dp.payDate):'–')}
${kv('Downpayment credited', ECO.dpMode==='last'?'as final months':'across monthly invoices')}${kv('Customer payment terms', num(ECO.custNet)?'net '+f0(num(ECO.custNet))+' days':'monthly in advance')}
${o.cust&&m1?kv('Monthly customer invoice', usd(m1.amt)):''}
${o.comm?kv('Commission basis', ECO.mode==='pct'?f2(num(ECO.pct))+'% of TCV':ECO.mode==='tier'?'tiered on TCV → '+(r.share*100).toFixed(2)+'% blended'+(ECO.provider?' ('+esc(ECO.provider)+')':''):'$'+num(ECO.rate).toFixed(4)+' per GPU-hour'):''}
${o.comm?kv('SCD invoices supplier', f0(num(ECO.invLag))+' days after customer payment'):''}${o.comm?kv('Supplier pays SCD', 'net '+f0(num(ECO.net))+' days'):''}
${o.comm&&m1?kv('Monthly commission', usd(m1.c)):''}${o.comm&&r.last?kv('Final payout', ecoFmt(r.last.cash)):''}
</div>
${o.sched?`<h2>Payment schedule</h2><table><thead><tr>${cols.join('')}</tr></thead><tbody>${rows}</tbody></table>`:''}
<footer>Indicative scenario for discussion only — not an offer or a binding commitment. Figures in USD. © Counter.</footer>
</div>
<script type="application/json" id="scd-scenario">${payload}<\/script>
${autoPrint?'<script>window.onload=()=>setTimeout(()=>window.print(),300)<\/script>':''}
</body></html>`;
}

function ecoImport(){
  const inp = document.createElement('input'); inp.type='file'; inp.accept='.html,.htm,.json';
  inp.onchange = ()=>{ const f = inp.files[0]; if(!f) return;
    f.text().then(t=>{
      const m = t.match(/<script type="application\/json" id="scd-scenario">([\s\S]*?)<\/script>/);
      let d; try{ d = JSON.parse(m ? m[1] : t); }catch(e){}
      if(!d || !d.scd_scenario || !d.inputs){ toast('Not an SCD scenario file','err'); return; }
      const inputs = {}; ECO_SHARE_KEYS.forEach(k=>{ if(d.inputs[k]!=null) inputs[k]=d.inputs[k]; });
      ECO = Object.assign({}, ECO_DEFAULT, inputs, {name: (d.name||'Imported')+' (imported)'});
      ecoStore(); renderEconomics(); toast('Scenario imported — Save to keep it','ok');
    });
  };
  inp.click();
}

function ecoRenderOut(){
  const out = document.getElementById('eco-out'); if(!out) return;
  const r = ecoCalc(ECO);
  const days = (a,b)=> a&&b ? Math.round((b-a)/86400000) : null;
  const firstDays = r.first ? days(r.signed, r.first.cash) : null;
  const dp = r.dpRow;
  out.innerHTML = `
    <div class="eco-grid">
      <div class="eco-card"><div class="eco-label">Total SCD commission</div><div class="eco-val pos">${usd(r.comm)}</div>
        <div class="eco-sub">${(r.share*100).toFixed(2)}% of TCV · $${(r.hrs? r.comm/r.hrs : 0).toFixed(4)}/GPU-hr</div></div>
      <div class="eco-card"><div class="eco-label">Contract value (TCV)</div><div class="eco-val">${usd(r.tcv)}</div>
        <div class="eco-sub">${f0(r.gpus)} GPUs · ${f0(r.hrs)} GPU-hrs · $${f2(r.price)}/GPU-hr</div></div>
      <div class="eco-card"><div class="eco-label">Downpayment commission</div><div class="eco-val">${dp?usd(dp.c):'–'}</div>
        <div class="eco-sub">${dp?'cash in '+ecoFmt(dp.cash):'no downpayment'}</div></div>
      <div class="eco-card"><div class="eco-label">Monthly payout</div><div class="eco-val">${usd(r.monthlyC)}</div>
        <div class="eco-sub">${ECO.dpMode==='last'?'full months, then deposit covers the tail':'× '+r.term+' months after the downpayment'}</div></div>
      <div class="eco-card"><div class="eco-label">First cash to SCD</div><div class="eco-val">${r.first?ecoFmt(r.first.cash):'–'}</div>
        <div class="eco-sub">${firstDays!=null?firstDays+' days after signing':''}</div></div>
      <div class="eco-card"><div class="eco-label">Cash by 31 Dec ${r.signed?r.signed.getUTCFullYear():''}</div><div class="eco-val">${usd(r.cashYE)}</div>
        <div class="eco-sub">first 12 months after signing: ${usd(r.cash12)}</div></div>
    </div>
    ${ecoCompareHtml()}
    <div class="eco-box eco-chart-box"><div class="eco-box-h">Liquidity · SCD cash in per month and cumulative</div>
      <div class="eco-chart"><canvas id="eco-chart"></canvas></div></div>
    <div class="section-h">Timeline</div>
    <div class="eco-timeline">
      ${r.signed?`<div><span>${ecoFmt(r.signed)}</span>Contract signed · ${f0(r.gpus)} GPUs for ${r.term} months, TCV ${usd(r.tcv)}</div>`:''}
      ${dp?`<div><span>${ecoFmt(dp.payDate)}</span>Customer downpayment ${usd(dp.amt)} lands at the supplier</div>
      <div><span>${ecoFmt(dp.inv)}</span>SCD invoices the supplier ${usd(dp.c)} (commission on the downpayment)</div>
      <div class="pos"><span>${ecoFmt(dp.cash)}</span>SCD receives ${usd(dp.c)}</div>`:''}
      ${r.rows.find(x=>x.kind==='m')?(()=>{const m=r.rows.find(x=>x.kind==='m');return `
      <div><span>${ecoFmt(m.svc)}</span>Service starts · customer pays ${usd(m.amt)} per month${num(ECO.custNet)?' (net '+f0(num(ECO.custNet))+' days)':' in advance'}</div>
      <div class="pos"><span>${ecoFmt(m.cash)}</span>First monthly commission ${usd(m.c)} reaches SCD, then monthly</div>`;})():''}
      ${r.last?`<div class="pos"><span>${ecoFmt(r.last.cash)}</span>Last payout · SCD has received ${usd(r.comm)} in total</div>`:''}
    </div>
    <div class="section-h">Payout schedule</div>
    <div class="table-wrap"><table><thead><tr><th>Line</th><th>Customer pays</th><th>Customer amount</th><th>SCD invoice</th><th>SCD cash in</th><th>SCD commission</th><th>Cumulative</th></tr></thead>
    <tbody>${r.rows.map(x=>`<tr class="${x.kind==='dp'?'eco-dp':''}${x.kind==='covered'?' eco-covered':''}">
      <td>${esc(x.label)}</td><td class="mono">${x.payDate?ecoFmt(x.payDate):'covered by downpayment'}</td>
      <td class="mono">${x.amt?usd(x.amt):'–'}</td><td class="mono">${x.inv?ecoFmt(x.inv):'–'}</td>
      <td class="mono">${x.cash?ecoFmt(x.cash):'–'}</td><td class="mono pos">${x.c?usd(x.c):'–'}</td><td class="mono">${usd(x.cum)}</td></tr>`).join('')}
    </tbody><tfoot><tr><td>Total</td><td></td><td class="mono">${usd(r.tcv)}</td><td></td><td></td><td class="mono pos">${usd(r.comm)}</td><td></td></tr></tfoot></table></div>`;
  ecoChart(r);
  ecoCompareChart();
}

/* ---------- Economics: provider comparison (secondary scenarios) ----------
   The current (primary) scenario, plus any saved scenarios toggled into
   ECO._compare, are modelled side by side: a metric table and an interactive
   cumulative-commission overlay aligned on "months since signing" so different
   providers / fee models (e.g. tiered vs flat $/GPU-hr) compare directly. */
const ecoMonthsBetween = (a,b) => (a&&b) ? (b.getUTCFullYear()-a.getUTCFullYear())*12 + (b.getUTCMonth()-a.getUTCMonth()) : 0;
function ecoCumByMonth(r){
  if(!r.signed || !r.paid.length) return [0];
  const pts = r.paid.map(x=>({m:Math.max(0,ecoMonthsBetween(r.signed,x.cash)), c:x.c})).sort((a,b)=>a.m-b.m);
  const maxM = pts[pts.length-1].m, arr = []; let cum = 0, pi = 0;
  for(let m=0;m<=maxM;m++){ while(pi<pts.length && pts[pi].m===m){ cum += pts[pi].c; pi++; } arr.push(cum); }
  return arr;
}
function ecoCompareList(){
  const list = [{name: (ECO.name||'Current')+(ECO._id?'':' (unsaved)'), s: ECO}];
  (ECO._compare||[]).forEach(id=>{ if(id===ECO._id) return;   // never overlay the primary on itself
    const x = (DATA.economics||[]).find(r=>r.id===id);
    if(x) list.push({name: x.name||'Untitled', s: Object.assign({}, ECO_DEFAULT, x.inputs||{})}); });
  return list.map((it,i)=>({name: it.name, s: it.s, r: ecoCalc(it.s), color: ECO_CMP_COLORS[i%ECO_CMP_COLORS.length]}));
}
function ecoCompareHtml(){
  const L = ecoCompareList();
  if(L.length<2) return '';
  const hdr = L.map(x=>`<th class="n"><span class="eco-swatch" style="background:${x.color}"></span>${esc(x.name)}</th>`).join('');
  const rowM = (label, fn) => `<tr><td>${label}</td>${L.map(x=>`<td class="mono n">${fn(x.r,x.s)}</td>`).join('')}</tr>`;
  const best = L.reduce((a,b)=>b.r.comm>a.r.comm?b:a);
  return `<div class="eco-box eco-chart-box">
      <div class="eco-box-h">Provider comparison <span class="eco-h-note">${L.length} scenarios · click a legend entry to toggle it</span></div>
      <div class="eco-chart"><canvas id="eco-cmp-chart"></canvas></div>
      <div class="table-wrap" style="margin-top:12px"><table><thead><tr><th>Metric</th>${hdr}</tr></thead><tbody>
        ${rowM('Provider / basis', (r,s)=>(s.provider?esc(s.provider)+' · ':'')+ecoBasisLabel(s))}
        ${rowM('Contract value (TCV)', r=>usd(r.tcv))}
        ${rowM('Total commission', r=>`<b class="${r.comm===best.r.comm?'pos':''}">${usd(r.comm)}</b>`)}
        ${rowM('Blended % of TCV', r=>(r.share*100).toFixed(2)+'%')}
        ${rowM('Effective $/GPU-hr', r=>'$'+(r.hrs?r.comm/r.hrs:0).toFixed(4))}
        ${rowM('Monthly payout', r=>usd(r.monthlyC))}
        ${rowM('Cash in first 12 mo', r=>usd(r.cash12))}
        ${rowM('First cash to SCD', r=>r.first?ecoFmt(r.first.cash):'–')}
      </tbody></table></div>
      <div class="eco-sub" style="margin-top:8px">Highest total commission: <b>${esc(best.name)}</b> at ${usd(best.r.comm)}. Curves align on months since signing; toggle scenarios above in “Compare providers / scenarios”.</div>
    </div>`;
}
function ecoCompareChart(){
  const el = document.getElementById('eco-cmp-chart'); if(!el || typeof Chart==='undefined') return;
  if(charts.ecoCmp){ charts.ecoCmp.destroy(); }
  const L = ecoCompareList(); if(L.length<2) return;
  const series = L.map(x=>ecoCumByMonth(x.r));
  const maxM = series.reduce((a,s)=>Math.max(a,s.length-1), 0);
  const labels = []; for(let m=0;m<=maxM;m++) labels.push('M'+m);
  const datasets = L.map((x,i)=>{ const a = series[i];
    return {label:x.name, data: labels.map((_,m)=> m<a.length?a[m]:a[a.length-1]),
      borderColor:x.color, backgroundColor:x.color, pointRadius:0, borderWidth:2, tension:.12, fill:false}; });
  charts.ecoCmp = new Chart(el, {type:'line', data:{labels, datasets},
    options:{responsive:true, maintainAspectRatio:false, animation:false, interaction:{mode:'index',intersect:false},
      plugins:{legend:{labels:{boxWidth:10,font:{size:11}}}, tooltip:{callbacks:{
        title:t=>'Month '+t[0].label.slice(1)+' after signing', label:t=>t.dataset.label+': $'+f0(t.raw)}}},
      scales:{x:{title:{display:true,text:'Months since signing',color:'#9C9B90',font:{size:10}},ticks:{font:{size:10},maxRotation:0,autoSkip:true,maxTicksLimit:12},grid:{display:false}},
        y:{title:{display:true,text:'Cumulative SCD commission',color:'#9C9B90',font:{size:10}},ticks:{font:{size:10},callback:v=>'$'+f0(v)},grid:{color:'rgba(11,12,13,0.06)'}}}}});
}

function ecoChart(r){
  const el = document.getElementById('eco-chart'); if(!el || typeof Chart==='undefined') return;
  if(charts.eco){ charts.eco.destroy(); }
  const labels = [], cash = [], cum = []; let c = 0;
  if(r.months.length){
    let d = ecoD(r.months[0]+'-01'); const end = ecoD(r.months[r.months.length-1]+'-01');
    while(d<=end){ const k = ecoISO(d).slice(0,7); labels.push(ecoMon(d)); const v = r.byMonth[k]||0; c += v; cash.push(Math.round(v)); cum.push(Math.round(c)); d = ecoAddMonths(d,1); }
  }
  charts.eco = new Chart(el, {data:{labels, datasets:[
      {type:'bar', label:'Cash in', data:cash, backgroundColor:'#6FA6C9', borderRadius:3, yAxisID:'y'},
      {type:'line', label:'Cumulative', data:cum, borderColor:'#0B0C0D', backgroundColor:'#0B0C0D', pointRadius:0, borderWidth:2, tension:.15, yAxisID:'y1'}]},
    options:{responsive:true, maintainAspectRatio:false, animation:false, interaction:{mode:'index',intersect:false},
      plugins:{legend:{labels:{boxWidth:10,font:{size:11}}}, tooltip:{callbacks:{label:t=>t.dataset.label+': $'+f0(t.raw)}}},
      scales:{x:{ticks:{font:{size:10},maxRotation:0,autoSkip:true,maxTicksLimit:12},grid:{display:false}},
        y:{position:'left',ticks:{font:{size:10},callback:v=>'$'+f0(v)},grid:{color:'rgba(11,12,13,0.06)'}},
        y1:{position:'right',ticks:{font:{size:10},callback:v=>'$'+f0(v)},grid:{display:false}}}}});
}

function ecoPipelineHtml(){
  const open = (DATA.deals||[]).filter(d=>OPEN_STAGES.includes(d.stage));
  if(!open.length) return '';
  let totalTCV=0, totalComm=0;
  open.forEach(d=>{ totalTCV+=num(d.amount); totalComm+=dealCommission(d); });
  return `<div class="section-h">Open pipeline · entered Total margin</div>
    <div class="eco-grid">
      <div class="eco-card"><div class="eco-label">Open pipeline TCV</div><div class="eco-val">${money(totalTCV)}</div></div>
      <div class="eco-card"><div class="eco-label">Commission if all close</div><div class="eco-val pos">${money(totalComm)}</div></div>
    </div>`;
}


/* ---------- Economics · deals & referral-fee invoices ----------
   Each deal links to an Economics scenario (inputs.deal_id). Every line of that
   scenario's payout schedule can become an invoice to the fee payer (the supplier).
   Invoices are desk records (DATA.invoices) → they sync like everything else; the
   server renders the PDF and sends it as you@example.com (cc your deals inbox). */
const INV_DEFAULT_SETTINGS = {legal_name:'Counter GmbH (i.G.)',
  address:'Canton of Lucerne\nSwitzerland', email:'you@example.com', uid:'', vat_no:'',
  vat_note:'',
  account_holder:'', bank_name:'', iban:'', bic:'', payment_terms_days:30, prefix:'INV-'};
const INV_REQUIRED = ['legal_name','address','account_holder','bank_name','iban','bic'];

function invSettings(){ return Object.assign({}, INV_DEFAULT_SETTINGS, DATA.invoice_settings||{}); }
function invScenarioFor(dealId){
  return (DATA.economics||[]).filter(x=>x.inputs && x.inputs.deal_id===dealId)
    .sort((a,b)=>String(b.updated_at||'').localeCompare(String(a.updated_at||'')))[0] || null;
}
function invNextNumber(year){
  const st = invSettings(), pre = (st.prefix||'INV-')+year+'-';
  const n = (DATA.invoices||[]).map(i=>String(i.number||'')).filter(x=>x.startsWith(pre))
    .map(x=>parseInt(x.slice(pre.length),10)||0);
  return pre + String((n.length?Math.max(...n):0)+1).padStart(4,'0');
}
function invFeePayer(deal){
  const co = (deal.supplier||'').split(/[\/(]/)[0].trim();
  const lc = co.toLowerCase();
  const c = lc ? (DATA.contacts||[]).find(x=>x.email && (x.company||'').toLowerCase().includes(lc.split(' ')[0])) : null;
  return {company: co, contact: c?c.name:'', email: c?c.email:'', address:'', tax_id:''};
}
const invUSD = n => 'USD '+(n||0).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});

function invBuild(deal, sc, row, key){
  const s = Object.assign({}, ECO_DEFAULT, sc.inputs), r = ecoCalc(s), st = invSettings();
  const issue = row.inv ? ecoISO(row.inv) : ecoISO(new Date());
  const due = ecoISO(ecoAddDays(ecoD(issue), num(s.net)||num(st.payment_terms_days)||30));
  const perHr = s.mode==='hr' ? num(s.rate) : null;
  const pctLabel = s.mode==='tier'
    ? (r.share*100).toFixed(4).replace(/0+$/,'').replace(/\.$/,'')+'% blended (tiered on TCV'+(s.provider?', '+s.provider:'')+' model)'
    : num(s.pct)+'%';
  const basis = perHr!=null
    ? `${f0(r.gpus)} × ${s.gpu} GPUs (${f0(num(s.nodes))} nodes), ${r.term}-month term = ${f0(r.hrs)} GPU-hours × USD ${perHr.toFixed(4).replace(/0+$/,'').replace(/\.$/,'')}/GPU-hour = ${invUSD(r.comm)} total referral fee.`
    : `${f0(r.gpus)} × ${s.gpu} GPUs, ${r.term}-month term, contract value ${invUSD(r.tcv)} × ${pctLabel} = ${invUSD(r.comm)} total referral fee.`;
  let desc, detail, period;
  if(row.kind==='dp'){
    desc = `Referral fee on the customer downpayment (${f0(num(s.dp))}% of contract)`;
    // with a $/GPU-hr fee the customer price is only an assumption, so don't print amounts derived from it
    const known = perHr==null || num(s.tcv)>0;
    detail = `${basis}\n${f0(num(s.dp))}% downpayment ${known?'of '+invUSD(row.amt)+' ':''}received by ${deal.supplier||'the supplier'} on ${ecoFmt(row.payDate)} → ${f0(num(s.dp))}% × ${invUSD(r.comm)} = ${invUSD(row.c)}.`;
    period = 'Downpayment';
  } else {
    const n = parseInt(key.slice(1),10);
    period = `Service month ${n} of ${r.term} (${ecoMon(row.svc)})`;
    desc = `Referral fee, service month ${n} of ${r.term} (${ecoMon(row.svc)})`;
    if(perHr!=null){
      const full = r.gpus*HOURS_PER_MONTH*perHr;
      detail = `${f0(r.gpus)} GPUs × ${HOURS_PER_MONTH} hours × USD ${perHr}/GPU-hour = ${invUSD(full)}`+
        (Math.abs(full-row.c)>0.01 ? `, less ${f0(num(s.dp))}% already invoiced with the downpayment = ${invUSD(row.c)}.` : '.')+
        `\nPayable on the customer's payment for ${ecoMon(row.svc)}${num(s.tcv)>0?' ('+invUSD(row.amt)+')':''}, due to ${deal.supplier||'the supplier'} on ${ecoFmt(row.payDate)}.`;
    } else {
      detail = `Customer payment of ${invUSD(row.amt)} for this month × ${pctLabel} = ${invUSD(row.c)}.`;
    }
  }
  const amt = Math.round(row.c*100)/100;
  return {id: uid('INV'), number: invNextNumber(issue.slice(0,4)), status:'draft', created_at: nowISO(),
    deal_id: deal.id, deal_ref: dealName(deal), scenario_id: sc.id, line_key: key, period_label: period,
    issue_date: issue, due_date: due, terms_days: num(s.net)||30, currency:'USD',
    bill_to: invFeePayer(deal), customer: deal.customer||'', supplier: deal.supplier||'',
    lines:[{desc, detail, amount: amt}], subtotal: amt, vat: 0, vat_label:'0% (see note)', total: amt};
}

function invSave(inv){
  if(!DATA.invoices) DATA.invoices = [];
  const i = DATA.invoices.findIndex(x=>x.id===inv.id);
  inv.updated_at = nowISO();
  if(i>=0) DATA.invoices[i] = inv; else DATA.invoices.unshift(inv);
  recordOp({type:'upsert', collection:'invoices', row:inv}); persist();
}

function invDealsHtml(){
  const invs = DATA.invoices||[];
  const deals = (DATA.deals||[]).filter(d => d.stage==='Closed Won' || invScenarioFor(d.id) || invs.some(i=>i.deal_id===d.id));
  const st = invSettings(), gaps = INV_REQUIRED.filter(k=>!String(st[k]||'').trim());
  return `<div class="section-h">Deals &amp; invoices <span class="eco-h-note">closed deals, plus any deal with linked economics</span></div>
    ${gaps.length?`<div class="eco-warn">Invoicing details incomplete (${gaps.map(k=>k.replace(/_/g,' ')).join(', ')}): invoices render with red placeholders and can't be sent yet. <a data-inv-settings>Complete invoicing settings</a></div>`:''}
    ${deals.length ? deals.map(d=>invDealCard(d)).join('') : '<div class="eco-empty">No closed deals yet. Link a scenario to a deal (Prefill from a deal → Save scenario) to plan and invoice it.</div>'}
    <div class="eco-actions" style="margin-top:12px"><button class="btn btn-sm" data-inv-settings>Invoicing settings</button></div>`;
}

function invDealCard(d){
  const sc = invScenarioFor(d.id), invs = (DATA.invoices||[]).filter(i=>i.deal_id===d.id);
  const r = sc ? ecoCalc(Object.assign({}, ECO_DEFAULT, sc.inputs)) : null;
  const inv = invs.reduce((a,i)=>a+num(i.total),0), paid = invs.filter(i=>i.status==='paid').reduce((a,i)=>a+num(i.total),0);
  const byKey = {}; invs.forEach(i=>{ byKey[i.line_key]=i; });
  const lines = r ? r.rows.map((x,idx)=>({x, key: x.kind==='dp'?'dp':'m'+(r.rows.filter((y,j)=>j<=idx && y.kind!=='dp').length)}))
    .filter(o=>o.x.c>0) : [];
  const nextOpen = lines.filter(o=>!byKey[o.key]).slice(0,3);
  return `<div class="eco-deal">
    <div class="eco-deal-h"><div><b>${esc(dealName(d))}</b> <span class="pill ${STAGE_PILL[d.stage]||''}">${esc(d.stage||'')}</span>
      <div class="eco-sub">Fee payer (supplier): ${esc(d.supplier||'–')} · Customer: ${esc(d.customer||'–')}${sc?' · scenario: '+esc(sc.name):''}</div></div>
      <div class="eco-deal-k"><div><span>Commission</span>${r?usd(r.comm):'–'}</div><div><span>Invoiced</span>${usd(inv)}</div><div><span>Paid</span>${usd(paid)}</div></div></div>
    ${!sc?`<div class="eco-sub" style="margin:8px 0 0">No economics linked yet. Pick this deal under "Prefill from a deal" above, adjust, then Save scenario.</div>`:''}
    ${invs.length?`<div class="table-wrap" style="margin-top:10px"><table><thead><tr><th>Invoice</th><th>Line</th><th>Bill to</th><th>Date</th><th>Due</th><th>Amount</th><th>Status</th><th></th></tr></thead><tbody>${
      invs.slice().sort((a,b)=>String(a.number).localeCompare(String(b.number))).map(i=>`<tr>
        <td class="mono">${esc(i.number)}</td><td>${esc(i.period_label)}</td><td>${esc((i.bill_to||{}).company||'')}</td>
        <td class="mono">${esc(i.issue_date)}</td><td class="mono">${esc(i.due_date)}</td><td class="mono">${invUSD(i.total)}</td>
        <td><span class="inv-st inv-${esc(i.status)}">${esc(i.status)}</span>${i.sent_at?`<div class="eco-sub">${esc(String(i.sent_at).slice(0,10))} → ${esc(i.sent_to||'')}</div>`:''}</td>
        <td class="inv-act"><a data-inv-view="${esc(i.id)}">PDF</a><a data-inv-edit="${esc(i.id)}">Edit</a>${
          i.status==='draft'?`<a data-inv-send="${esc(i.id)}">Send</a><a data-inv-del="${esc(i.id)}">Delete</a>`:''}${
          i.status==='sent'?`<a data-inv-paid="${esc(i.id)}">Mark paid</a>`:''}</td></tr>`).join('')}</tbody></table></div>`:''}
    ${sc && nextOpen.length?`<div class="eco-actions" style="margin-top:10px">${nextOpen.map(o=>
      `<button class="btn btn-sm" data-inv-new="${esc(d.id)}" data-inv-key="${o.key}">+ Invoice: ${esc(o.x.kind==='dp'?'downpayment':o.x.label.split(' · ')[0].toLowerCase())} · ${usd(o.x.c)}</button>`).join('')}</div>`:''}
  </div>`;
}

function invBind(root){
  root.querySelectorAll('[data-inv-settings]').forEach(el=>el.onclick=invSettingsModal);
  root.querySelectorAll('[data-inv-new]').forEach(el=>el.onclick=()=>{
    const d = (DATA.deals||[]).find(x=>x.id===el.dataset.invNew), sc = d && invScenarioFor(d.id); if(!sc) return;
    const r = ecoCalc(Object.assign({}, ECO_DEFAULT, sc.inputs)), key = el.dataset.invKey;
    let mi = 0; const row = r.rows.find(x=> key==='dp' ? x.kind==='dp' : (x.kind!=='dp' && ++mi===parseInt(key.slice(1),10)));
    if(!row) return;
    const inv = invBuild(d, sc, row, key); invSave(inv); renderEconomics(); toast('Draft '+inv.number+' created','ok');
  });
  const find = id => (DATA.invoices||[]).find(x=>x.id===id);
  root.querySelectorAll('[data-inv-view]').forEach(el=>el.onclick=()=>invPreview(find(el.dataset.invView)));
  root.querySelectorAll('[data-inv-edit]').forEach(el=>el.onclick=()=>invEditModal(find(el.dataset.invEdit)));
  root.querySelectorAll('[data-inv-send]').forEach(el=>el.onclick=()=>invSendModal(find(el.dataset.invSend)));
  root.querySelectorAll('[data-inv-paid]').forEach(el=>el.onclick=()=>{ const i=find(el.dataset.invPaid); if(!i) return;
    i.status='paid'; i.paid_date=ecoISO(new Date()); invSave(i); renderEconomics(); toast(i.number+' marked paid','ok'); });
  root.querySelectorAll('[data-inv-del]').forEach(el=>el.onclick=()=>{ const i=find(el.dataset.invDel); if(!i||i.status!=='draft') return;
    if(!confirm('Delete draft '+i.number+'?')) return;
    DATA.invoices = DATA.invoices.filter(x=>x.id!==i.id); recordOp({type:'delete',collection:'invoices',id:i.id}); persist(); renderEconomics(); });
}

function invModal(title, bodyHtml, buttons){
  let ov = document.getElementById('inv-overlay');
  if(!ov){ ov = document.createElement('div'); ov.id='inv-overlay'; ov.className='overlay'; document.body.appendChild(ov);
    ov.addEventListener('click', e=>{ if(e.target===ov) ov.classList.remove('show'); }); }
  ov.innerHTML = `<div class="modal inv-modal"><h2>${title}</h2>${bodyHtml}<div class="eco-actions" style="margin-top:16px;justify-content:flex-end">${
    buttons.map((b,i)=>`<button class="btn btn-sm ${b.primary?'btn-primary':''}" data-mb="${i}">${b.label}</button>`).join('')}</div></div>`;
  buttons.forEach((b,i)=>ov.querySelector(`[data-mb="${i}"]`).onclick=()=>{ if(b.run && b.run(ov)===false) return; ov.classList.remove('show'); });
  ov.classList.add('show');
  return ov;
}
const invFld = (k,label,v,opts) => `<div class="fld${opts&&opts.wide?' wide':''}"><label>${label}</label>${
  opts&&opts.area?`<textarea data-f="${k}" rows="${opts.rows||3}">${esc(v||'')}</textarea>`:`<input data-f="${k}" value="${esc(v==null?'':v)}">`}</div>`;
const invRead = (ov) => { const o={}; ov.querySelectorAll('[data-f]').forEach(el=>o[el.dataset.f]=el.value); return o; };

function invSettingsModal(){
  const st = invSettings();
  invModal('Invoicing settings', `<div class="form-grid">
    ${invFld('legal_name','Issuer legal name',st.legal_name,{wide:1})}
    ${invFld('address','Issuer address',st.address,{wide:1,area:1})}
    ${invFld('email','Invoice contact email',st.email)}${invFld('uid','UID (CHE-…)',st.uid)}
    ${invFld('vat_no','VAT number (if registered)',st.vat_no)}${invFld('payment_terms_days','Default payment terms (days)',st.payment_terms_days)}
    ${invFld('account_holder','Account holder',st.account_holder)}${invFld('bank_name','Bank',st.bank_name)}
    ${invFld('iban','IBAN / account number',st.iban)}${invFld('bic','BIC / SWIFT',st.bic)}
    ${invFld('vat_note','VAT note printed on invoices',st.vat_note,{wide:1,area:1,rows:2})}
    ${invFld('prefix','Invoice number prefix',st.prefix)}</div>
    <div class="eco-sub" style="margin-top:10px">Syncs to every device. Check the VAT note with your accountant before the first send.</div>`,
    [{label:'Cancel'},{label:'Save',primary:1,run:ov=>{ DATA.invoice_settings = Object.assign(invSettings(), invRead(ov)); persist(); renderEconomics(); toast('Invoicing settings saved','ok'); }}]);
}

function invEditModal(i){
  if(!i) return; const bt = i.bill_to||{}, l = (i.lines||[])[0]||{};
  invModal('Edit '+esc(i.number), `<div class="form-grid">
    ${invFld('company','Bill to: company',bt.company)}${invFld('contact','Contact',bt.contact)}
    ${invFld('email','Email',bt.email)}${invFld('tax_id','Tax ID (optional)',bt.tax_id)}
    ${invFld('address','Bill-to address',bt.address,{wide:1,area:1})}
    ${invFld('number','Invoice number',i.number)}${invFld('issue_date','Invoice date (YYYY-MM-DD)',i.issue_date)}
    ${invFld('due_date','Due date',i.due_date)}${invFld('amount','Amount (USD)',l.amount)}
    ${invFld('desc','Line description',l.desc,{wide:1})}${invFld('detail','Line detail',l.detail,{wide:1,area:1,rows:4})}
    ${invFld('notes','Note on invoice (optional)',i.notes,{wide:1,area:1,rows:2})}</div>`,
    [{label:'Cancel'},{label:'Save',primary:1,run:ov=>{ const f=invRead(ov);
      i.bill_to = {company:f.company, contact:f.contact, email:f.email.trim(), tax_id:f.tax_id, address:f.address};
      Object.assign(i, {number:f.number, issue_date:f.issue_date, due_date:f.due_date, notes:f.notes});
      const a = Math.round(num(f.amount)*100)/100;
      i.lines = [{desc:f.desc, detail:f.detail, amount:a}]; i.subtotal = a; i.total = a + num(i.vat);
      invSave(i); renderEconomics(); toast(i.number+' saved','ok'); }}]);
}

async function invPdf(i){
  const r = await fetch('api/invoice/pdf', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({invoice:i, settings:invSettings()})});
  if(!r.ok) throw new Error((await r.json().catch(()=>({}))).error || ('HTTP '+r.status));
  return await r.blob();
}
async function invPreview(i){
  if(!i) return;
  toast('Rendering '+i.number+'…','ok');
  try{
    const url = URL.createObjectURL(await invPdf(i));
    invModal(esc(i.number)+' · '+invUSD(i.total), `<iframe class="inv-frame" src="${url}"></iframe>`,
      [{label:'Download', run:()=>{ const a=document.createElement('a'); a.href=url; a.download=i.number+'.pdf'; document.body.appendChild(a); a.click(); a.remove(); return false; }},
       {label:'Close', primary:1}]);
  }catch(e){ toast('PDF failed: '+e.message,'err'); }
}
function invSendModal(i){
  if(!i) return; const st = invSettings(), bt = i.bill_to||{};
  const gaps = INV_REQUIRED.filter(k=>!String(st[k]||'').trim()).map(k=>k.replace(/_/g,' '));
  if(!String(bt.address||'').trim()) gaps.push('bill-to address');
  invModal('Send '+esc(i.number), `
    <div class="eco-sub" style="font-size:12.5px;color:var(--text)">${invUSD(i.total)} · ${esc(i.period_label)} · ${esc(i.deal_ref)}</div>
    <div class="form-grid" style="margin-top:12px">${invFld('to','To',bt.email,{wide:1})}${invFld('cc','Cc',"you@example.com",{wide:1})}</div>
    <div class="eco-sub" style="margin-top:10px">Sent from you@example.com with the PDF attached. This goes to the recipient immediately.</div>
    ${gaps.length?`<div class="eco-warn" style="margin-top:10px">Can't send yet, missing: ${esc(gaps.join(', '))}.</div>`:''}`,
    [{label:'Cancel'},{label:'Send invoice', primary:1, run:ov=>{
      if(gaps.length){ toast('Complete the missing details first','err'); return false; }
      const f = invRead(ov); if(!/@/.test(f.to)){ toast('Recipient email required','err'); return false; }
      toast('Sending '+i.number+'…','ok');
      fetch('api/invoice/send',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({invoice:i, settings:st, to:f.to.trim(), cc:f.cc.split(/[,;\s]+/).filter(Boolean)})})
        .then(r=>r.json()).then(res=>{
          if(!res.ok){ toast('Send failed: '+(res.error||'unknown'),'err'); return; }
          Object.assign(i,{status:'sent', sent_at:res.sent_at, sent_to:res.to, message_id:res.message_id});
          invSave(i); renderEconomics(); toast(i.number+' sent to '+res.to,'ok');
        }).catch(e=>toast('Send failed: '+e.message,'err'));
    }}]);
}

/* ---------- CRM lookup universe (Order Book ⇄ Contacts ⇄ Supply/Demand) ------
   Typing a counterparty in an order/deal searches EVERYONE the desk knows:
   the Contacts CRM, the companies list, and the Supply + Demand longlists.
   Pick a match → its company auto-fills and it links to the CRM record; an
   unknown name is added to Contacts on save (via syncCrm). */
function crmPeople(){
  const out=[], seen=new Set();
  const add=(name,company,extra)=>{ name=(name||'').trim(); if(!name) return;
    const key=name.toLowerCase()+'|'+((company||'').trim().toLowerCase());
    if(seen.has(key)) return; seen.add(key);
    out.push(Object.assign({name, company:(company||'').trim()}, extra||{})); };
  (DATA.contacts||[]).forEach(c=>add(c.name,c.company,{id:c.id,email:c.email,phone:c.phone,telegram:c.telegram,title:c.title,category:c.category,region:c.region||c.location,src:'contact'}));
  (DATA.supply||[]).forEach(r=>add(r.contact,r.provider,{category:'Supply',region:r.geography,src:'supply'}));
  (DATA.demand||[]).forEach(r=>add(r.name,r.company||r.domain,{email:r.email,category:'Demand',region:r.region||r.location,src:'demand'}));
  return out;
}
function crmCompaniesIdx(){
  const out=[], seen=new Set();
  const add=(name,extra)=>{ name=(name||'').trim(); if(!name) return; const k=name.toLowerCase();
    if(seen.has(k)) return; seen.add(k); out.push(Object.assign({company:name}, extra||{})); };
  (DATA.companies||[]).forEach(c=>add(c.company,{category:c.category,region:c.region}));
  (DATA.contacts||[]).forEach(c=>add(c.company));
  (DATA.supply||[]).forEach(r=>add(r.provider,{category:'Supply',region:r.geography}));
  (DATA.demand||[]).forEach(r=>add(r.company||r.domain,{category:'Demand'}));
  return out;
}
// datalist <option>s for a lookup input, sorted and capped for a snappy modal.
// Each option carries a label (company · role, or category · region) so the
// dropdown shows WHO the match is — e.g. "Alex Doe  Example Cloud · Account
// Manager" — not just a bare name, and duplicate first names are tellable apart.
function lookupOptions(src){
  const seen=new Set(), out=[];
  if(src==='broker'){
    // Everyone we co-broker with (2026-12-01): broker cards, co-brokerage folders in 04-Broker
    // and broker capacity views (SCD-BR-xx). Same firm spelled two ways (Acme / ACME, Acme / AcmeOps) counts once.
    out.push({value:'Direct (no co-broker)', label:''});
    if(!CAPM.d && !CAPM._coLoading){ CAPM._coLoading=true; fetch('api/capacity/master',{cache:'no-store'}).then(r=>r.json()).then(d=>{ if(!CAPM.d) CAPM.d=d; }).catch(()=>{}); }
    const key=v=>String(v||'').toLowerCase().replace(/[^a-z0-9]/g,''), keys=[];
    const dup=k=>keys.some(x=>x===k||(x.length>=4&&k.length>=4&&(x.startsWith(k)||k.startsWith(x))));
    const views=(CAPM.d&&CAPM.d.copies)||{};
    const add=(name,label)=>{ const k=key(name); if(!k||dup(k)) return; keys.push(k); out.push({value:name,label}); };
    (DATA.brokers||[]).filter(b=>b&&b.name&&!b.removed).forEach(b=>add(b.name,[pipeStage('brokers',b.name),views[b.name]&&views[b.name].code].filter(Boolean).join(' · ')));
    Object.entries(views).forEach(([n,c])=>add(n,'broker view '+(c&&c.code||'')));
    (((DRIVE||{}).categories||{}).broker||{folders:[]}).folders.forEach(f=>{ const n=f&&(f.name||f); if(n&&!/^inactive$/i.test(n)) add(n,'co-brokerage folder'); });
    return out.sort((x,y)=>x.value==='Direct (no co-broker)'?-1:y.value==='Direct (no co-broker)'?1:x.value.toLowerCase().localeCompare(y.value.toLowerCase()));
  }
  if(src==='company'){
    crmCompaniesIdx().forEach(c=>{ const k=(c.company||'').toLowerCase(); if(!k||seen.has(k))return; seen.add(k);
      out.push({value:c.company, label:[c.category,c.region].filter(Boolean).join(' · ')}); });
  } else {
    crmPeople().forEach(p=>{ const k=(p.name||'').toLowerCase(); if(!k||seen.has(k))return; seen.add(k);
      out.push({value:p.name, label:[p.company,p.title||p.category].filter(Boolean).join(' · ')}); });
  }
  return out.sort((a,b)=>a.value.toLowerCase().localeCompare(b.value.toLowerCase())).slice(0,4000);
}

/* ---------- modal forms ---------- */
const FORMS = {
  orders:[['side','Side','select',[{v:'Bid',l:'Demand'},{v:'Offer',l:'Supply'}]],['status','Status — Active (in the book) and Indicative are set by the order book check; set Traded or Expired here','select',['Active','Indicative','Traded','Expired']],
    ['hot','Hot — one of the current top priorities','checkbox',{wide:true}],
    ['public','Public — on the Counter and in the broker / supplier sheets, only while the status is Active','checkbox',{wide:true}],
    ['public_price','Show price — publish the price too (otherwise it reads "On request")','checkbox',{wide:true}],
    ['_gate','Supply publish gate — all five must be in hand before a supply offer is shown outside','group',[
      ['gate_agreement','Broker / referral agreement signed by both sides','checkbox',{wide:true}],
      ['gate_po','Hardware purchase order, binding (placed, not "ordered on prepayment")','checkbox',{wide:true}],
      ['gate_dc','Data center contract','checkbox',{wide:true}],
      ['gate_signoff','Supplier\'s capacity sign-off sheet signed off','checkbox',{wide:true}],
      ['gate_msa','Supplier MSA','checkbox',{wide:true}]]],
    ['_venue','Compute Matching (outside venue) — only after the Counter rule and gate pass; `venue line` makes the sanitised line','group',[
      ['cm_consent','Client\'s written consent to list on Compute Matching (names the platform, what the platform sees, the fields shown)','checkbox',{wide:true}],
      ['cm_fee_cover','Signed agreement pays SCD for introductions made through third-party platforms (supply)','checkbox',{wide:true}],
      ['cm_handle','Handle Compute Matching assigned (e.g. GPU-7F3A2)','text'],
      ['cm_status','Listing','select',['','Posted','Pulled']]]],
    ['company','Company','lookup',{src:'company'}],['contact','Contact','lookup',{src:'contact'}],['sku','SKU','datalist',SKUS],
    ['via_role','Comes through — co-broker (an end customer behind them) or broker (asking itself)','select',['','co-broker','broker']],
    ['via_name','Co-broker / broker name','text'],['request_type','Request type','select',['','Hardware']],
    ['nodes','Nr. of Nodes (8 cards/node)','text'],['quantity','Nr. of Cards (GPUs)','text'],
    ['start_date','Desired start date','text'],
    ['contract_length','Desired contract length','select',[''].concat(PRICE_TERMS)],
    ['location_pref','Location preference','text'],
    ['hard_req_flag','Hard requirement — start date, contract length & location above are must-have','checkbox',{wide:true}],
    ['hard_req','Hard requirements (demand)','textarea'],['additional_info','Additional info (supply)','textarea'],
    ['pricing_options','Pricing','pricing'],
    ['pricing_text','Pricing options as text (paste them as you got them)','textarea'],['currency','Currency','select',['USD','EUR']],
    ['interconnect','Interconnect','text'],
    ['form_factor','Form factor','text'],['payment_terms','Payment terms','text'],
    ['end_user','End user (demand): own use, or placed for which kind of end customer','text'],
    ['ownership','Ownership (supply): owner, or how many parties to the owner','text'],
    ['hw_status','Hardware status (supply): delivered and racked, or on order (binding PO, delivery date)','text'],
    ['non_circ','Non-circumvention','text'],
    ['first_quoted','First quoted (set from the first message; YYYY-MM-DD or timestamp)','text'],
    ['quoted','Last confirmed on (YYYY-MM-DD)','text'],
    ['confirmed_how','Confirmed how — direct: the party itself said so; indirect: someone else did, or the deal moved','select',['','direct','indirect']],
    ['comment','Comment','textarea'],['source','Source','text'],
    ['__optional__','Optional','group',[
      ['region','Region (matching key)','text'],['availability','Availability','text'],
      ['fee','Fee $/GPU-hr','text'],
      ['tenancy','Tenancy','select',['','reserved','committed']]]]],
  deals:[['stage','Stage','select',[{v:'Qualification',l:'Qualification'},{v:'Supply Match',l:'Supply Match'},{v:'Terms Alignment',l:'Introduction'},{v:'Negotiation',l:'Out for signature'},{v:'Closed Won',l:'Closed Won'},{v:'Closed Lost',l:'Closed Lost'}]],['deal_type','Deal type','select',[{v:'',l:'—'}].concat(DEAL_TYPES)],
    ['hot','Hot deal — one of the current top priorities','checkbox',{wide:true}],
    ['pending','Pending — is it still live? Confirm the latest status (asked in the twice-weekly check)','checkbox',{wide:true}],
    ['dealname','Deal name (auto)','text'],
    ['customer','Customer','lookup',{src:'company'}],['supplier','Supplier','lookup',{src:'company'}],
    ['cobroker','Co-broker (who shares the fee)','lookup',{src:'broker'}],['sku','SKU','datalist',SKUS],
    ['nodes','Nodes / servers (8 GPUs each)','text'],['quantity','GPUs','text'],
    ['gpu_hr_price','Price $/GPU-hr (customer)','text',{only:['GPUaaS'],ph:'e.g. 4.20'}],
    ['server_price','Price per server (USD)','text',{only:['Hardware'],ph:'e.g. 560000 or 560k'}],
    ['colo_kw','Committed kW','text',{only:['CoLocation'],ph:'e.g. 500'}],
    ['colo_rate_kw','$/kW/month all-in','text',{only:['CoLocation'],ph:'e.g. 265'}],
    ['colo_mrc','Monthly charge MRC (if not per kW)','text',{only:['CoLocation'],ph:'e.g. 134300'}],
    ['colo_nrc','One-time fees NRC (USD)','text',{only:['CoLocation'],ph:'e.g. 341875'}],
    ['colo_escalation','Escalation %/yr','text',{only:['CoLocation'],ph:'e.g. 3'}],
    ['fee_basis','Fee basis','select',FEE_BASES],['margin_per_gpuhr','Fee $/hr (basis $/GPU-hr)','text'],
    ['fee_pct_tcv','Fee % of TCV (basis % of TCV)','text'],
    ['term_months','Term','select',[{v:'',l:'—'}].concat(TERMS)],['amount','TCV (USD)','text'],
    ['__tcv__','TCV calculation','tcvcalc'],['currency','Currency','text'],
    ['hard_req','Hard requirements (demand)','textarea'],['additional_info','Additional info (supply)','textarea'],
    ['country','Country','text'],['region','Region','text'],['form_factor','Form factor','text']],
  offers:[['date','Date offered (YYYY-MM-DD)','text'],['status','Status','select',OFFER_STATUSES],
    ['customer','Customer','lookup',{src:'company'}],['contact','Contact','lookup',{src:'contact'}],
    ['supplier','Supplier / source','lookup',{src:'company'}],['sku','SKU','datalist',SKUS],
    ['nodes','Nr. of Nodes (8 cards/node)','text'],['quantity','Nr. of Cards (GPUs)','text'],
    ['price','Price offered $/GPU-hr','text'],['term','Term','select',[''].concat(PRICE_TERMS)],
    ['region','Region','text'],['cluster','Cluster / SKU code (paste from Order Book)','text'],
    ['notes','Notes','textarea']],
  contacts:[['company','Company','text'],['name','Name','text'],['title','Title / Role','text'],['email','Email','text'],
    ['phone','Phone','text'],['telegram','Telegram','text'],['website','Website','text'],['linkedin','LinkedIn','text'],
    ['category','Category','select',['','Supply','Demand'].concat(FIN_CATS)],['warmth','Warmth','select',['','HOT','WARM','COOL','DNE']],
    ['deskaas','DeskaaS account (we run their deal desk)','checkbox',{wide:true}],
    ['last_contact','Last contact','text'],['context','Context','textarea'],['source','Source','text']],
  brokers:[['name','Broker firm','text'],['aliases','Also known as (comma-separated, for matching emails/meetings)','text'],['stage','Stage','select',PIPES.brokers],
    ['split','Split (SCD/Broker/Execution)','select',['40/40/20','50/50']],['website','Website','text'],
    ['agreement_status','Co-brokerage agreement','select',AGREEMENT_STATES],['signed_date','Signed on (YYYY-MM-DD)','text'],
    ['agreement_folder','Drive folder URL (signed agreement)','text'],['agreement_file','Agreement file URL','text'],
    ['last_interaction','Last interaction (YYYY-MM-DD)','text'],['next_step','Next step','text'],
    ['contacts','Contacts — one per line: Name | Role | email | LinkedIn','textarea'],['notes','Notes','textarea']],
  activity:[['date','Date','text'],['type','Type','select',['call','followup','email','meeting']],
    ['company','Company','text'],['contact','Contact','text'],['notes','Notes','textarea'],
    ['next_action','Next action','text'],['due_date','Due (YYYY-MM-DD)','text']],
};
let editing = null;
function openForm(collection, id, defaults, opts){
  const spec = FORMS[collection]; if(!spec) return;
  const rec = id ? DATA[collection].find(r=>r.id===id) : (defaults||{});
  editing = { collection, id };
  const banner = opts && opts.banner ? `<div class="intake-banner">${esc(opts.banner)}</div>` : '';
  const renderField = ([k,label,type,opts])=>{
    const v = rec[k]!=null?rec[k]:((k==='date'||k==='quoted')?today():'');
    // Expandable "Optional" section — wraps its sub-fields in a <details>.
    if(type==='group') return `<details class="fld wide opt-group"><summary>${esc(label)}</summary>`
        + `<div class="opt-grid">${opts.map(renderField).join('')}</div></details>`;
    // Repeating pricing options (up to 5): $/GPU-hr · term · down payment.
    if(type==='pricing') return pricingWidget(rec);
    // A single yes/no flag (e.g. "Hard requirement"). Stored as "yes"/"".
    if(type==='checkbox') return `<div class="fld ${opts&&opts.wide?'wide':''} fld-check">`
      + `<label class="chk"><input type="checkbox" data-k="${k}" data-type="checkbox" ${(v===true||v==='yes'||v==='true'||v==='on')?'checked':''}>`
      + `<span>${esc(label)}</span></label></div>`;
    const wide = type==='textarea';
    let inp;
    if(type==='select') inp = `<select data-k="${k}">${opts.map(o=>{
        const ov=(o&&o.v!==undefined)?o.v:o, ol=(o&&o.l!==undefined)?o.l:o;
        return `<option value="${esc(ov)}" ${String(ov)===String(v)?'selected':''}>${esc(ol)}</option>`;
      }).join('')}</select>`;
    else if(type==='datalist'){ const dlid='dl_'+k;
      inp = `<input data-k="${k}" list="${dlid}" value="${esc(v)}" placeholder="pick or type a SKU…" autocomplete="off">`
          + `<datalist id="${dlid}">${opts.map(o=>`<option value="${esc(o)}">`).join('')}</datalist>`; }
    else if(type==='lookup'){ const dlid='dl_'+k; const src=(opts&&opts.src)||'contact';
      const ph = src==='company' ? 'type to search companies, supply & demand…' : 'type a name to search the contact database…';
      inp = `<input data-k="${k}" data-lookup="${src}" list="${dlid}" value="${esc(v)}" placeholder="${ph}" autocomplete="off">`
          + `<datalist id="${dlid}">${lookupOptions(src).map(o=>`<option value="${esc(o.value)}"${o.label?` label="${esc(o.label)}"`:''}>`).join('')}</datalist>`
          + `<div class="lookup-hint" data-hint="${k}"></div>`; }
    else if(type==='textarea') inp = `<textarea data-k="${k}">${esc(v)}</textarea>`;
    else if(type==='tcvcalc') return `<div class="fld wide"><label>${esc(label)}</label><div id="tcvCalc" class="lookup-hint" style="font-size:13px"></div></div>`;
    else inp = `<input data-k="${k}" value="${esc(v)}"${opts&&opts.ph?` placeholder="${esc(opts.ph)}"`:''}>`;
    const only = opts && opts.only ? ` data-only="${esc(opts.only.join(','))}"` : '';
    return `<div class="fld ${wide?'wide':''}"${only}><label>${label}</label>${inp}</div>`;
  };
  const fields = spec.map(renderField).join('');
  document.getElementById('modal').innerHTML = `
    <h2>${id?'Edit':'New'} ${collection.slice(0,-1)}</h2>
    ${banner}
    <div class="form-grid">${fields}
      ${JOURNALLED.includes(collection)?`<div class="fld wide"><label>Reason for this change · kept in the history</label><input id="mWhy" placeholder="${id?'e.g. buyer confirmed 12 months on today\'s call':'where this came from'}" autocomplete="off"></div>`:''}
      ${id&&JOURNALLED.includes(collection)?historyBlock(collection,id):''}</div>
    <div class="modal-actions">
      <div>${id?'<button class="btn btn-sm" id="mDel" style="color:var(--rose)">Delete</button>':''}</div>
      <div class="right"><button class="btn btn-sm" id="mCancel">Cancel</button>
        <button class="btn btn-primary btn-sm" id="mSave">Save</button></div></div>`;
  document.getElementById('overlay').classList.add('show');
  document.getElementById('mCancel').onclick = closeForm;
  document.getElementById('mSave').onclick = saveForm;
  loadHistory(document.getElementById('modal'));
  if(id) document.getElementById('mDel').onclick = ()=>delRecord(collection,id);
  // Nodes → Cards live auto-calc (8 cards/node). Typing nodes fills the total
  // card count; users can still type cards directly when nodes is left blank.
  if(collection==='orders'||collection==='deals'||collection==='offers'){
    const nodesEl=document.querySelector('#modal [data-k="nodes"]');
    const qtyEl=document.querySelector('#modal [data-k="quantity"]');
    if(nodesEl&&qtyEl) nodesEl.addEventListener('input',()=>{
      const m=nodesEl.value.match(/\d[\d,]*/);
      if(m) qtyEl.value=String(parseInt(m[0].replace(/,/g,''),10)*8);
    });
    wireLookups();
  }
  // Deal name is derived, not typed: read-only, and it follows the fields live.
  if(collection==='deals'){
    const nameEl=document.querySelector('#modal [data-k="dealname"]');
    const cur=()=>{ const r={}; document.querySelectorAll('#modal [data-k]').forEach(el=>{ r[el.dataset.k]=el.value.trim(); }); return r; };
    const sync=()=>{ if(nameEl) nameEl.value=dealName(cur()); };
    if(nameEl){ nameEl.readOnly=true; nameEl.tabIndex=-1; nameEl.title='Set automatically: Customer <> Supplier: Nodes, GPUs, Term'; }
    // TCV follows the deal type: show only that type's inputs and the live calculation.
    const amtEl=document.querySelector('#modal [data-k="amount"]'), calcEl=document.getElementById('tcvCalc');
    const tcvSync=()=>{
      const r=cur(), t=r.deal_type||'', c=tcvCalc(r);
      document.querySelectorAll('#modal [data-only]').forEach(f=>{ f.hidden=!f.dataset.only.split(',').includes(t); });
      if(!amtEl||!calcEl) return;
      amtEl.readOnly = c.tcv>0;
      if(c.tcv>0){ amtEl.value=String(Math.round(c.tcv)); calcEl.innerHTML=`<b>${esc(t)}:</b> ${esc(c.formula)} = <b>${esc(money(c.tcv))}</b> · saved as TCV`; }
      else if(c.manual) calcEl.innerHTML = t ? `<b>${esc(t)}:</b> type the TCV directly (a guess is fine, e.g. 17.9M)` : 'Pick a deal type to calculate TCV — or type it directly';
      else calcEl.innerHTML = `<b>${esc(t)}:</b> enter ${esc(c.need.join(', '))} to calculate TCV — or type a TCV guess`;
    };
    document.querySelectorAll('#modal [data-k]').forEach(el=>{ el.addEventListener('input',sync); el.addEventListener('change',sync);
      if(el.dataset.k!=='amount'){ el.addEventListener('input',tcvSync); el.addEventListener('change',tcvSync); } });
    sync(); tcvSync();
  }
  wirePricing();
}
// ---- Pricing options widget (order intake) ----
// Reads an order's pricing options as an array. Stored as a JSON string so the
// sheet/CRM backends keep a single scalar column; falls back to the legacy
// single price/term/down_payment fields for orders saved before this existed.
function pricingOptionsOf(rec){
  let arr=[];
  try{ if(typeof rec.pricing_options==='string' && rec.pricing_options) arr=JSON.parse(rec.pricing_options);
       else if(Array.isArray(rec.pricing_options)) arr=rec.pricing_options; }catch(e){ arr=[]; }
  if(!arr.length && (rec.price||rec.term_months||rec.down_payment)){
    const legacyTerm=Object.keys(TERM_MONTHS).find(k=>String(TERM_MONTHS[k])===String(rec.term_months));
    arr=[{price:rec.price||'',term:legacyTerm||'',down:rec.down_payment||''}];
  }
  return arr;
}
function pricingRow(p){
  p=p||{};
  return `<div class="price-row">
    <input class="pr-price" value="${esc(p.price||'')}" placeholder="$/GPU-hr" inputmode="decimal">
    <select class="pr-term"><option value="">term…</option>${PRICE_TERMS.map(t=>
      `<option value="${t}" ${t===p.term?'selected':''}>${t}</option>`).join('')}</select>
    <input class="pr-down" value="${esc(p.down||'')}" placeholder="down payment" >
    <button type="button" class="btn btn-sm pr-del" title="Remove">×</button>
  </div>`;
}
function pricingWidget(rec){
  const rows=pricingOptionsOf(rec);
  const html=(rows.length?rows:[{}]).map(pricingRow).join('');
  return `<div class="fld wide pricing-fld">
    <label>Pricing options <span class="bf-hint" style="text-transform:none;letter-spacing:0">$/GPU-hr · term · down payment — up to 5, supply needs all three</span></label>
    <div id="pricingRows">${html}</div>
    <button type="button" class="btn btn-sm" id="addPrice">+ Add pricing option</button>
  </div>`;
}
function wirePricing(){
  const wrap=document.getElementById('pricingRows'); if(!wrap) return;
  const addBtn=document.getElementById('addPrice');
  const refresh=()=>{ if(addBtn) addBtn.style.display=wrap.querySelectorAll('.price-row').length>=5?'none':''; };
  if(addBtn) addBtn.onclick=()=>{ if(wrap.querySelectorAll('.price-row').length>=5) return;
    wrap.insertAdjacentHTML('beforeend',pricingRow({})); refresh(); };
  wrap.addEventListener('click',e=>{ const del=e.target.closest('.pr-del'); if(!del) return;
    if(wrap.querySelectorAll('.price-row').length>1) del.closest('.price-row').remove();
    else { const r=del.closest('.price-row'); r.querySelectorAll('input').forEach(i=>i.value=''); r.querySelector('select').value=''; }
    refresh(); });
  refresh();
}
// ---- Contact / company lookup wiring (order + deal intake) ----
// As you type a counterparty, match it against the CRM+Supply+Demand universe:
//  · a name match auto-fills the Company field (when empty) and flags "in CRM";
//  · an unknown name flags "new — added on save" (syncCrm creates the record);
//  · if the picked contact is on record at a DIFFERENT company than the one on
//    the order, flag the mismatch and offer: (a) keep the difference, or
//    (b) update the company on the contact's CRM record.
function wireLookups(){
  const people = crmPeople(), companies = crmCompaniesIdx();
  const findPerson = n => { n=(n||'').trim().toLowerCase(); return n && people.find(p=>p.name.toLowerCase()===n); };
  const findCompany = n => { n=(n||'').trim().toLowerCase(); return n && companies.find(c=>c.company.toLowerCase()===n); };
  const companyEl = document.querySelector('#modal [data-k="company"]');
  const contactEl = document.querySelector('#modal [data-k="contact"]');
  const hintOf = k => document.querySelector('#modal [data-hint="'+k+'"]');
  const setHint = (k,cls,html)=>{ const h=hintOf(k); if(h){ h.className='lookup-hint'+(cls?' '+cls:''); h.innerHTML=html||''; } };
  // Remembers a "keep the difference" choice so we stop nagging for that pair.
  let keepDiff = null;

  // Option (b): write the order's company back onto the contact's CRM record and
  // persist it (survives even if the order itself is cancelled).
  function updateContactCompany(p, newCompany){
    const nl=p.name.trim().toLowerCase(), oldCo=(p.company||'').trim().toLowerCase();
    const c = DATA.contacts.find(x=>(x.name||'').trim().toLowerCase()===nl && (x.company||'').trim().toLowerCase()===oldCo)
           || DATA.contacts.find(x=>(x.name||'').trim().toLowerCase()===nl);
    if(c){ c.company=newCompany; c.updated_at=nowISO();
      recordOp({type:'upsert', collection:'contacts', row:c}); pushRecord('contacts', c); persist();
      toast('Contact company updated → '+newCompany,'ok'); }
    p.company=newCompany;                 // keep the in-session index consistent
  }

  function refreshCompanyHint(){
    if(!companyEl || !companyEl.dataset.lookup) return;
    const val=companyEl.value.trim();
    if(!val){ setHint('company','',''); return; }
    const c=findCompany(val);
    if(c){ const bits=[c.category, c.region].filter(Boolean).map(esc).join(' · ');
      setHint('company','ok','✓ known company'+(bits?' — '+bits:'')); }
    else setHint('company','new','＋ new company — will be added on save');
  }

  function refreshContactHint(){
    if(!contactEl) return;
    const val=contactEl.value.trim();
    if(!val){ setHint('contact','',''); keepDiff=null; return; }
    const p=findPerson(val);
    if(!p){ setHint('contact','new','＋ new person — will be added to Contacts on save'); return; }
    const recCo=(p.company||'').trim();
    const typedCo=(companyEl?companyEl.value.trim():'');
    // Fill an empty company for them, and mirror region if blank.
    if(!typedCo && recCo && companyEl){ companyEl.value=recCo; refreshCompanyHint(); }
    const regEl=document.querySelector('#modal [data-k="region"]');
    if(regEl && !regEl.value.trim() && p.region){ regEl.value=p.region; }
    const now=(companyEl?companyEl.value.trim():'');          // company after any auto-fill
    const meta=[p.title, p.category, p.region].filter(Boolean).map(esc).join(' · ');
    const reach=[p.email, p.phone, p.telegram].filter(Boolean).map(esc).join(' · ');
    const okLine=()=> setHint('contact','ok','✓ in the contact database — '+esc(recCo||now||'no company on file')
        +(meta?' · '+meta:'')+(reach?' <span class="src">'+reach+'</span>':'')
        +(p.src&&p.src!=='contact'?' <span class="src">('+esc(p.src)+')</span>':''));
    if(recCo && now && recCo.toLowerCase()!==now.toLowerCase()){
      // MISMATCH — company on the order differs from the contact's record.
      const key=val.toLowerCase()+'|'+now.toLowerCase();
      if(keepDiff===key){
        setHint('contact','warn','↔ '+esc(val)+' kept at order company <b>'+esc(now)+'</b> (CRM stays <b>'+esc(recCo)
          +'</b>) · <a href="#" data-lk="fix">update contact instead</a>');
      } else {
        setHint('contact','warn','⚠ <b>'+esc(val)+'</b> is on record at <b>'+esc(recCo)+'</b>, not <b>'+esc(now)+'</b>. '
          +'<a href="#" data-lk="keep">keep difference</a> &nbsp;·&nbsp; '
          +'<a href="#" data-lk="fix">update company in contact → '+esc(now)+'</a>');
      }
      const h=hintOf('contact');
      if(h) h.querySelectorAll('[data-lk]').forEach(a=>a.onclick=e=>{ e.preventDefault();
        if(a.dataset.lk==='keep'){ keepDiff=key; refreshContactHint(); }
        else { updateContactCompany(p, now); keepDiff=null; refreshContactHint(); } });
      return;
    }
    keepDiff=null; okLine();
  }

  // Company field: refresh its own hint AND re-check the contact link on change.
  if(companyEl && companyEl.dataset.lookup){
    const onCo=()=>{ refreshCompanyHint(); refreshContactHint(); };
    companyEl.addEventListener('input',onCo); companyEl.addEventListener('change',onCo);
  }
  if(contactEl){ contactEl.addEventListener('input',refreshContactHint); contactEl.addEventListener('change',refreshContactHint); }

  // Any other company-type lookups (deal Customer/Supplier) — simple known/new hint.
  document.querySelectorAll('#modal [data-lookup="company"]').forEach(el=>{
    if(el===companyEl) return;
    const k=el.dataset.k;
    const upd=()=>{ const val=el.value.trim();
      if(!val){ setHint(k,'',''); return; }
      const c=findCompany(val);
      if(c){ const bits=[c.category, c.region].filter(Boolean).map(esc).join(' · ');
        setHint(k,'ok','✓ known company'+(bits?' — '+bits:'')); }
      else setHint(k,'new','＋ new company — will be added on save'); };
    el.addEventListener('input',upd); el.addEventListener('change',upd); upd();
  });

  refreshCompanyHint(); refreshContactHint();      // initial state
}
function closeForm(){ document.getElementById('overlay').classList.remove('show'); editing=null; }
function saveForm(){
  const {collection,id} = editing;
  const rec = {};
  document.querySelectorAll('#modal [data-k]').forEach(el=>{
    rec[el.dataset.k] = el.dataset.type==='checkbox' ? (el.checked?'yes':'') : el.value.trim();
  });
  // Safety net: if the card total is blank but nodes were given, derive
  // cards = nodes x 8 (8 cards/node) so an entry is never saved with no total.
  if((collection==='orders'||collection==='deals'||collection==='offers') && !rec.quantity){
    const n=(rec.nodes||'').match(/\d[\d,]*/);
    if(n) rec.quantity=String(parseInt(n[0].replace(/,/g,''),10)*8);
  }
  // Collect the pricing options (order intake). Keep every row with something in it;
  // primary option (first) mirrors into the legacy price/term_months/down_payment
  // so order cards, the match engine and the deal math keep working.
  if(collection==='orders'){
    const rows=[...document.querySelectorAll('#modal .price-row')].map(r=>({
      price:r.querySelector('.pr-price').value.trim(),
      term:r.querySelector('.pr-term').value,
      down:r.querySelector('.pr-down').value.trim(),
    })).filter(p=>p.price||p.term||p.down);
    // Supply (Offer) must quote at least one full option: price + term + down payment.
    if(rec.side==='Offer'){
      const ok=rows.some(p=>p.price&&p.term&&p.down);
      if(!ok && !rec.pricing_text){ toast('Supply needs a pricing option with price, term and down payment, or the pricing as text','err'); return; }
    }
    rec.pricing_options=JSON.stringify(rows);
    const p0=rows[0];
    // A term the dropdown cannot show ("12-24", "pay-per-use") is kept, never blanked by a save.
    const was=id ? DATA.orders.find(r=>r.id===id) : null;
    const oddTerm=!!(was && was.term_months && !Object.values(TERM_MONTHS).some(v=>String(v)===String(was.term_months)));
    if(p0 && TERM_MONTHS[p0.term]!=null) rec.term_months=String(TERM_MONTHS[p0.term]);
    else if(!oddTerm) rec.term_months='';
    rec.price=p0?p0.price:''; rec.down_payment=p0?p0.down:'';
    // The preference fields feed the structured matching keys when those are
    // blank, so region / term / availability (SKU code + match engine) stay populated.
    if(!rec.region && rec.location_pref) rec.region=rec.location_pref;
    if(!rec.availability && rec.start_date) rec.availability=rec.start_date;
    if(!rec.term_months && rec.contract_length) rec.term_months=String(TERM_MONTHS[rec.contract_length]!=null?TERM_MONTHS[rec.contract_length]:'');
  }
  if(collection==='deals'){ const c=tcvCalc(rec); if(c.tcv>0) rec.amount=String(Math.round(c.tcv)); }
  if(collection==='deals' && PIPELINE_STAGES.includes(rec.stage) && !(tcvOf(rec)>0)){
    const g = dealTCV(Object.assign({}, id ? DATA.deals.find(r=>r.id===id) : {}, rec));
    toast(`${rec.stage} deals need a TCV — enter at least a guess (e.g. 17.9M)`+(g?` · estimate from price ≈ ${money(g)}`:''),'err');
    const a=document.querySelector('#modal [data-k="amount"]'); if(a) a.focus();
    return;
  }
  if(collection==='deals') rec.dealname = dealName(rec);
  if(JOURNALLED.includes(collection)){
    const whyEl=document.getElementById('mWhy'), why=whyEl?whyEl.value.trim():'';
    const old = id ? DATA[collection].find(r=>r.id===id) : null;
    const moved = old ? (WHY_KEYS[collection]||[]).filter(k=>k in rec && String(old[k]==null?'':old[k])!==String(rec[k]==null?'':rec[k])) : [];
    if(moved.length && !why){ toast('Add a reason: '+moved.join(', ')+' changed','err'); if(whyEl) whyEl.focus(); return; }
    if(why) rec._why = why;
  }
  let saved;
  if(id){ const i=DATA[collection].findIndex(r=>r.id===id); rec.id=id;
    saved=Object.assign({},DATA[collection][i],rec);
    // Stamp/refresh the unique SKU code before syncing (id is set by now).
    if(collection==='orders'){ saved.sku_code = skuCode(saved); }
    DATA[collection][i]=saved; pushRecord(collection,saved); }
  else { rec.id = uid(collection[0].toUpperCase());
    if(collection==='orders'){ rec.sku_code = skuCode(rec); }
    DATA[collection].unshift(rec); saved=rec; pushRecord(collection,rec); }
  recordOp({type:'upsert', collection, row: saved});
  if(collection==='activity') stampLastContact(saved);
  // if this order came from a public-board inbound, mark that inbound converted
  if(collection==='orders' && inboundPending){
    const ib=(DATA.board_inbound||[]).find(x=>x.id===inboundPending);
    if(ib){ ib.added=true; ib.orderId=saved.id; }
    inboundPending=null;
  }
  syncCrm(collection, saved);
  persist(); closeForm(); renderAll(); toast(collection==='orders'&&saved.side?`Added to order book · ${saved.side==='Bid'?'Demand':'Supply'}`:'Saved','ok');
}
// CRM: logging an interaction keeps the contact's last_contact current.
function stampLastContact(act){
  if(!act.company || !act.date) return;
  const co = act.company.trim().toLowerCase(), who = (act.contact||'').trim().toLowerCase();
  DATA.contacts.forEach(c=>{
    if((c.company||'').trim().toLowerCase()!==co) return;
    if(who && (c.name||'').trim().toLowerCase()!==who) return;
    if(!c.last_contact || c.last_contact < act.date){
      c.last_contact = act.date;
      recordOp({type:'upsert', collection:'contacts', row: c});
    }
  });
}
// Reusable "are you sure?" gate. Resolves true only if the user confirms.
// Rendered above everything (its own overlay), so it works on top of the edit modal.
function askConfirm(message, opts){
  opts = opts || {};
  return new Promise(resolve=>{
    const ov=document.createElement('div'); ov.className='confirm-ov';
    ov.innerHTML=`<div class="confirm-card">
      <div class="confirm-msg">${esc(message)}</div>
      ${opts.sub?`<div class="confirm-sub">${esc(opts.sub)}</div>`:''}
      <div class="confirm-acts">
        <button class="btn btn-sm" data-c="no">${esc(opts.cancel||'Cancel')}</button>
        <button class="btn btn-sm btn-danger" data-c="yes">${esc(opts.yes||'Delete')}</button>
      </div></div>`;
    document.body.appendChild(ov);
    const done=v=>{ ov.remove(); document.removeEventListener('keydown',onKey); resolve(v); };
    const onKey=e=>{ if(e.key==='Escape') done(false); };
    document.addEventListener('keydown',onKey);
    ov.querySelector('[data-c="no"]').onclick=()=>done(false);
    ov.querySelector('[data-c="yes"]').onclick=()=>done(true);
    ov.addEventListener('click',e=>{ if(e.target===ov) done(false); });
    ov.querySelector('[data-c="yes"]').focus();
  });
}
/* ---------- Archive + Trash lifecycle (soft delete) ----------
 * Deleting anything moves it to the Archive (kept 30 days), then a daily sweep
 * (scripts/archive_sweep.py) promotes it to Trash for another 30 days, then
 * purges it. Nothing is hard-deleted from the UI except an explicit "Delete
 * forever" from the Trash. The archive travels inside state.json, so the Gdrive
 * backup covers it too. */
var ARCHIVE_DAYS=30, TRASH_DAYS=30;
function archiveLabel(x){ return x.record&&(x.record.company||x.record.customer||x.record.dealname||x.record.name||x.record.title||x.record.sku||x.record.id)||x.recordId||'item'; }
function daysSince(iso){ return (Date.now()-new Date(iso).getTime())/86400000; }
// Move a record out of its collection into the Archive (stage=archive).
function softDelete(collection,id){
  const rec=(DATA[collection]||[]).find(r=>r.id===id);
  if(!rec) return false;
  DATA[collection]=DATA[collection].filter(r=>r.id!==id);
  DATA.archive=DATA.archive||[];
  DATA.archive.unshift({id:uid('ARC'), collection, recordId:id, record:rec,
    stage:'archive', deletedAt:new Date().toISOString()});
  recordOp({type:'delete', collection, id});
  return true;
}
// Put a record back where it came from.
function restoreArchived(archId){
  const i=(DATA.archive||[]).findIndex(a=>a.id===archId); if(i<0) return;
  const a=DATA.archive[i];
  DATA[a.collection]=DATA[a.collection]||[];
  if(!DATA[a.collection].some(r=>r.id===a.recordId)) DATA[a.collection].unshift(a.record);
  DATA.archive.splice(i,1);
  recordOp({type:'upsert', collection:a.collection, row:a.record});
  persist(); renderAll(); toast('Restored');
}
async function purgeArchived(archId){
  const a=(DATA.archive||[]).find(x=>x.id===archId); if(!a) return;
  if(!await askConfirm('Delete forever?',{sub:archiveLabel(a),yes:'Delete forever'})) return;
  DATA.archive=DATA.archive.filter(x=>x.id!==archId);
  persist(); renderArchive(); renderStats(); toast('Deleted forever');
}
async function delRecord(collection,id){
  const rec=(DATA[collection]||[]).find(r=>r.id===id)||{};
  const noun=collection.slice(0,-1);
  const name=rec.company||rec.customer||rec.dealname||rec.name||rec.title||id;
  if(!await askConfirm(`Move this ${noun} to the Archive?`, {sub:name, yes:'Archive', cancel:'Keep'})) return;
  softDelete(collection,id);
  if(CFG.gateway) apiPost({action:'delete',sheet:collection,row:{id}}).catch(()=>{});
  persist(); closeForm(); renderAll(); toast('Moved to Archive');
}
function renderArchive(){
  const el=document.getElementById('pane-archive'); if(!el) return;
  const items=(DATA.archive||[]).slice().sort((a,b)=>(b.deletedAt||'').localeCompare(a.deletedAt||''));
  const archived=items.filter(x=>x.stage!=='trash'), trashed=items.filter(x=>x.stage==='trash');
  const cA=document.getElementById('c-archive'); if(cA) cA.textContent=items.length?items.length:'';
  const row=(x)=>{
    const inTrash=x.stage==='trash';
    const since=x.deletedAt?Math.floor(daysSince(x.deletedAt)):0;
    // days left before the next lifecycle step
    const left=inTrash
      ? Math.max(0, Math.ceil(TRASH_DAYS - daysSince(x.movedToTrashAt||x.deletedAt)))
      : Math.max(0, Math.ceil(ARCHIVE_DAYS - daysSince(x.deletedAt)));
    const fate=inTrash?`purges in ${left}d`:`to Trash in ${left}d`;
    return `<tr>
      <td><span class="pill ${inTrash?'lost':'qual'}">${inTrash?'Trash':'Archive'}</span></td>
      <td>${esc(x.collection)}</td>
      <td><strong>${esc(archiveLabel(x))}</strong></td>
      <td class="mono">${esc((x.deletedAt||'').slice(0,10))} · ${since}d ago</td>
      <td class="mono" style="color:var(--faint)">${fate}</td>
      <td style="white-space:nowrap">
        <button class="btn btn-sm" data-arestore="${esc(x.id)}">Restore</button>
        <button class="btn btn-sm btn-danger" data-apurge="${esc(x.id)}">Delete forever</button></td></tr>`;
  };
  el.innerHTML=`
    <div class="section-h" style="margin-top:0">Archive &amp; Trash — deleted items are kept ${ARCHIVE_DAYS} days in Archive, then ${TRASH_DAYS} days in Trash, then purged. Everything here is also in the Gdrive backup.</div>
    <div class="table-wrap"><table><thead><tr><th>Where</th><th>Type</th><th>Item</th><th>Deleted</th><th>Lifecycle</th><th></th></tr></thead>
    <tbody>${items.length?[...archived,...trashed].map(row).join(''):'<tr><td colspan="6" class="empty">Nothing archived. Deleted items land here for '+(ARCHIVE_DAYS+TRASH_DAYS)+' days before they are gone for good.</td></tr>'}</tbody></table></div>`;
  el.querySelectorAll('[data-arestore]').forEach(b=>b.onclick=()=>restoreArchived(b.dataset.arestore));
  el.querySelectorAll('[data-apurge]').forEach(b=>b.onclick=()=>purgeArchived(b.dataset.apurge));
}

/* ---------- intake: screenshot / paste (the default "+ New" path) ----------
   Drop a screenshot or paste a text message → the server parses it (Claude) into
   draft order rows you review before saving. "Manual" falls back to the form.   */
let INTAKE = { image_b64:'', image_mime:'', thumb:'' };
function commitOrder(row){
  row.id = uid('O');
  DATA.orders.unshift(row);
  recordOp({type:'upsert', collection:'orders', row});
  pushRecord('orders', row);
  syncCrm('orders', row);
}
function openIntake(collection){
  if(collection && collection!=='orders') return openForm(collection);
  if(BROKER) return openForm('orders');                                // the AI intake parser is SCD-only   // only orders have an intake parser
  INTAKE = { image_b64:'', image_mime:'', thumb:'' };
  renderIntake();
  document.getElementById('overlay').classList.add('show');
}
function renderIntake(){
  document.getElementById('modal').innerHTML = `
    <h2>New order</h2>
    <div class="seg">
      <button id="segUp" class="on">Upload / paste</button>
      <button id="segMan">Manual</button>
    </div>
    <div class="intake-note">Drop a screenshot of the order, or paste the text message. The desk reads out the
      hardware class, side, quantity, bid/ask, term and time-to-deploy — you review before it lands.</div>
    <div class="drop" id="intakeDrop">
      <b>Drop a screenshot here</b> or click to choose
      <small>or paste an image (⌘/Ctrl+V) — PNG / JPG</small>
      <input type="file" id="intakeFile" accept="image/*" hidden>
    </div>
    <div id="intakeThumb"></div>
    <div class="intake-or">and / or</div>
    <textarea class="intake-ta" id="intakeText" placeholder="Paste the message… e.g. “Have 128x H200 in Frankfurt, ask $3.90/hr, 12mo, ready in 3 weeks”"></textarea>
    <div class="modal-actions">
      <div></div>
      <div class="right">
        <button class="btn btn-sm" id="intakeCancel">Cancel</button>
        <button class="btn btn-primary btn-sm" id="intakeParse">Parse &amp; review</button>
      </div></div>`;
  const drop = document.getElementById('intakeDrop'), file = document.getElementById('intakeFile');
  drop.onclick = ()=>file.click();
  file.onchange = e=>{ if(e.target.files[0]) loadIntakeImage(e.target.files[0]); };
  ['dragover','dragenter'].forEach(ev=>drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.add('over');}));
  ['dragleave','drop'].forEach(ev=>drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.remove('over');}));
  drop.addEventListener('drop',e=>{ const f=e.dataTransfer.files[0]; if(f) loadIntakeImage(f); });
  document.getElementById('segMan').onclick = ()=>openForm('orders');
  document.getElementById('intakeCancel').onclick = closeForm;
  document.getElementById('intakeParse').onclick = runIntake;
  renderIntakeThumb();
}
function loadIntakeImage(f){
  if(!/^image\//.test(f.type)){ toast('Not an image','err'); return; }
  const r = new FileReader();
  r.onload = ()=>{ const d=r.result; INTAKE.thumb=d;
    INTAKE.image_b64 = d.includes(',')?d.split(',')[1]:d; INTAKE.image_mime=f.type; renderIntakeThumb(); };
  r.readAsDataURL(f);
}
function renderIntakeThumb(){
  const el = document.getElementById('intakeThumb'); if(!el) return;
  el.innerHTML = INTAKE.thumb
    ? `<div class="thumb"><img src="${INTAKE.thumb}"><span>screenshot attached</span><button id="thumbX" title="remove">✕</button></div>` : '';
  const x = document.getElementById('thumbX');
  if(x) x.onclick = ()=>{ INTAKE={image_b64:'',image_mime:'',thumb:''}; renderIntakeThumb(); };
}
// clipboard-paste an image while the intake modal is open
document.addEventListener('paste',e=>{
  if(!document.getElementById('overlay').classList.contains('show')) return;
  if(!document.getElementById('intakeDrop')) return;
  const item = [...(e.clipboardData?.items||[])].find(i=>i.type.startsWith('image/'));
  if(item){ const f=item.getAsFile(); if(f){ loadIntakeImage(f); toast('Screenshot pasted','ok'); } }
});
async function runIntake(){
  const text = (document.getElementById('intakeText')?.value||'').trim();
  if(!text && !INTAKE.image_b64){ toast('Add a screenshot or some text first','err'); return; }
  const btn = document.getElementById('intakeParse');
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span>Reading…';
  try{
    const r = await fetch('api/intake', { method:'POST',
      headers:{'Content-Type':'text/plain;charset=utf-8'},
      body: JSON.stringify({ text, image_b64:INTAKE.image_b64, image_mime:INTAKE.image_mime, source:'upload' }) });
    const d = await r.json();
    if(!d.ok) throw new Error(d.error||'parse failed');
    const orders = d.orders||[];
    if(!orders.length){ toast('No order found — opening manual entry','err'); return openForm('orders'); }
    if(orders.length===1){ closeForm(); return openForm('orders', null, orders[0],
      {banner:'Parsed from your '+(INTAKE.image_b64?'screenshot':'message')+' — check the fields, then Save.'}); }
    renderIntakeReview(orders);
  }catch(e){
    toast('Parse failed: '+e.message,'err');
    if(btn){ btn.disabled=false; btn.textContent='Parse & review'; }
  }
}
// >1 order parsed: show a review list; edit any, or add all as drafts at once.
let REVIEW = [];
function renderIntakeReview(orders){
  REVIEW = orders;
  const card = (o,i)=>{
    const cls = o.side==='Bid'?'bid':'offer';
    const chips = [o.sku&&`<span class="chip sku">${esc(o.sku)}</span>`,
      o.quantity&&`<span class="chip">${esc(o.quantity)} GPU</span>`,
      o.price&&`<span class="chip">${(o.currency==='EUR'?'€':'$')+esc(o.price)}/hr</span>`,
      o.term_months&&`<span class="chip">${esc(o.term_months)}mo</span>`,
      o.region&&`<span class="chip">${esc(o.region)}</span>`,
      o.availability&&`<span class="chip">${esc(o.availability)}</span>`].filter(Boolean).join('');
    return `<div class="rev-card ${cls}">
      <div class="rev-top"><span class="rev-co">${esc(o.company||'—')}</span>
        <span class="rev-side ${cls}">${cls}</span>
        <span class="rev-actions"><button class="btn" data-rev-edit="${i}">Edit</button>
          <button class="btn" data-rev-drop="${i}">Discard</button></span></div>
      <div class="rev-meta">${chips||'<span class="chip">no fields</span>'}</div></div>`;
  };
  document.getElementById('modal').innerHTML = `
    <h2>${orders.length} orders parsed</h2>
    <div class="intake-note">Review the drafts. Add them all as <b>indicative</b> orders, or edit any one first.</div>
    <div id="revList">${orders.map(card).join('')}</div>
    <div class="modal-actions"><div>
        <button class="btn btn-sm" id="revBack">← Back</button></div>
      <div class="right"><button class="btn btn-primary btn-sm" id="revAddAll">Add all ${orders.length} as drafts</button></div></div>`;
  document.getElementById('revBack').onclick = renderIntake;
  document.getElementById('revAddAll').onclick = ()=>{
    REVIEW.forEach(o=>commitOrder(Object.assign({}, o)));
    persist(); closeForm(); renderAll(); toast(REVIEW.length+' draft orders added','ok');
  };
  document.querySelectorAll('[data-rev-edit]').forEach(b=>b.onclick=()=>{
    const o = REVIEW[+b.dataset.revEdit]; closeForm();
    openForm('orders', null, o, {banner:'Parsed draft — check the fields, then Save.'}); });
  document.querySelectorAll('[data-rev-drop]').forEach(b=>b.onclick=()=>{
    REVIEW.splice(+b.dataset.revDrop,1);
    if(!REVIEW.length){ closeForm(); toast('All drafts discarded'); return; }
    renderIntakeReview(REVIEW); });
}

/* ---------- CRM auto-fill: an order/deal from a company not yet in the book
   creates the company (and a contact stub) so nothing brokered is off-CRM.  */
function slugify(s){ return (s||'').toLowerCase().replace(/[^a-z0-9]+/g,'-').replace(/^-+|-+$/g,'').slice(0,40)||'x'; }
function hasCompany(name){ const n=(name||'').trim().toLowerCase();
  return !!n && DATA.companies.some(c=>(c.company||'').trim().toLowerCase()===n); }
function ensureCompany(name, meta){
  name=(name||'').trim(); if(!name || hasCompany(name)) return;
  const m = meta||{};
  const row = { id:'co-'+slugify(name)+'-'+uid('').slice(-4).toLowerCase(), company:name,
    category:m.category||'', warmth:'', region:m.region||'', business_model:'', website:'',
    context:'Auto-added from '+(m.from||'the order book'), source:'auto:'+(m.from||'desk') };
  DATA.companies.unshift(row);
  recordOp({type:'upsert', collection:'companies', row}); pushRecord('companies', row);
}
function ensureContact(company, name, meta){
  company=(company||'').trim(); name=(name||'').trim();
  const cl=company.toLowerCase(), nl=name.toLowerCase(); const m=meta||{};
  if(!company && !name) return;
  const exact = DATA.contacts.some(c=>(c.company||'').trim().toLowerCase()===cl &&
    (nl ? (c.name||'').trim().toLowerCase()===nl : true));
  if(exact) return;
  // no named person and the company already has a contact → don't add a blank one
  if(!name && company && DATA.contacts.some(c=>(c.company||'').trim().toLowerCase()===cl)) return;
  const row = { id:'ct-'+slugify(company||name)+'-'+uid('').slice(-4).toLowerCase(),
    company, name, title:'', email:'', phone:'', category:m.category||'', warmth:'',
    context:'Auto-added from '+(m.from||'the order book'), last_contact:'',
    source:'auto:'+(m.from||'desk'), telegram:'', website:'', linkedin:'' };
  DATA.contacts.unshift(row);
  recordOp({type:'upsert', collection:'contacts', row}); pushRecord('contacts', row);
}
// After an order/deal is saved, make sure its counterparties exist in the CRM.
function syncCrm(collection, row){
  if(collection==='orders'){
    const cat = row.side==='Offer' ? 'Supply' : 'Demand';
    ensureCompany(row.company, {from:'order', region:row.region, category:cat});
    ensureContact(row.company, row.contact, {from:'order', category:cat});
  } else if(collection==='deals'){
    ensureCompany(row.customer, {from:'deal', region:row.region, category:'Demand'});
    ensureCompany(row.supplier, {from:'deal', region:row.region, category:'Supply'});
  } else if(collection==='offers'){
    ensureCompany(row.customer, {from:'offer', region:row.region, category:'Demand'});
    if(row.supplier) ensureCompany(row.supplier, {from:'offer', region:row.region, category:'Supply'});
    if(row.contact) ensureContact(row.customer, row.contact, {from:'offer', category:'Demand'});
  }
}

/* ---------- Onboarding = one click: new supplier / broker / customer + their Google files ----------
   Runs the capacity pipeline's own command on the server (scripts/capacity admin …, under the
   pipeline lock): supplier -> Drive folder, capacity sign-off sheet, Introductions sheet;
   broker / customer -> own folder + locked capacity view (no download / print / copy). */
const ONB={type:'broker', job:null, poll:null};
const ONB_TYPES={supplier:'Supplier', broker:'Broker', customer:'Customer'};
async function onbRun(body){
  let r, j;
  try{ r=await fetch('api/capacity/admin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}); j=await r.json(); }
  catch(e){ toast('Request failed: '+e.message,'err'); return; }
  if(!j.ok){ toast(j.error||('Error '+r.status),'err'); return; }
  ONB.job=j.job; renderOnboarding(); onbPoll();
}
function onbPoll(){
  clearTimeout(ONB.poll);
  if(!ONB.job||ONB.job.status!=='running') return;
  ONB.poll=setTimeout(async()=>{
    try{ const r=await fetch('api/capacity/admin/job?id='+encodeURIComponent(ONB.job.id),{cache:'no-store'}); const j=await r.json(); if(j.ok) ONB.job=j.job; }catch(e){}
    if(ONB.job.status!=='running') toast(ONB.job.status==='ok'?ONB.job.name+' created':'Could not create '+ONB.job.name,ONB.job.status==='ok'?'ok':'err');
    if(activePane()==='onboarding') renderOnboarding();
    onbPoll();
  },2000);
}
function onbLinks(out){
  // the command prints "<what>: https://…" lines; show them as named links
  return (out||'').split('\n').map(l=>l.match(/^\s*([^:]+?)(?: (?:created|found|ready))?:\s*(https:\/\/\S+)/)).filter(Boolean)
    .map(m=>`<a class="btn btn-sm" href="${esc(m[2])}" target="_blank" rel="noopener">${esc(m[1].trim())} ↗</a>`).join(' ');
}
function renderOnboarding(){
  const pane=document.getElementById('pane-onboarding'); if(!pane) return;
  const job=ONB.job, busy=job&&job.status==='running', t=ONB.type;
  const name=(document.getElementById('onbName')||{}).value||'';
  const region=(document.getElementById('onbRegion')||{}).value||'US';
  pane.innerHTML=`
  <div class="section-h" style="margin-top:0">Master sheets</div>
  <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:18px">
    <a class="chip link" href="${CAPACITY_SHEET}" target="_blank" rel="noopener" title="Real supplier names — never share">📊 Internal master</a>
    <a class="chip link" href="${CAPACITY_SHEET_ANON}" target="_blank" rel="noopener" title="SupplierNN-Region aliases — source for all broker / customer views">🕶️ Internal anonymized master</a>
    <a class="chip link" href="${CAPACITY_BROKER_VIEW}" target="_blank" rel="noopener" title="Broker view">👁️ Broker view</a>
  </div>
  <div class="section-h">Add a supplier, broker or customer</div>
  <div class="onb-card" style="max-width:640px">
    <div style="display:flex;gap:6px">${Object.entries(ONB_TYPES).map(([k,l])=>`<button class="btn btn-sm${k===t?' btn-primary':''}" data-onbtype="${k}">${l}</button>`).join('')}</div>
    <div style="display:flex;gap:8px;align-items:flex-end">
      <div class="fld" style="flex:1"><label>${ONB_TYPES[t]} name</label><input id="onbName" value="${esc(name)}" placeholder="${t==='supplier'?'e.g. Example Cloud':t==='broker'?'e.g. Example Brokers':'e.g. Example AI Labs'}"></div>
      ${t==='supplier'?`<div class="fld"><label>Region</label><select id="onbRegion">${['US','Europe','APAC'].map(r=>`<option${r===region?' selected':''}>${r}</option>`).join('')}</select></div>`:''}
      <button class="btn btn-primary" id="onbGo"${busy?' disabled':''}>${busy?'Creating…':'Create'}</button>
    </div>
    <div class="sub">${t==='supplier'?'Creates their Drive folder, capacity sign-off sheet (locked, ready to fill in) and Introductions sheet.'
      :t==='broker'?'Creates their folder in 04-Broker and their broker view (read-only, no download / copy), filled with the current capacity.'
      :'Creates their folder in 02-Customer and their customer view (read-only, no download / copy), filled with the current capacity.'} Sharing stays with you.</div>
  </div>
  ${job?`<div style="max-width:640px;margin-top:12px">
    <div class="sub ${job.status==='ok'?'onb-ok':job.status==='failed'?'onb-fail':''}" style="margin-bottom:8px"><b>${esc(job.name||job.action)}</b> · ${busy?'creating… (about a minute)':job.status==='ok'?'done':'failed'}</div>
    ${job.status==='ok'?`<div style="display:flex;flex-wrap:wrap;gap:6px">${onbLinks(job.output)||'<span class="sub">nothing new (it already existed)</span>'}</div>`:''}
    ${job.status==='failed'?`<div class="onb-log">${esc(job.output||'')}</div>`:''}
  </div>`:''}
  <div class="sub" style="margin-top:18px"><a href="https://www.swisscomputedesk.ch/bos" target="_blank" rel="noopener">How it all fits together ↗</a></div>`;
  pane.querySelectorAll('[data-onbtype]').forEach(b=>b.onclick=()=>{ ONB.type=b.dataset.onbtype; renderOnboarding(); const i=document.getElementById('onbName'); if(i) i.focus(); });
  const go=()=>{ const n=(document.getElementById('onbName').value||'').trim(); if(!n){ toast('Name is required','err'); return; }
    const body={action:'add-'+ONB.type, name:n}; if(ONB.type==='supplier') body.region=document.getElementById('onbRegion').value;
    onbRun(body); };
  document.getElementById('onbGo').onclick=go;
  document.getElementById('onbName').onkeydown=e=>{ if(e.key==='Enter'&&!busy) go(); };
}

/* ---------- wiring ---------- */
// Panes render lazily: renderAll paints the stats bar + the visible pane right away and
// marks the rest stale; stale panes render one per idle slot (keeps tab badges fresh)
// or immediately when opened (switchTab). Re-rendering all ~20 panes synchronously on
// every edit was >1 s of frozen UI.
const PANE_RENDER = {
  tasks:()=>renderTasks(), book:()=>renderBook(), deals:()=>renderDeals(),
  offers:()=>renderOffers(), crm:()=>{ renderContacts(); renderSupply(); renderDemand(); renderCRMSwitch(); },
  crmoverview:()=>renderCRMOverview(), supplier:()=>renderWorkingTab('supplier'), customer:()=>renderWorkingTab('customer'),
  deskaas:()=>renderDeskAAS(), brokers:()=>renderBrokers(), finance:()=>renderFinance(), board:()=>renderBoard(), onboarding:()=>renderOnboarding(),
  audience:()=>renderAudience(), site:()=>renderSite(), newsletter:()=>renderNewsletter(), linkedin:()=>renderLinkedin(),
  market:()=>renderMarket(), archive:()=>renderArchive(), economics:()=>{ renderEconomics(); if(BROKER) brokerEconomics(); },
  counter:()=>renderCounter(), pricing:()=>renderPricing(), felix:()=>renderFelix(),
};
const STALE = new Set();
let staleIdle = null;
const onIdle = window.requestIdleCallback ? (cb=>requestIdleCallback(cb,{timeout:2000})) : (cb=>setTimeout(()=>cb({timeRemaining:()=>12, didTimeout:false}),30));
function activePane(){ const t=document.querySelector('.tab.active'); return t&&t.dataset.pane||'tasks'; }
function renderPane(p){
  if(!STALE.delete(p) || !PANE_RENDER[p]) return;
  try{ PANE_RENDER[p](); }catch(e){ console.error('render '+p, e); }
}
function renderStale(dl){
  staleIdle = null;
  for(const p of STALE){ renderPane(p); if(!dl.didTimeout && dl.timeRemaining()<8) break; }
  if(STALE.size) staleIdle = onIdle(renderStale);
}
function renderAll(){
  try{ renderStats(); }catch(e){ console.error('render stats', e); }
  Object.keys(PANE_RENDER).forEach(p=>STALE.add(p));
  renderPane(activePane());
  if(!staleIdle) staleIdle = onIdle(renderStale);
  if(drawerId) renderDrawer(); }
// Each pane gets its own URL (/deals, /market, …) so a refresh reopens the
// page you were on instead of dumping you back on the order book. 'book' is
// the home pane and lives at '/'.
var PANES=['counter','pricing','tasks','felix','book','deals','crmoverview','supplier','customer','deskaas','brokers','finance','linkedin','crm','board','onboarding','audience','site','economics','archive','offers','newsletter','market'];
var PANE_ALIAS={contacts:'crm',supply:'crm',demand:'crm'};  // old URLs → CRM sub-views
// Retired panes (30 Nov 2026) → the combined outreach view. The server also 302s these URLs.
var PANE_REDIRECT={matches:'linkedin',outreach:'linkedin',floor:'counter',exchange:'counter'};  // the shared desk is the Counter; /exchange and /floor are old URLs
function paneFromPath(){ var p=(location.pathname||'/').replace(/^\/+|\/+$/g,'');
  if(PANE_REDIRECT[p]){ p=PANE_REDIRECT[p]; try{ history.replaceState({pane:p},'',(BROKER&&p==='counter')?'/':'/'+p); }catch(e){} }
  if(PANE_ALIAS[p]){ CRM_VIEW=p; return 'crm'; } return PANES.indexOf(p)>=0?p:(BROKER?'counter':'tasks'); }
// The top-bar "CRM" tab (crmgrp) groups the five working boards; it reopens the last one used.
const CRM_GROUP=['crmoverview','supplier','customer','deskaas','brokers','finance','linkedin'];
function switchTab(pane, push){
  if(PANE_REDIRECT[pane]) pane=PANE_REDIRECT[pane];
  if(PANE_ALIAS[pane]){ CRM_VIEW=pane; pane='crm'; }
  if(pane==='crmgrp'){ let last; try{ last=localStorage.getItem('scd_crm_group'); }catch(e){} pane=CRM_GROUP.includes(last)?last:'crmoverview'; }
  const inGroup=CRM_GROUP.includes(pane);
  if(inGroup){ try{ localStorage.setItem('scd_crm_group',pane); }catch(e){} }
  const gb=document.getElementById('crmGroupBar'); if(gb) gb.classList.toggle('on',inGroup);
  if(PANES.indexOf(pane)<0) pane='tasks';
  if(document.querySelector('.tab-archived[data-pane="'+pane+'"]')) document.getElementById('tabs').classList.add('show-archived');
  document.querySelectorAll('.tab').forEach(t=>t.classList.toggle('active',t.dataset.pane===pane||(t.dataset.pane==='crmgrp'&&inGroup)));
  document.querySelectorAll('.pane').forEach(p=>p.classList.toggle('active',p.id==='pane-'+pane));
  renderPane(pane);                     // no-op unless this pane is stale
  if(DATA && DATA.orders){ try{ renderStats(); }catch(e){ console.error('render stats', e); } }   // Order Book tab has its own tiles
  if(Array.isArray(DATA.contacts)){      // data loaded (switchTab also runs before boot finishes)
    if(pane==='market') renderMarket();   // refresh the live feed each time the tab opens
    if(pane==='counter') loadCounter();
    if(pane==='felix') loadFelix(true);
    if(pane==='pricing') loadPricing();
    if(pane==='audience') loadAudience(); // pull the latest portal view-analytics
    if(pane==='site') loadSite();         // pull the latest website visits
    if(pane==='newsletter') renderNewsletter();
    if(pane==='linkedin'){ wlNewVisit(); renderLinkedin(); }
    if(pane==='crm') renderCRMSwitch();
  }
  if(push!==false){ var url=(pane===(BROKER?'counter':'tasks'))?'/':'/'+pane;
    if(location.pathname!==url) history.pushState({pane:pane},'',url); }
}
window.addEventListener('popstate',function(){ switchTab(paneFromPath(), false); });
document.addEventListener('click',e=>{
  if(e.target.closest('#tabArchivedToggle')){ document.getElementById('tabs').classList.toggle('show-archived'); return; }
  const tab=e.target.closest('.tab'); if(tab && tab.dataset.pane){ if(document.getElementById('tabs').classList.contains('tabs-editing')) return; if(tab.dataset.pane==='time'){ location.href='/time/'; return; }   // time-use dashboard is its own page
    switchTab(tab.dataset.pane); return; }
  const nw=e.target.closest('[data-new]'); if(nw){
    if(nw.dataset.new==='orders') openIntake('orders');
    else { let pf; if(nw.dataset.cat) pf={category:nw.dataset.cat}; else if(nw.dataset.deskaas) pf={deskaas:'yes'};
      openForm(nw.dataset.new, null, pf); } return; }
  const pa=e.target.closest('[data-portal]'); if(pa){ e.stopPropagation(); portalAction(pa.dataset.portal, pa.dataset.id, pa); return; }
  const ed=e.target.closest('[data-edit]'); if(ed){ const [c,id]=ed.dataset.edit.split(':'); openForm(c,id); return; }
  const md=e.target.closest('[data-matchdeal]'); if(md){ const x=MATCH_CACHE[+md.dataset.matchdeal];
    if(x) openForm('deals', null, dealFromMatch(x)); return; }
  const dr=e.target.closest('[data-drawer]'); if(dr && !e.target.closest('a')){ openDrawer(dr.dataset.drawer); return; }
  if(e.target.id==='overlay') closeForm();
});
document.getElementById('btnNew').onclick = ()=>{
  const active=document.querySelector('.tab.active').dataset.pane;
  const target = ({book:'orders',deals:'deals',offers:'offers',contacts:'contacts',finance:'contacts',deskaas:'contacts',brokers:'brokers',crm:'contacts',supplier:'contacts',customer:'contacts',activity:'activity'})[active]||'orders';
  if(target==='orders') openIntake('orders'); else openForm(target);
};
/* Theme: Light / Dark / Auto (follows the OS) — selector top right, remembered per browser.
   The early <head> script sets data-theme before first paint; this wires the selector + logo. */
function applyTheme(mode){
  document.documentElement.setAttribute('data-theme',mode);
  const dark = mode==='dark' || (mode==='auto' && matchMedia('(prefers-color-scheme:dark)').matches);
  const img=document.querySelector('.logo img'), src=document.querySelector('.logo source');
  if(src) src.remove();
  if(img) img.src = dark ? '/assets/web-header-logo-dark.png?v=4' : '/assets/web-header-logo-light.png?v=4';
  const sel=document.getElementById('themeSel'); if(sel) sel.value=mode;
}
(function(){
  let mode='light'; try{ mode=localStorage.getItem('scd_theme')||'light'; }catch(e){}
  applyTheme(mode);
  document.getElementById('themeSel').onchange=e=>{ const m=e.target.value; try{ localStorage.setItem('scd_theme',m); }catch(_){} applyTheme(m); };
  matchMedia('(prefers-color-scheme:dark)').addEventListener('change',()=>{ const m=document.documentElement.getAttribute('data-theme'); if(m==='auto') applyTheme('auto'); });
})();
/* "✎ Edit tabs" (next to Sync) turns on an edit mode that lets you, per browser:
     • drag the top tabs into your own order
     • rename the top tab labels in place (Deals, Customer, …)
     • rename the kanban stage-column headers on every board (Deals + the
       Supplier/Customer/DeskaaS/Broker pipelines)
   All three are remembered in localStorage and re-applied on load. Renames are
   DISPLAY-ONLY: the underlying stage value stored on each card is never changed,
   so drag-and-drop, filtering and the pill colours all keep working. */
let EDITING=false;
const TAB_ORDER_KEY='scd_tab_order', TAB_LABEL_KEY='scd_tab_labels', STAGE_LABEL_KEY='scd_stage_labels';
function lsGet(k){ try{ return JSON.parse(localStorage.getItem(k)||'{}')||{}; }catch(e){ return {}; } }
function lsSet(k,v){ try{ localStorage.setItem(k,JSON.stringify(v)); }catch(e){} }
function applyTabOrder(){
  let order; try{ order=JSON.parse(localStorage.getItem(TAB_ORDER_KEY)||'null'); }catch(e){}
  if(!Array.isArray(order)) return;
  const bar=document.getElementById('tabs'), tog=document.getElementById('tabArchivedToggle');
  // archived tabs stay behind the "Archived ▾" toggle even if an older saved order lists them up front
  order.forEach(p=>{ const t=bar.querySelector('.tab[data-pane="'+p+'"]'); if(t && !t.classList.contains('tab-archived')) bar.insertBefore(t,tog); });
  // an order saved before the Time tab existed: keep Time right after Economics
  const tm=bar.querySelector('.tab[data-pane="time"]'), ec=bar.querySelector('.tab[data-pane="economics"]');
  if(tm && ec && !order.includes('time')) ec.after(tm);
}
function saveTabOrder(){
  const order=[...document.querySelectorAll('#tabs .tab[data-pane]')].map(t=>t.dataset.pane);
  lsSet(TAB_ORDER_KEY,order);
}
// Top-tab label overrides. Each .tab-label keeps its shipped default in data-def
// so clearing the text (or retyping the default) removes the override.
function applyTabLabels(){
  const m=lsGet(TAB_LABEL_KEY);
  document.querySelectorAll('#tabs .tab[data-pane] .tab-label').forEach(el=>{
    if(el.dataset.def==null) el.dataset.def=el.textContent.trim();
    const pane=el.closest('.tab').dataset.pane;
    el.textContent = (m[pane]!=null && m[pane]!=='') ? m[pane] : el.dataset.def;
  });
}
function saveTabLabel(el){
  const tab=el.closest('.tab[data-pane]'); if(!tab) return;
  const pane=tab.dataset.pane, def=el.dataset.def||'', val=el.textContent.trim(), m=lsGet(TAB_LABEL_KEY);
  if(!val||val===def){ delete m[pane]; el.textContent=def; } else m[pane]=val;
  lsSet(TAB_LABEL_KEY,m);
}
// Kanban stage-column label overrides, keyed by "<board>::<canonical stage>".
// Shipped display names (2026-12-01): the deal board reads Introduction / Out for signature;
// the stored stage values (and every script keyed on them) stay Terms Alignment / Negotiation.
const STAGE_LABEL_DEFAULTS = {'deals::Terms Alignment':'Introduction','deals::Negotiation':'Out for signature'};
function stageDefault(board,stage){ return STAGE_LABEL_DEFAULTS[board+'::'+stage]||stage; }
function stageLabel(board,stage){ const m=lsGet(STAGE_LABEL_KEY); return m[board+'::'+stage]||stageDefault(board,stage); }
function saveStageLabel(pill){
  const board=pill.dataset.board, stage=pill.dataset.stage; if(!board||!stage) return;
  const val=pill.textContent.trim(), key=board+'::'+stage, m=lsGet(STAGE_LABEL_KEY);
  if(!val||val===stageDefault(board,stage)){ delete m[key]; pill.textContent=stageDefault(board,stage); } else m[key]=val;
  lsSet(STAGE_LABEL_KEY,m);
}
(function(){
  const bar=document.getElementById('tabs'), btn=document.getElementById('btnTabEdit'); let dragEl=null;
  applyTabOrder(); applyTabLabels();
  btn.title='Reorder tabs, and rename tab + stage-column labels';
  btn.onclick=()=>{
    EDITING=!EDITING; bar.classList.toggle('tabs-editing',EDITING); document.body.classList.toggle('tabs-editing',EDITING);
    btn.textContent=EDITING?'✓ Done':'✎ Edit tabs'; btn.classList.toggle('btn-primary',EDITING);
    bar.querySelectorAll('.tab[data-pane]').forEach(t=>t.draggable=EDITING);
    bar.querySelectorAll('.tab[data-pane] .tab-label').forEach(el=>el.contentEditable=EDITING?'true':'false');
    renderAll();   // re-render boards so stage-column headers gain/drop contenteditable
    if(!EDITING){ saveTabOrder(); toast('Tabs saved','ok'); }
  };
  // Commit a rename on blur; Enter commits (no newline), Esc cancels the field.
  bar.addEventListener('keydown',e=>{ if(!EDITING) return; const el=e.target.closest('.tab-label'); if(!el) return;
    if(e.key==='Enter'){ e.preventDefault(); el.blur(); } else if(e.key==='Escape'){ applyTabLabels(); el.blur(); } });
  bar.addEventListener('focusout',e=>{ if(!EDITING) return; const el=e.target.closest('.tab-label'); if(el) saveTabLabel(el); });
  document.addEventListener('keydown',e=>{ if(!EDITING) return; const p=e.target.closest('.kcol-head .pill[data-stage]'); if(!p) return;
    if(e.key==='Enter'){ e.preventDefault(); p.blur(); } else if(e.key==='Escape'){ p.textContent=stageLabel(p.dataset.board,p.dataset.stage); p.blur(); } });
  document.addEventListener('focusout',e=>{ if(!EDITING) return; const p=e.target.closest('.kcol-head .pill[data-stage]'); if(p) saveStageLabel(p); });
  bar.addEventListener('dragstart',e=>{ if(!EDITING||e.target.closest('.tab-label')) return; const t=e.target.closest('.tab[data-pane]'); if(!t) return;
    dragEl=t; t.classList.add('dragging'); if(e.dataTransfer){ e.dataTransfer.effectAllowed='move'; e.dataTransfer.setData('text/plain',t.dataset.pane); } });
  bar.addEventListener('dragover',e=>{ if(!dragEl) return; e.preventDefault();
    const t=e.target.closest('.tab[data-pane]'); if(!t||t===dragEl) return;
    const r=t.getBoundingClientRect(); bar.insertBefore(dragEl, (e.clientX-r.left)>r.width/2 ? t.nextSibling : t); });
  bar.addEventListener('dragend',()=>{ if(dragEl) dragEl.classList.remove('dragging'); dragEl=null; saveTabOrder(); });
})();
document.getElementById('btnRefresh').onclick = ()=>{ setSync('local','syncing…'); loadState().then(renderAll); };
document.addEventListener('keydown',e=>{ if(e.key==='Escape'){
  if(document.getElementById('overlay').classList.contains('show')) closeForm();
  else closeDrawer();
}});

/* ---------- boot ---------- */
setSync('local','loading…');
brokerBoot();                          // no-op on SCD's own desk
switchTab(paneFromPath(), false);     // open the pane named in the URL, not always the order book
let booted = false, paintedRev = null;
// Instant paint from the local snapshot while the server state loads; the server stays
// authoritative and replaces it below (re-rendering only if it is actually newer).
IDB.get('state').then(snap=>{
  if(booted || !anyRows(snap)) return;
  DATA = snap; REV = snap._rev || 0; paintedRev = REV;
  COLLECTIONS.forEach(c=>{ if(!Array.isArray(DATA[c])) DATA[c]=[]; });
  if(!DATA.activity) DATA.activity = [];
  renderAll(); setSync('local','syncing…');
});
loadState().then(()=>{
  booted = true; bootDone();
  if(paintedRev === null || paintedRev !== REV || PENDING_OPS.length) renderAll();
  if(CFG.gateway && CFG.pollMs>0) setInterval(pullFromSheet, CFG.pollMs);
  // Live refresh: new Intake tasks (task_gate → task_sync, ~2 min after a Granola call)
  // appear without a reload. Cheap rev check via /api/health; the full state is fetched
  // only when the server is newer, and never while this tab has unsaved edits or the
  // user is typing — same adopt-server-state path as the 409 merge in pushOnce().
  setInterval(refreshFromServer, 30000);
  document.addEventListener('visibilitychange', ()=>{ if(!document.hidden) refreshFromServer(); });
});
async function refreshFromServer(){
  if(document.hidden || pushing || PENDING_OPS.length || wlPending) return;
  const busy = ()=>{ const a=document.activeElement; return a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName); };
  if(busy()) return;
  try{
    const h = await fetch(STATE_URL.replace(/state$/,'health'), {cache:'no-store'});
    if(!h.ok) return;
    const rev = (await h.json()).rev || 0;
    if(rev <= REV) return;
    const s = await fetchServer();
    if(!anyRows(s) || (s._rev||0) <= REV || pushing || PENDING_OPS.length || busy()) return;
    DATA = replayOps(s, PENDING_OPS);
    COLLECTIONS.forEach(c=>{ if(!Array.isArray(DATA[c])) DATA[c]=[]; });
    if(!DATA.activity) DATA.activity = [];
    REV = s._rev || 0;
    saveSnapshot(); renderAll();
  }catch(e){}
}

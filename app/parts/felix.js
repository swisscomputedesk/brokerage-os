/* The Felix page: every message Felix wants to send, next to the order and the last Slack messages.
   Data: GET /api/felix. Answers: POST /api/felix/decide (server/felix_page.py). */
var FELIX = null, FELIX_FILTER = 'all', FELIX_BUSY = {}, FELIX_LOADING = false;
var FELIX_STATE = {};
var FELIX_EDITS = {};
var FELIX_MUTING = {};  // channel -> 'Stopping…' / 'Unmuting…' while the request runs (the owner, 15 Dec: stop monitoring a channel)
(function(){ if(document.getElementById('fx-state-css')) return; const st = document.createElement('style'); st.id = 'fx-state-css';
  st.textContent = `.fx-status{display:flex;flex-direction:column;gap:8px;justify-content:center;min-height:120px;font-size:13px}
.fx-status-h{display:flex;align-items:center;gap:8px;font-weight:600}
.fx-spin{width:16px;height:16px;border:2px solid var(--border2);border-top-color:var(--gold);border-radius:50%;animation:fxspin .8s linear infinite;flex:none}
@keyframes fxspin{to{transform:rotate(360deg)}}
.fx-bar{height:4px;border-radius:2px;background:var(--surface2);overflow:hidden}.fx-bar i{display:block;height:100%;width:40%;background:var(--gold);animation:fxbar 1.4s ease-in-out infinite}
@keyframes fxbar{0%{margin-left:-40%}100%{margin-left:100%}}
.fx-ok{color:var(--mint-ink,#1d6b3a)}.fx-err{color:var(--rose-ink,#9b1c1c)}.fx-q{color:var(--peach-ink)}
.fx-done-li{font-size:12.5px;background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:6px 10px;opacity:.85}
.fx-card.fx-busy{opacity:.92}`;
  document.head.appendChild(st); })();
function felixHM(t){ const d = new Date(t||Date.now()); return String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0'); }
function felixOutcome(action, msg, at){
  const m = String(msg||''), hm = felixHM(at);
  if(/already |withdrawn by Felix|expired on/i.test(m)) return m.replace(/^F\d+: /,'');   // handled before this click
  const sent = m.match(/sent to (#[\w.-]+)( \(edited\))?/i);
  if(sent) return `Sent to ${sent[1]} at ${hm}${sent[2]?' (your edited text)':''}`;
  if(action==='reject') return `Rejected at ${hm}` + (/^F\d+: /.test(m) ? ' · '+m.replace(/^F\d+: /,'') : '');
  return m.replace(/^F\d+: /,'') + ` (${hm})`;
}
function felixStatus(it, st){
  if(st.phase==='busy') return `<div class="fx-status"><div class="fx-status-h"><span class="fx-spin"></span>${
      st.action==='reject'?'Rejecting…':'Sending…'}</div><div class="fx-bar"><i></i></div>
    <div class="fx-note">${st.action==='reject'?'Telling Felix to drop it.':'Felix re-reads the channel first, then posts in #'+esc(it.channel||'')+'. Up to a minute.'}</div></div>`;
  if(st.phase==='queued') return `<div class="fx-status"><div class="fx-status-h fx-q">Not sent yet</div><div>${esc(String(st.msg||'').replace(/^F\d+: /,''))}</div>
    <div class="fx-acts"><button class="btn btn-sm" data-fxact="back">Back to draft</button></div></div>`;
  return `<div class="fx-status"><div class="fx-status-h fx-err">${st.action==='reject'?'Not rejected':'Not sent'}</div><div>${esc(String(st.msg||'failed').replace(/^F\d+: /,''))}</div>
    <div class="fx-acts"><button class="btn btn-primary btn-sm" data-fxact="retry">Retry</button><button class="btn btn-sm" data-fxact="back">Back to draft</button></div></div>`;
}
function loadFelix(force){
  if(FELIX && !force){ renderFelix(); }
  fetch('/api/felix', {credentials:'same-origin'}).then(r=>r.ok?r.json():null).then(d=>{
    if(!d) return; FELIX = d; felixSettleQueued(); renderFelix(); }).catch(()=>{});
}
function felixSettleQueued(){
  const outs = (FELIX && FELIX.queued_outcomes) || {}, live = new Set(((FELIX && FELIX.items)||[]).map(i=>i.ref));
  Object.entries(FELIX_STATE).forEach(([ref, st])=>{
    if(st.phase!=='queued') return;
    const o = outs[ref], oat = o && Date.parse(o.ts||'');
    if(o && oat && oat >= (st.at||0) - 5000 && o.out){
      if(/no such proposal/i.test(o.out) && live.has(ref)) return;
      st.phase = 'done'; st.at = oat; delete FELIX_EDITS[ref]; st.msg = felixOutcome(st.action, o.out, oat);
    } else if(!live.has(ref) && FELIX && FELIX.items){
      st.phase = 'done'; st.at = Date.now(); delete FELIX_EDITS[ref]; st.msg = (st.action==='reject'?'Rejected':'Handled by Felix') + ` (${felixHM(st.at)})`;
    }
  });
}
setInterval(()=>{ if(Object.values(FELIX_STATE).some(s=>s.phase==='queued')) loadFelix(true); }, 20000);
setInterval(()=>{
  if(!FELIX || document.hidden || Object.values(FELIX_STATE).some(s=>s.phase==='busy')) return;
  const a = document.activeElement;
  if(a && (a.tagName==='TEXTAREA' || a.tagName==='INPUT')) return;
  loadFelix(true);
}, 60000);
document.addEventListener('visibilitychange', ()=>{ if(!document.hidden && FELIX) loadFelix(true); });
function felixAgo(iso){
  if(!iso) return '';
  const h = (Date.now()-new Date(iso).getTime())/3.6e6;
  if(h<1) return Math.max(1,Math.round(h*60))+' min ago';
  if(h<36) return Math.round(h)+' h ago';
  return Math.round(h/24)+' days ago';
}
function felixWhen(iso){
  if(!iso) return ''; const d=new Date(iso);
  return d.toLocaleDateString('en-GB',{weekday:'short',day:'numeric',month:'short'})+' '+d.toTimeString().slice(0,5);
}
function felixStale(it){ return (it.context||[]).some(m=>it.created && m.at > it.created); }
function felixText(s){ return esc(s).replace(/\n/g,'<br>'); }
function felixOrder(o){
  const known = Object.entries(o.known||{}).filter(([k])=>!['quantity'].includes(k) || !o.known.nodes);
  const lab = {sku:'Class',nodes:'Nodes',quantity:'GPUs',term_months:'Term (mo)',availability:'RFS',price:'Price',price_range:'Price range',
    region:'Region',interconnect:'Interconnect',payment_terms:'Payment',end_user:'End user',ownership:'Ownership',hw_status:'Hardware'};
  return `<div class="fx-order">
    <div class="fx-order-h"><span class="fx-side fx-${o.side==='Bid'?'bid':'offer'}">${o.side==='Bid'?'Demand':'Supply'}</span>
      <a href="#" data-edit="orders:${esc(o.id)}">${esc(o.id)}</a> · ${esc(o.status||'')}</div>
    <div class="fx-kv">${known.map(([k,v])=>`<span><b>${esc(lab[k]||k)}</b> ${esc(String(v).slice(0,80))}</span>`).join('')}</div>
    ${(o.missing||[]).length?`<div class="fx-miss">Missing: ${o.missing.map(esc).join(', ')}</div>`:'<div class="fx-ok">Every necessary item is in</div>'}
  </div>`;
}
function felixContext(it){
  const msgs = it.context||[];
  if(it.context_error) return `<div class="fx-empty">Could not read Slack: ${esc(it.context_error)}</div>`;
  if(!msgs.length) return '<div class="fx-empty">No messages read yet</div>';
  return msgs.map(m=>`<div class="fx-msg ${m.who==='Felix'?'fx-felix':m.who==='Owner'?'fx-owner':''}">
      <div class="fx-msg-h"><b>${esc(m.who)}</b> <a href="${esc(m.link)}" target="_blank" rel="noopener">${esc(felixWhen(m.at))}</a>${m.where==='channel'?' · in channel':''}</div>
      <div class="fx-msg-t">${felixText(m.text)}</div></div>`).join('');
}
function felixCard(it){
  const fs = FELIX_STATE[it.ref];
  const busy = FELIX_BUSY[it.ref] || (fs && fs.phase==='busy' ? 'busy' : '');
  const links = [it.thread?`<a href="${esc(it.thread)}" target="_blank" rel="noopener">Slack thread</a>`:'',
                 it.card?`<a href="${esc(it.card)}" target="_blank" rel="noopener">card in #order-book</a>`:''].filter(Boolean).join(' · ');
  const head = `<div class="fx-head">
      <div><span class="fx-ref">${esc(it.ref)}</span> <b class="fx-co">${esc(it.company)}</b>
        <span class="fx-kind fx-k-${esc(it.kind)}">${esc(it.kind_label)}</span>
        ${(it.asks||[]).map(a=>`<span class="chip">${esc(a)}</span>`).join(' ')}</div>
      <div class="fx-meta">#${esc(it.channel||'')} · to ${esc(it.to||'?')} · proposed ${esc(felixAgo(it.created))}${links?' · '+links:''}
        ${it.channel && it.kind!=='round' ? `· <button class="btn btn-sm fx-mute" data-fxmute="${esc(it.channel)}" ${FELIX_MUTING[it.channel]?'disabled':''}>${
          FELIX_MUTING[it.channel] ? esc(FELIX_MUTING[it.channel]) : 'Stop monitoring #'+esc(it.channel)}</button>` : ''}</div>
    </div>`;
  if(it.kind==='round'){
    return `<div class="fx-card" data-fx="${esc(it.ref)}">${head}
      <div class="fx-round">${(it.round||[]).map(r=>`<div class="fx-round-i"><b>${r.k}. ${esc(r.company)}</b> · #${esc(r.channel)} · ${esc((r.orders||[]).join(', '))}
        <div class="fx-draft-ro">${felixText(r.text)}</div></div>`).join('')}</div>
      ${fs?felixStatus(it, fs):`<div class="fx-acts"><button class="btn btn-primary" data-fxact="approve" ${busy?'disabled':''}>Send all ${(it.round||[]).length}</button>
        <button class="btn" data-fxact="reject" ${busy?'disabled':''}>Skip this round</button>
        <span class="fx-note">To send only some, answer the card in Slack: <code>approve 1 3</code></span></div>`}</div>`;
  }
  const close = it.kind==='close', side = it.kind==='side';
  const after = (it.context||[]).filter(m=>it.created && m.at > it.created);
  const party = after.filter(m=>!m.mine), own = after.filter(m=>m.who==='Owner');
  const warn = party.length ? `<div class="fx-warn">${esc(party[party.length-1].who)} wrote ${party.length>1?party.length+' messages':'again'} after Felix drafted this (${esc(felixWhen(party[party.length-1].at))}). Check the draft still fits.</div>`
             : own.length ? `<div class="fx-warn">You wrote in the channel after Felix drafted this. Check the draft still fits.</div>` : '';
  const f = it.finding||{};
  const draftVal = fs && fs.plain!=null ? fs.plain : (FELIX_EDITS[it.ref]!=null ? FELIX_EDITS[it.ref] : (it.draft_plain||''));
  const edited = draftVal.trim()!==(it.draft_plain||'').trim();
  return `<div class="fx-card${warn?' fx-stale':''}${fs?' fx-busy':''}" data-fx="${esc(it.ref)}">${head}${warn}
    <div class="fx-grid">
      <div class="fx-col">
        <div class="fx-col-h">Order</div>${(it.orders||[]).map(felixOrder).join('')}
        ${it.read?`<div class="fx-read">${esc(it.read.replace(/^read:\s*/,'Felix read: '))}</div>`:''}
      </div>
      <div class="fx-col fx-ctx"><div class="fx-col-h">Latest in Slack</div>${felixContext(it)}</div>
      <div class="fx-col">
        ${fs?felixStatus(it, fs):side?`<div class="fx-col-h">Felix did not ask: which side are they on?</div>
          <div class="fx-finding">${esc(f.why||f.reason||'')}${f.quote?`<br>${f.who?`<b>${esc(f.who)}</b>${f.date?' on '+esc(f.date):''}: `:''}“${esc(f.quote)}”`:''}
          ${f.link?` <a href="${esc(f.link)}" target="_blank" rel="noopener">message</a>`:''}</div>
          <div class="fx-acts"><button class="btn btn-primary" data-fxact="approve" ${busy?'disabled':''}>Felix stays out, it's mine</button>
            <button class="btn" data-fxact="reject" ${busy?'disabled':''}>Booking is right, ask as booked</button></div>`
        :close?`<div class="fx-col-h">Felix thinks it is over</div>
          <div class="fx-finding">${f.who?`<b>${esc(f.who)}</b>${f.date?' on '+esc(f.date):''}: `:''}“${esc(f.quote||f.reason||'')}”
          ${f.link?` <a href="${esc(f.link)}" target="_blank" rel="noopener">message</a>`:''}</div>
          <div class="fx-acts"><button class="btn btn-primary" data-fxact="approve" ${busy?'disabled':''}>Close the order</button>
            <button class="btn" data-fxact="reject" ${busy?'disabled':''}>It's live, keep asking</button></div>`
        :`<div class="fx-col-h">Felix would send</div>
          <textarea class="fx-draft" rows="7" data-orig="${esc(it.draft_plain||'')}">${esc(draftVal)}</textarea>
          <div class="fx-acts"><button class="btn btn-primary" data-fxact="send" ${busy?'disabled':''}>${edited?'Send edited':'Send'}</button>
            <button class="btn" data-fxact="reject" ${busy?'disabled':''}>Reject</button>
            <span class="fx-edited" ${edited?'':'hidden'}>edited, sends your text</span></div>`}
      </div>
    </div></div>`;
}
/* Jobs: every @Felix, "Send to Felix" and channel he was added to (scripts/felix_jobs.py). POST /api/felix/job. */
var FELIX_JOB_BUSY = {}, FELIX_JOB_ERR = {};
function felixJobText(s){                                   // Slack links in Felix's own lines become plain text
  return felixText(String(s||'').replace(/<(https?:[^|>]+)\|([^>]+)>/g,'$2'));
}
function felixJobStep(j, a){
  const ref = j.ref+'.'+a.k, busy = FELIX_JOB_BUSY[ref], err = FELIX_JOB_ERR[ref] || a.note;
  if(a.status==='sending' || busy) return `<div class="fx-status-h" style="margin:8px 0"><span class="fx-spin"></span>${esc(busy||'Sending…')}</div>`;
  if(a.status!=='open') return '';
  const e = err ? `<div class="fx-err" style="font-size:12.5px;margin-top:6px">${esc(err)}</div>` : '';
  if(a.type==='reply'){
    const val = FELIX_EDITS[ref]!=null ? FELIX_EDITS[ref] : (a.text||''), ed = val.trim()!==(a.text||'').trim();
    return `<div class="fx-card" data-fx="${esc(ref)}" style="border:0;padding:0;margin:8px 0 0"><div class="fx-col-h">Felix would answer in #${esc(j.channel)}</div>
      ${a.blocked?`<div class="fx-note">His draft was dropped: ${esc(a.blocked)}. Write your own.</div>`:''}
      <textarea class="fx-draft" rows="4" data-orig="${esc(a.text||'')}">${esc(val)}</textarea>
      <div class="fx-acts"><button class="btn btn-primary btn-sm" data-fxact="send" data-fxjob="${esc(ref)}">${ed?'Send edited':'Send'}</button>
        <button class="btn btn-sm" data-fxjob="${esc(ref)}" data-fxjobact="reject">Reject</button>
        <span class="fx-edited" ${ed?'':'hidden'}>edited, sends your text</span></div>${e}</div>`;
  }
  if(a.type==='rename_channel') return `<div style="margin-top:8px"><div class="fx-finding" style="background:var(--surface2)">Rename ${esc(a.text)}</div>
      <div class="fx-acts"><button class="btn btn-primary btn-sm" data-fxjob="${esc(ref)}" data-fxjobact="approve">Rename</button>
        <button class="btn btn-sm" data-fxjob="${esc(ref)}" data-fxjobact="reject">No</button></div>${e}</div>`;
  return `<div style="margin-top:8px;display:flex;gap:10px;align-items:center"><div style="flex:1">${felixJobText(a.text)}</div>
      <button class="btn btn-sm" data-fxjob="${esc(ref)}" data-fxjobact="approve">Done</button></div>${e}`;
}
function felixJob(j){
  const from = {mention:j.by==='own'?'You wrote @Felix':'A partner wrote @Felix', shortcut:'You sent him a message', added:j.by==='own'?'You added him':'He was added'}[j.kind]||'';
  const when = new Date((j.created||0)*1000).toISOString();
  const state = {new:'waiting to start', working:'working on it', needs_you:'needs you', done:'done', error:'problem'}[j.status]||j.status;
  if(!j.open) return `<div class="fx-done-li"><span class="fx-ok">✓</span> <b>${esc(j.ref)}</b> #${esc(j.channel||'')} · ${felixJobText(j.summary)}
      ${(j.results||[]).map(r=>`<div>${felixJobText(r)}</div>`).join('')} <a href="${esc(j.link)}" target="_blank" rel="noopener">Slack</a>
      <button class="btn btn-sm" data-fxjob="${esc(j.ref)}" data-fxjobact="retry">Look again</button></div>`;
  if(!j.ref) return `<div class="fx-li fx-err">${esc(j.summary)}</div>`;
  return `<div class="fx-card${j.late?' fx-stale':''}" data-fxjobcard="${esc(j.ref)}">
    <div class="fx-head"><div><span class="fx-ref">${esc(j.ref)}</span> <b class="fx-co">${esc(j.company||'#'+(j.channel||''))}</b>
      <span class="fx-kind${j.status==='needs_you'?' fx-k-nudge':''}">${esc(state)}</span></div>
      <div class="fx-meta">#${esc(j.channel||'')} · ${esc(from)} ${esc(felixAgo(when))}${j.late?' · <b>open for more than 2 hours</b>':''} · <a href="${esc(j.link)}" target="_blank" rel="noopener">Slack</a>
        · <button class="btn btn-sm" data-fxjob="${esc(j.ref)}" data-fxjobact="retry" ${j.status==='working'?'disabled':''}>Try again</button>
        <button class="btn btn-sm" data-fxjob="${esc(j.ref)}" data-fxjobact="done">Close</button></div></div>
    ${FELIX_JOB_BUSY[j.ref]?`<div class="fx-note">${esc(FELIX_JOB_BUSY[j.ref])}</div>`:''}${j.error?`<div class="fx-warn">${esc(j.error)}</div>`:''}
    <div class="fx-grid" style="grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr))">
      <div class="fx-col fx-ctx"><div class="fx-col-h">In Slack</div>${(j.context||[]).length?j.context.map(m=>`<div class="fx-msg ${m.role==='FELIX'?'fx-felix':m.role==='OWNER'?'fx-owner':''}">
        <div class="fx-msg-h"><b>${esc(m.who)}</b> <a href="${esc(m.link)}" target="_blank" rel="noopener">${esc(felixWhen(new Date(m.ts*1000).toISOString()))}</a></div>
        <div class="fx-msg-t">${felixText(m.text)}</div></div>`).join(''):`<div class="fx-msg">${felixText(j.said||String(j.text||'').replace(/<[^>]*>/g,''))}</div>`}</div>
      <div class="fx-col"><div class="fx-col-h">What Felix did</div><div>${felixJobText(j.summary)||'Not read yet.'}</div>
        ${(j.results||[]).length?`<ul style="margin:6px 0 0;padding-left:18px">${j.results.map(r=>`<li>${felixJobText(r)}</li>`).join('')}</ul>`:''}
        ${(j.actions||[]).map(a=>felixJobStep(j,a)).join('')}</div>
    </div></div>`;
}
function felixJobAct(ref, action, text){
  if(FELIX_JOB_BUSY[ref]) return;
  FELIX_JOB_BUSY[ref] = action==='retry'?'Handing it back to Felix…':action==='approve'||action==='edit'?'On it…':'Closing…';
  delete FELIX_JOB_ERR[ref]; renderFelix();
  fetch('/api/felix/job',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({ref, action, text:text||''})})
    .then(r=>r.json().catch(()=>({ok:false,error:'HTTP '+r.status})))
    .then(d=>{ delete FELIX_JOB_BUSY[ref];
      if(d.jobs) FELIX.jobs = d.jobs;
      const msg = String(d.message||d.error||'failed').replace(/^J[\d.]+: /,'');
      if(d.ok){ delete FELIX_EDITS[ref]; toast(msg); } else { FELIX_JOB_ERR[ref] = msg; toast('Felix: '+msg, 'err'); }
      renderFelix(); })
    .catch(e=>{ delete FELIX_JOB_BUSY[ref]; FELIX_JOB_ERR[ref] = 'No connection, check Slack before you send again'; renderFelix(); });
}
document.addEventListener('click', e=>{
  const b = e.target.closest && e.target.closest('[data-fxjob]'); if(!b) return;
  const ref = b.dataset.fxjob;
  if(b.dataset.fxact==='send'){
    const ta = b.closest('.fx-card').querySelector('.fx-draft'), txt = ta.value.trim();
    if(!txt){ toast('The message is empty', 'err'); return; }
    felixJobAct(ref, txt===ta.dataset.orig.trim()?'approve':'edit', txt); return;
  }
  felixJobAct(ref, b.dataset.fxjobact);
});
function renderFelix(){
  const el = document.getElementById('pane-felix'); if(!el) return;
  const foc = document.activeElement && document.activeElement.closest && document.activeElement.closest('.fx-draft');
  const focRef = foc && foc.closest('.fx-card') && foc.closest('.fx-card').dataset.fx, focPos = foc ? [foc.selectionStart, foc.selectionEnd] : null;
  const d = FELIX;
  const cnt = document.getElementById('c-felix'); if(cnt) { const n = ((d&&d.items)||[]).length + ((d&&d.jobs)||[]).filter(j=>j.status==='needs_you').length; cnt.textContent = n||''; }
  if(!d){ el.innerHTML = '<div class="empty">Loading Felix…</div>'; if(!FELIX_LOADING){ FELIX_LOADING = true; loadFelix(true); } return; }
  const items = (d.items||[]), jobs = (d.jobs||[]), openJobs = jobs.filter(j=>j.open), doneJobs = jobs.filter(j=>!j.open);
  const kinds = [['all','All'],['ask','Asks'],['nudge','Reminders'],['close','Is it over?'],['side','Which side?'],['round','Rounds'],['alive','Still live?']]
    .filter(([k])=>k==='all'||items.some(i=>i.kind===k));
  if(items.some(felixStale)) kinds.splice(1,0,['stale','Written since draft']);
  const match = i => FELIX_FILTER==='all' || (FELIX_FILTER==='stale' ? felixStale(i) : i.kind===FELIX_FILTER);
  const shown = items.filter(match);
  el.innerHTML = `<div class="fx-wrap">
    <div class="fx-top"><div><h2 class="fx-h">Felix</h2>
      <div class="fx-sub">Felix is ${d.enabled===false?'<b>off</b>':'on'} · auto: ${(d.auto||[]).length?esc(d.auto.join(', ')):'no channel'} ·
        <b>${items.length}</b> waiting for you · ${(d.needs||[]).length} need you · ${(d.running||[]).length} running · Slack read ${esc(felixAgo(d.built))}</div></div>
      <button class="btn btn-sm" id="fxRefresh">Refresh</button></div>
    ${openJobs.length?`<h3 class="fx-h3" style="margin-top:8px">You or a partner asked Felix (${openJobs.length})</h3>${openJobs.map(felixJob).join('')}
      <h3 class="fx-h3">Messages Felix wants to send (${items.length})</h3>`:''}
    <div class="fx-filters">${kinds.map(([k,l])=>`<button class="btn btn-sm ${FELIX_FILTER===k?'btn-primary':''}" data-fxfilter="${k}">${l} ${k==='all'?items.length:k==='stale'?items.filter(felixStale).length:items.filter(i=>i.kind===k).length}</button>`).join(' ')}</div>
    ${shown.length?shown.map(felixCard).join(''):'<div class="empty">Nothing waiting for you.</div>'}
    ${(()=>{ const done = Object.entries(FELIX_STATE).filter(([,x])=>x.phase==='done').sort((a,b)=>b[1].at-a[1].at);
      return done.length?`<h3 class="fx-h3">Done just now (${done.length})</h3><div class="fx-list">${done.map(([r,x])=>`<div class="fx-done-li"><span class="fx-ok">✓</span> <b>${esc(r)}</b> ${esc(x.company||'')} · ${esc(x.msg||'')}</div>`).join('')}</div>`:''; })()}
    ${doneJobs.length?`<h3 class="fx-h3">Asked and done, last 2 days (${doneJobs.length})</h3><div class="fx-list">${doneJobs.map(felixJob).join('')}</div>`:''}
    <h3 class="fx-h3">Needs you, not Felix (${(d.needs||[]).length})</h3>
    ${(d.needs||[]).length?`<div class="fx-list">${d.needs.map(n=>`<div class="fx-li"><b>${esc(n.company||'')}</b> ${n.channel?'· #'+esc(n.channel):''}
        · ${esc(n.why||n.text.replace(/\*/g,'').replace(/<[^|>]+\|([^>]+)>/g,'$1').slice(0,300))} ${n.thread?`<a href="${esc(n.thread)}" target="_blank" rel="noopener">thread</a>`:''}</div>`).join('')}</div>`:'<div class="empty">Nothing.</div>'}
    ${(d.muted||[]).length?`<h3 class="fx-h3">Muted channels (${d.muted.length})</h3><div class="fx-list">${d.muted.map(m=>`<div class="fx-li">
        <b>#${esc(m.channel)}</b> · Felix does not follow it since ${esc(felixWhen(new Date((m.at||0)*1000).toISOString()))} · ${esc(m.why||'')}
        <button class="btn btn-sm" data-fxunmute="${esc(m.channel)}" ${FELIX_MUTING[m.channel]?'disabled':''}>${FELIX_MUTING[m.channel]?esc(FELIX_MUTING[m.channel]):'Unmute'}</button></div>`).join('')}</div>`:''}
    <h3 class="fx-h3">Waiting for a reply (${(d.running||[]).length})</h3>
    ${(d.running||[]).length?`<div class="fx-list">${d.running.map(r=>`<div class="fx-li"><b>${esc(r.company)}</b> · ${esc((r.orders||[]).map(o=>o.role+' · '+o.summary).join('; '))}
        · #${esc(r.channel)} · asked ${esc(felixWhen(r.last_out))} · ${esc(r.next||'')} ${r.thread?`<a href="${esc(r.thread)}" target="_blank" rel="noopener">thread</a>`:''}</div>`).join('')}</div>`:'<div class="empty">Nothing.</div>'}
  </div>`;
  el.querySelectorAll('.fx-ctx').forEach(c=>{ c.scrollTop = c.scrollHeight; });   // newest message in view
  if(focRef){ const ta = el.querySelector(`.fx-card[data-fx="${focRef}"] .fx-draft`); if(ta){ ta.focus(); try{ ta.setSelectionRange(focPos[0], focPos[1]); }catch(e){} } }
}
function felixDecide(ref, action, text, why, plain){
  const it = ((FELIX&&FELIX.items)||[]).find(i=>i.ref===ref) || {};
  if(FELIX_STATE[ref] && FELIX_STATE[ref].phase==='busy') return;            // never twice
  FELIX_STATE[ref] = {phase:'busy', action, text:text||'', plain, why:why||'', company:it.company, channel:it.channel, kind:it.kind_label};
  renderFelix();
  const fail = msg => { FELIX_STATE[ref] = Object.assign(FELIX_STATE[ref], {phase:'error', msg, at:Date.now()}); renderFelix(); };
  fetch('/api/felix/decide',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({ref, action, text:text||'', why:why||''})})
    .then(r=>r.json().catch(()=>({ok:false,error:'HTTP '+r.status})))
    .then(d=>{
      const st = FELIX_STATE[ref];
      if(d.ok && d.done){
        st.phase = 'done'; st.at = Date.now(); delete FELIX_EDITS[ref]; st.msg = felixOutcome(action, d.message, st.at);
        FELIX.items = (FELIX.items||[]).filter(i=>i.ref!==ref);
        toast(st.msg);
      } else if(d.ok && (d.queued || /keep trying/i.test(d.message||''))){ st.phase = 'queued'; st.msg = d.message; st.at = Date.now(); }
      else return fail(d.message||d.error||'failed');
      renderFelix();
    }).catch(e=>fail('Felix: '+e));
}
document.addEventListener('input', e=>{
  const ta = e.target.closest && e.target.closest('.fx-draft'); if(!ta) return;
  const card = ta.closest('.fx-card'); const changed = ta.value.trim()!==ta.dataset.orig.trim();
  if(changed) FELIX_EDITS[card.dataset.fx] = ta.value; else delete FELIX_EDITS[card.dataset.fx];
  card.querySelector('.fx-edited').hidden = !changed;
  card.querySelector('[data-fxact="send"]').textContent = changed?'Send edited':'Send';
});
function felixMute(channel, unmute){
  if(FELIX_MUTING[channel]) return;
  FELIX_MUTING[channel] = unmute ? 'Unmuting…' : 'Stopping…'; renderFelix();
  fetch('/api/felix/mute',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({channel, unmute:!!unmute, why: unmute ? '' : 'From the Felix page: stop monitoring #'+channel})})
    .then(r=>r.json().catch(()=>({ok:false,error:'HTTP '+r.status})))
    .then(d=>{
      delete FELIX_MUTING[channel];
      if(!d.ok){ toast('Felix: '+(d.error||'failed'), 'err'); renderFelix(); return; }
      toast(d.message||'done');
      if(!unmute){                                     // every card from that channel goes at once
        FELIX.items = (FELIX.items||[]).filter(i=>i.channel!==channel);
        FELIX.running = (FELIX.running||[]).filter(r=>r.channel!==channel);
        FELIX.needs = (FELIX.needs||[]).filter(n=>n.channel!==channel);
        FELIX.muted = (FELIX.muted||[]).filter(m=>m.channel!==channel).concat([{channel, at:Date.now()/1000, why:'From the Felix page'}]);
      } else FELIX.muted = (FELIX.muted||[]).filter(m=>m.channel!==channel);
      renderFelix(); loadFelix(true);
    }).catch(e=>{ delete FELIX_MUTING[channel]; toast('Felix: '+e, 'err'); renderFelix(); });
}
document.addEventListener('click', e=>{
  if(e.target.closest('#fxRefresh')){ loadFelix(true); return; }
  const mu = e.target.closest('[data-fxmute]');
  if(mu){ const ch = mu.dataset.fxmute;
    if(confirm('Stop Felix monitoring #'+ch+'?\n\nNo more drafts, reminders, confirmation rounds or cards from that channel, and everything waiting from it is withdrawn. You can unmute it at the bottom of this page.')) felixMute(ch, false);
    return; }
  const um = e.target.closest('[data-fxunmute]'); if(um){ felixMute(um.dataset.fxunmute, true); return; }
  const fl = e.target.closest('[data-fxfilter]'); if(fl){ FELIX_FILTER = fl.dataset.fxfilter; renderFelix(); return; }
  const b = e.target.closest('[data-fxact]'); if(!b || b.dataset.fxjob) return;
  const card = b.closest('.fx-card'); const ref = card.dataset.fx;
  const it = (FELIX.items||[]).find(i=>i.ref===ref); if(!it) return;
  const act = b.dataset.fxact;
  const fs = FELIX_STATE[ref];
  if(act==='retry' && fs){ felixDecide(ref, fs.action, fs.text, fs.why, fs.plain); return; }
  if(act==='back'){ const keep = fs && fs.plain; delete FELIX_STATE[ref]; renderFelix();
    if(keep!=null){ const ta = document.querySelector(`.fx-card[data-fx="${ref}"] .fx-draft`); if(ta){ ta.value = keep; ta.dispatchEvent(new Event('input',{bubbles:true})); } }
    return; }
  if(fs && fs.phase==='busy') return;
  if(act==='reject'){
    const why = (it.kind==='close'||it.kind==='side') ? '' : prompt('Reject '+ref+' ('+it.company+'). Why? (optional, Felix leaves it alone for 7 days)', '');
    if(why===null) return;
    felixDecide(ref, 'reject', '', why); return;
  }
  if(act==='approve'){ felixDecide(ref, 'approve'); return; }
  const ta = card.querySelector('.fx-draft'); let txt = ta.value.trim();
  if(!txt){ toast('The message is empty', 'err'); return; }
  const plain = txt;
  if(txt===ta.dataset.orig.trim()){ felixDecide(ref, 'approve', '', '', plain); return; }
  Object.entries(it.mentions||{}).forEach(([plain, tok])=>{ txt = txt.split(plain).join(tok); });
  felixDecide(ref, 'edit', txt, '', plain);
});

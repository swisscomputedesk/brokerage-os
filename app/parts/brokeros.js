var HOST_LBL = (window.BROKER && window.BROKER.host_label) || 'Host';
/* ============================================================
   Brokerage OS · partner-broker features (appended to app.js by build_app.py)
   - The Counter: the shared OTC desk. One order book with the host desk's book and the bids and offers members
     sync from their own Deal Desk, matched. Never call it an exchange in anything a member sees.
   - Pricing:  reference prices, term ladder, quote template
   - CRM import (CSV from HubSpot / Pipedrive / Salesforce / Sheets / LinkedIn)
   - brokerBoot(): broker-mode shell (tabs, header, labels); no-op on the host desk's desk
   Server: /api/floor, /api/floor/order (aliases /api/exchange…), /api/pricing (serve.py for the host desk,
   serve/broker_portal.py for the Counter). A member runs their Deal Desk themselves; only the synced
   fields of an order leave it: the end party becomes a salted fingerprint, notes and the exact
   location stay in DATA.floor_private in the member's desk. Only var + function declarations here:
   app.js calls brokerBoot() before this part has run its initialisers.
   ============================================================ */

function brokerBoot(){
  if(!BROKER){
    // the host desk's own desk: Pricing sits with the archived tabs, the Counter tab is hidden (/counter still opens it)
    var ct = document.querySelector('#tabs .tab[data-pane="counter"]');
    if(ct){ ct.style.display = 'none'; ct.classList.remove('tab'); }
    return;
  }
  document.title = BROKER.company + ' · Deal Desk';
  document.documentElement.classList.add('broker-mode');
  // a member syncs orders to the Counter one by one (excShare); the host's Public boxes do not apply here
  if(typeof FORMS!=='undefined' && FORMS.orders) FORMS.orders = FORMS.orders.filter(function(f){ return f[0]!=='public' && f[0]!=='public_price'; });
  // tabs: keep the broker set, un-archive Market and Pricing, drop the host desk-only ones
  var keep = {counter:1, felix: BROKER.felix ? 1 : 0, book:1, deals:1, crmgrp:1, tasks:1, economics:1, pricing:1, market:1, archive:1};
  document.querySelectorAll('#tabs .tab[data-pane]').forEach(function(t){
    var p = t.dataset.pane;
    if(!keep[p]){ t.style.display = 'none'; t.classList.remove('tab'); return; }
    t.classList.remove('tab-archived');
  });
  // a broker's desk only routes to its own panes (a typed /site URL falls back to the Counter)
  var allowed = ['counter','pricing','tasks','felix','book','deals','crmoverview','supplier','customer','brokers','crm','economics','market','archive'];
  PANES.splice(0, PANES.length); allowed.forEach(function(p){ PANES.push(p); });
  var tog = document.getElementById('tabArchivedToggle'); if(tog) tog.style.display = 'none';
  ['deskaas','finance','linkedin'].forEach(function(p){
    var t = document.querySelector('#crmGroupBar .tab[data-pane="'+p+'"]'); if(t) t.remove(); });
  // order: Counter · Order Book · Deals · CRM · Tasks · Economics · Pricing · Market · Archive
  var bar = document.getElementById('tabs');
  ['counter','felix','book','deals','crmgrp','tasks','economics','pricing','market','archive'].forEach(function(p){
    var t = bar.querySelector('.tab[data-pane="'+p+'"]'); if(t) bar.appendChild(t); });
  var lab = {economics:'Commission', market:'Price indices'};
  Object.keys(lab).forEach(function(p){ var l = bar.querySelector('.tab[data-pane="'+p+'"] .tab-label'); if(l) l.textContent = lab[p]; });
  var ed = document.getElementById('btnTabEdit'); if(ed) ed.style.display = 'none';
  // header: company + team + sign out
  var hr = document.querySelector('.header-right');
  if(hr){
    var who = document.createElement('div');
    who.className = 'bos-who';
    who.innerHTML = '<span class="bos-co">'+esc(BROKER.company)+'</span>'
      + '<span class="bos-local" title="Your desk runs on your side. Only the bids and offers you sync to the Counter leave it.">'+(LOCAL_ONLY?'In this browser':'On your machine')+'</span>'
      + (LOCAL_ONLY?'<button class="btn btn-sm" id="bosBackup" title="Download or restore a copy of your desk">Backup</button>':'')
      + '<button class="btn btn-sm" id="bosImport" title="Import contacts from another CRM (CSV). The file is read on your side and stays in your desk.">⇪ Import CRM</button>'
      + '<button class="btn btn-sm" id="bosTour" title="Guided tour">Tour</button>'
      + '<a class="btn btn-sm" href="https://www.swisscomputedesk.ch/bos" target="_blank" rel="noopener">Docs</a>'
      + (BROKER.counter_url?'<a class="btn btn-sm" href="'+esc(BROKER.counter_url)+'/b/account" target="_blank" rel="noopener">Counter account</a>':'');
    hr.insertBefore(who, hr.firstChild);
    who.querySelector('#bosImport').onclick = function(){ openCrmImport(); };
    who.querySelector('#bosTour').onclick = function(){ startTour(); };
    var bk = who.querySelector('#bosBackup'); if(bk) bk.onclick = openBackup;
  }
  bosTourAuto();
  // The New-button map knows nothing about the new panes
  var nb = document.getElementById('btnNew');
  if(nb) nb.onclick = function(){
    var a = (document.querySelector('.tab.active')||{dataset:{}}).dataset.pane;
    if(a==='counter') return openCounterForm(null, 'Bid');
    var target = ({book:'orders',deals:'deals',contacts:'contacts',brokers:'brokers',crm:'contacts',supplier:'contacts',customer:'contacts',crmoverview:'contacts'})[a]||'orders';
    openForm(target);
  };
}

// Economics was written for the host desk; in a broker's desk the commission is the broker's own.
function brokerEconomics(){
  var pane = document.getElementById('pane-economics'); if(!pane) return;
  ['eco-share','eco-import'].forEach(function(id){ var b = document.getElementById(id); if(b) b.style.display='none'; });
  var walk = document.createTreeWalker(pane, NodeFilter.SHOW_TEXT, null);
  var n; while((n = walk.nextNode())){
    if(/SCD/.test(n.nodeValue)) n.nodeValue = n.nodeValue
      .replace(/Total SCD commission/g,'Total commission').replace(/SCD commission/g,'Your commission')
      .replace(/SCD invoices/g,'You invoice').replace(/SCD invoice/g,'Your invoice').replace(/SCD cash in/g,'Your cash in')
      .replace(/SCD paid/g,'You are paid').replace(/(reaches|to) SCD\b/g,'$1 you').replace(/SCD's/g,'Your').replace(/\bSCD\b/g,'you');
  }
}

/* ---------------- The Counter ---------------- */
var EXC = null;          // {orders, matches, asof}
var EXC_F = {chip:'', side:'', origin:'', sel:''};
function loadCounter(){
  fetch(BROKER ? '/api/floor' : '/api/exchange', {cache:'no-store'}).then(function(r){ return r.ok ? r.json() : null; })
    .then(function(d){ if(d && d.ok){ EXC = d; renderCounter(); } })
    .catch(function(){});
}
function excPrice(o){
  var lo = o.price_min, hi = o.price_max;
  if(lo && hi && Number(lo)!==Number(hi)) return '$'+Number(lo).toFixed(2)+'–'+Number(hi).toFixed(2);
  var p = o.price || lo || hi;
  return p ? '$'+Number(p).toFixed(2) : '<span class="muted">open</span>'; }
var EXC_CRIT = {commitment:'commitment', principal:'end party', nodes:'nodes', rfs:'RFS', price_range:'price range', specs:'tech specs', term:'term'};
function excGrade(o){
  if(o.firm) return '<span class="chip firm" title="Commitment, end party, nodes, RFS, price range, specs and term are on file">firm</span>';
  var miss = (o.missing||[]).map(function(k){ return EXC_CRIT[k]||k; });
  return '<span class="chip" title="Indicative until on file: '+esc(miss.join(', '))+'">indicative'+(miss.length?' · '+miss.length+' missing':'')+'</span>';
}
function excSize(o){
  var g = o.gpus ? Math.round(o.gpus).toLocaleString()+' GPUs' : '';
  var nd = o.nodes ? Math.round(o.nodes)+' nodes' : '';
  return [nd, g].filter(Boolean).join(' · ') || '<span class="muted">size open</span>';
}
function excById(id){ return (EXC.orders||[]).find(function(o){ return o.id===id; }); }
function excLabelChip(o){
  var cls = o.origin==='scd' ? 'scd' : o.mine ? 'mine' : 'brk';
  return '<span class="exc-who '+cls+'">'+esc(o.label||'')+'</span>';
}
function excParty(o){ return (!BROKER && o.origin==='broker') ? 'Counter member '+(o.alias||'') : (o.label||''); }
function excTile(o, hit){
  var term = o.term_months ? Math.round(o.term_months)+' mo' : 'term open';
  var meta = [esc(o.region||'region open'), term, o.start ? 'start '+esc(o.start) : '', o.confirmed ? 'confirmed '+esc(o.confirmed) : ''].filter(Boolean).join(' · ');
  var acts = '';
  if(o.origin==='broker' && (o.mine || !BROKER))
    acts = '<div class="exc-acts"><button class="btn btn-xs" data-excedit="'+esc(o.id)+'">Edit</button>'
         + '<button class="btn btn-xs" data-excdel="'+esc(o.id)+'">'+(BROKER?'Withdraw':'Remove')+'</button></div>';
  if(o.origin==='scd' && !BROKER)
    acts = '<div class="exc-acts"><button class="btn btn-xs" data-exchide="'+esc(o.src_id)+'">Unpublish</button></div>';
  var pv = o.mine ? excPrivate(o.id) : null;
  var notes = pv && (pv.principal || pv.notes)
    ? '<div class="exc-notes">'+(pv.principal?'End party: '+esc(pv.principal)+(pv.notes?' · ':''):'')+esc(pv.notes||'')+' <span class="muted">(only in your desk)</span></div>'
    : (o.notes ? '<div class="exc-notes">'+esc(o.notes)+'</div>' : '');
  var who = (!BROKER && o.origin==='broker' && o.posted_by) ? '<div class="exc-notes">'+esc(o.posted_by)+'</div>' : '';
  return '<div class="exc-tile'+(hit?' hit':'')+(EXC_F.sel===o.id?' sel':'')+'" data-excsel="'+esc(o.id)+'">'
    + '<div class="exc-top">'+excLabelChip(o)+'<span class="chip sku">'+esc(o.sku||o.chip)+'</span>'
    + excGrade(o)+(o.hot?'<span class="chip hot">hot</span>':'')
    + '<span class="exc-price">'+excPrice(o)+'<small>/GPU-hr</small></span></div>'
    + '<div class="exc-size">'+excSize(o)+(o.form_factor?' · '+esc(o.form_factor):'')+(o.interconnect?' · '+esc(o.interconnect):'')+'</div>'
    + '<div class="exc-meta">'+meta+(o.rfs_from?' · RFS '+esc(o.rfs_from)+(o.rfs_to?'–'+esc(o.rfs_to):''):'')+'</div>'
    + (o.specs?'<div class="exc-meta">'+esc(o.specs)+'</div>':'')
    + (o.mine&&o.origin==='broker'&&!o.firm?'<div class="exc-notes">To make it firm add: '+esc((o.missing||[]).map(function(k){return EXC_CRIT[k]||k;}).join(', '))+'</div>':'')
    + (!BROKER&&o.principal_fp?'<div class="exc-notes">end party on file · fp '+esc(o.principal_fp)+'</div>':'')
    + notes+who+acts+'</div>';
}
function renderCounter(){
  var pane = document.getElementById('pane-counter'); if(!pane) return;
  if(!EXC){ pane.innerHTML = '<div class="empty" style="padding:22px 2px">Loading the Counter…</div>'; loadCounter(); return; }
  var all = EXC.orders || [];
  var chips = Array.from(new Set(all.map(function(o){ return o.chip; }))).sort();
  var f = all.filter(function(o){
    return (!EXC_F.firm || o.firm) && (!EXC_F.chip || o.chip===EXC_F.chip) && (!EXC_F.origin || (EXC_F.origin==='mine'?o.mine&&o.origin!=='scd':o.origin===EXC_F.origin));
  });
  var matched = {};
  (EXC.matches||[]).forEach(function(m){ matched[m.bid]=(matched[m.bid]||[]).concat(m.offer); matched[m.offer]=(matched[m.offer]||[]).concat(m.bid); });
  var focus = EXC_F.sel ? (matched[EXC_F.sel]||[]) : null;
  var show = function(o){ return !focus || o.id===EXC_F.sel || focus.indexOf(o.id)>=0; };
  var bids = f.filter(function(o){ return o.side==='Bid' && show(o); })
    .sort(function(a,b){ return (a.chip>b.chip?1:a.chip<b.chip?-1:0) || (b.price||0)-(a.price||0); });
  var offers = f.filter(function(o){ return o.side==='Offer' && show(o); })
    .sort(function(a,b){ return (a.chip>b.chip?1:a.chip<b.chip?-1:0) || (a.price||1e9)-(b.price||1e9); });
  var n = function(pred){ return all.filter(pred).length; };
  var kpis = [
    [HOST_LBL+' offers', n(function(o){return o.origin==='scd'&&o.side==='Offer';})],
    [HOST_LBL+' bids', n(function(o){return o.origin==='scd'&&o.side==='Bid';})],
    [BROKER?'Other members':'Member orders', n(function(o){return o.origin==='broker'&&!o.mine;}) + (BROKER?0:n(function(o){return o.origin==='broker'&&o.mine;}))],
    BROKER ? ['Your orders', n(function(o){return o.origin==='broker'&&o.mine;})] : null,
    ['Matches', (EXC.matches||[]).length]].filter(Boolean);
  var mt = (EXC.matches||[]).filter(function(m){ return !EXC_F.chip || m.chip===EXC_F.chip; }).slice(0,60);
  var mrows = mt.map(function(m, i){
    var b = excById(m.bid), o = excById(m.offer); if(!b||!o) return '';
    var kind = {cross:'<span class="pill won">crosses</span>', near:'<span class="pill nego">within 12%</span>', open:'<span class="pill qual">price open</span>'}[m.kind];
    return '<tr><td>'+kind+(m.firm?' <span class="chip firm">firm × firm</span>':'')+'</td><td>'+esc(m.chip)+'</td>'
      + '<td>'+excLabelChip(b)+' '+excSize(b)+' · '+esc(b.region||'any')+' · '+excPrice(b)+'</td>'
      + '<td>'+excLabelChip(o)+' '+excSize(o)+' · '+esc(o.region||'any')+' · '+excPrice(o)+'</td>'
      + '<td class="n">'+(m.spread==null?'–':(m.spread>=0?'+':'')+'$'+Number(m.spread).toFixed(2))+'</td>'
      + '<td>'+(m.term_ok?'✓':'<span class="muted">check</span>')+'</td>'
      + '<td>'+(m.qty_fit==null?'–':Math.round(m.qty_fit*100)+'%')+'</td>'
      + '<td><button class="btn btn-xs" data-excdeal="'+i+'">'+(BROKER?'Open deal':'New deal')+'</button></td></tr>';
  }).join('');
  pane.innerHTML =
    '<div class="exc-head"><div><div class="exc-title">Counter</div><div class="exc-sub">'
    + (BROKER ? 'The shared order book. Our own bids and offers, synced live, next to what members sync from their desks. Members show up as an alias. Only what you sync leaves your desk, and the end party never does. An order is indicative until commitment, end party, nodes, RFS, price range, specs and term are on file.'
              : 'What members see: the Order Book entries you ticked Public whose status is Active (chip, size, region, term, no names; price only with Show price), plus every order members share, with company and alias. The demand side is the same set as the Demand tab in broker views and supplier sheets.')
    + '</div></div><div class="exc-btns">'
    + '<button class="btn btn-sm" data-excnew="Bid">+ Post bid</button><button class="btn btn-sm" data-excnew="Offer">+ Post offer</button>'
    + (BROKER?'<button class="btn btn-sm" id="excFromBook">Sync from my order book</button>':'')
    + '<button class="btn btn-sm" id="excReload">↻</button></div></div>'
    + '<div class="exc-kpis">'+kpis.map(function(k){ return '<div class="exc-kpi"><b>'+k[1]+'</b><span>'+k[0]+'</span></div>'; }).join('')+'</div>'
    + '<div class="filter exc-filter"><select id="excChip"><option value="">All chips</option>'
    + chips.map(function(c){ return '<option'+(c===EXC_F.chip?' selected':'')+'>'+esc(c)+'</option>'; }).join('')+'</select>'
    + '<select id="excOrigin"><option value="">Everyone</option><option value="scd"'+(EXC_F.origin==='scd'?' selected':'')+'>the host desk only</option>'
    + '<option value="broker"'+(EXC_F.origin==='broker'?' selected':'')+'>Brokers only</option>'
    + (BROKER?'<option value="mine"'+(EXC_F.origin==='mine'?' selected':'')+'>Mine</option>':'')+'</select>'
    + '<label class="exc-chk"><input type="checkbox" id="excFirm"'+(EXC_F.firm?' checked':'')+'> Firm only</label>'
    + (EXC_F.sel?'<button class="btn btn-sm" id="excClear">Show all (clear match focus)</button>':'<span class="muted" style="font-size:11.5px">Click a tile to see only what it matches.</span>')
    + '</div>'
    + '<div class="exc-cols"><div class="exc-col"><div class="exc-colh">Bids · demand <span>'+bids.length+'</span></div>'
    + (bids.map(function(o){ return excTile(o, !!matched[o.id]); }).join('') || '<div class="empty">No bids.</div>')
    + '</div><div class="exc-col"><div class="exc-colh">Offers · supply <span>'+offers.length+'</span></div>'
    + (offers.map(function(o){ return excTile(o, !!matched[o.id]); }).join('') || '<div class="empty">No offers.</div>')
    + '</div></div>'
    + '<div class="section-h" style="margin-top:26px">Matches</div>'
    + (mrows ? '<div class="table-wrap"><table><thead><tr><th>Fit</th><th>Chip</th><th>Bid</th><th>Offer</th><th class="n">Spread</th><th>Term</th><th>Size fit</th><th></th></tr></thead><tbody>'+mrows+'</tbody></table></div>'
             : '<div class="empty">No matches yet. Post your bids and offers and they are crossed against the whole book.</div>')
    + '<div class="exc-foot">As of '+esc((EXC.asof||'').replace('T',' ').slice(0,16))+' UTC · regions shown at region level only'
    + (BROKER?' · questions on a line from our book: reply to your desk contact':'')+'</div>';
  var q = function(id){ return document.getElementById(id); };
  q('excChip').onchange = function(e){ EXC_F.chip = e.target.value; renderCounter(); };
  q('excOrigin').onchange = function(e){ EXC_F.origin = e.target.value; renderCounter(); };
  q('excReload').onclick = loadCounter;
  q('excFirm').onchange = function(e){ EXC_F.firm = e.target.checked; renderCounter(); };
  if(q('excClear')) q('excClear').onclick = function(){ EXC_F.sel=''; renderCounter(); };
  if(q('excFromBook')) q('excFromBook').onclick = openPostFromBook;
  pane.querySelectorAll('[data-excnew]').forEach(function(b){ b.onclick = function(){ openCounterForm(null, b.dataset.excnew); }; });
  pane.querySelectorAll('[data-excsel]').forEach(function(t){ t.onclick = function(e){
    if(e.target.closest('button')) return; EXC_F.sel = EXC_F.sel===t.dataset.excsel ? '' : t.dataset.excsel; renderCounter(); }; });
  pane.querySelectorAll('[data-excedit]').forEach(function(b){ b.onclick = function(){ openCounterForm(excById(b.dataset.excedit)); }; });
  pane.querySelectorAll('[data-excdel]').forEach(function(b){ b.onclick = function(){
    if(!confirmInline(b)) return;
    excPost({id:b.dataset.excdel, delete:true}).then(function(ok){ if(ok){ if(DATA.floor_private && DATA.floor_private[b.dataset.excdel]){ delete DATA.floor_private[b.dataset.excdel]; persist(); } toast('Withdrawn from the Counter','ok'); loadCounter(); } }); }; });
  pane.querySelectorAll('[data-exchide]').forEach(function(b){ b.onclick = function(){
    // one switch only: unticking Public in the Order Book takes it off the Counter and the Demand tabs
    var o = (DATA.orders||[]).find(function(x){ return x.id===b.dataset.exchide; }); if(!o) return;
    var w = askWhy('Unpublish '+(o.company||o.id)+' from the Counter'); o._why = w || 'Unpublished from the Counter view (no reason given).';
    o.public = ''; pushRecord('orders', o); recordOp({type:'upsert', collection:'orders', row:o}); persist();
    toast('Unpublished. Tick Public in the Order Book to bring it back.','ok'); setTimeout(loadCounter, 1500); }; });
  pane.querySelectorAll('[data-excdeal]').forEach(function(b){ b.onclick = function(){
    var m = mt[+b.dataset.excdeal], bid = excById(m.bid), off = excById(m.offer);
    openForm('deals', null, {sku: bid.sku||off.sku, nodes: bid.nodes||off.nodes||'', quantity: bid.gpus||off.gpus||'',
      term_months: bid.term_months||off.term_months||'', region: bid.region||off.region||'',
      demand_price: bid.price||'', supply_price: off.price||'',
      // a member's company name never enters DealDesk (and so the host desk's database): alias only
      customer: bid.origin==='scd'?'the host desk (Counter)':bid.mine?'':excParty(bid), supplier: off.origin==='scd'?'the host desk (Counter)':off.mine?'':excParty(off),
      stage: 'Qualification', additional_info: 'From the Counter: '+m.bid+' × '+m.offer}); }; });
}
// two-click confirm without a browser dialog
function confirmInline(btn){
  if(btn.dataset.armed){ return true; }
  btn.dataset.armed='1'; var t=btn.textContent; btn.textContent='Sure?';
  setTimeout(function(){ if(btn.isConnected){ delete btn.dataset.armed; btn.textContent=t; } }, 3000);
  return false;
}
function excPost(body){
  return fetch(BROKER ? '/api/floor/order' : '/api/exchange/order',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
    .then(function(r){ return r.json(); }).then(function(d){ if(!d.ok){ toast(d.error||'Failed','err'); return false; } return d; })
    .catch(function(){ toast('Network error','err'); return false; });
}
var EXC_REGIONS = ['North America','Europe','APAC','Middle East','LatAm','Global'];
function openCounterForm(o, side){
  o = o || {side: side||'Bid', status:'Active', currency:'USD'};
  var pv0 = (o.id && excPrivate(o.id)) || {};
  if(pv0.region && o.id) o = Object.assign({}, o, {region: pv0.region});
  var F = function(k,l,v,type,extra){ return '<div class="fld'+(extra||'')+'"><label>'+l+'</label><input data-x="'+k+'" type="'+(type||'text')+'" value="'+esc(v==null?'':v)+'"'+(type==='number'?' step="any" min="0"':'')+'></div>'; };
  var S = function(k,l,opts,v){ return '<div class="fld"><label>'+l+'</label><select data-x="'+k+'">'+opts.map(function(x){ var val=Array.isArray(x)?x[0]:x, lab=Array.isArray(x)?x[1]:x;
    return '<option value="'+esc(val)+'"'+(String(val)===String(v==null?'':v)?' selected':'')+'>'+esc(lab)+'</option>'; }).join('')+'</select></div>'; };
  document.getElementById('modal').innerHTML = '<h2>'+(o.id?'Edit':'Post')+' '+(o.side==='Offer'?'offer':'bid')+' on the Counter</h2>'
    + '<div class="form-grid">'
    + S('side','Side',[['Bid','Bid · demand'],['Offer','Offer · supply']],o.side)
    + '<div class="fld"><label>Chip / SKU</label><input data-x="sku" list="excSkus" value="'+esc(o.sku||'')+'" placeholder="B300"><datalist id="excSkus">'+SKUS.map(function(s){return '<option>'+esc(s)+'</option>';}).join('')+'</datalist></div>'
    + F('nodes','Nodes',o.nodes,'number') + F('gpus','GPUs',o.gpus,'number')
    + '<div class="fld"><label>'+(BROKER?'Location (only the region is shared)':'Region')+'</label><input data-x="region" list="excRegs" value="'+esc(o.region||'')+'" placeholder="Europe"><datalist id="excRegs">'+EXC_REGIONS.map(function(s){return '<option>'+s+'</option>';}).join('')+'</datalist></div>'
    + S('term_months','Term',[['','open']].concat(TERMS.map(function(t){ return [t.v,t.l]; })),o.term_months?Math.round(o.term_months):'')
    + F('price_min','Price from $/GPU-hr',o.price_min||(o.price_max?'':o.price),'number') + F('price_max','Price to $/GPU-hr',o.price_max,'number')
    + F('rfs_from','RFS from (ready for service)',o.rfs_from||o.start,'text') + F('rfs_to','RFS latest',o.rfs_to,'text')
    + F('form_factor','Form factor',o.form_factor) + F('interconnect','Interconnect',o.interconnect)
    + '<div class="fld wide"><label>Tech spec range (CPU, RAM, storage, networking, cooling, tier…)</label><input data-x="specs" value="'+esc(o.specs||'')+'" placeholder="2x Xeon 8570, 2 TB RAM, 30 TB NVMe, 3.2 Tb/s IB, Tier III"></div>'
    + S('commitment','Commitment',(EXC.commitments||['']).map(function(c){ return [c, c||'none yet']; }),o.commitment)
    + '<div class="fld"><label>End party (stays in your desk)</label><input data-x="principal" value="'+esc(o.principal||(pv0.principal||''))+'" placeholder="Who the '+(o.side==='Offer'?'supplier':'buyer')+' is"></div>'
    + S('status','Status',['Active','Indicative'],o.status) + S('currency','Currency',['USD','EUR','CHF'],o.currency)
    + '<div class="fld wide"><label>Notes (stay in your desk)</label><textarea data-x="notes">'+esc(o.notes||pv0.notes||'')+'</textarea></div>'
    + '</div><div class="exc-check" id="excCheck"></div>'
    + '<div class="intake-note" style="margin-top:12px">'+(BROKER
      ? 'Synced: chip, size, region (region level only), term, RFS, specs and price range. Other members see you as an alias. The end party and your notes stay in your desk. The Counter only gets a one-way fingerprint of the end party, so it can be proven later without ever being named.'
      : 'Members see chip, size, region, term, RFS, specs and price range.')+'</div>'
    + '<div class="modal-actions"><div></div><div class="right"><button class="btn btn-sm" id="excCancel">Cancel</button>'
    + '<button class="btn btn-primary btn-sm" id="excSave">'+(o.id?'Save':'Post')+'</button></div></div>';
  document.getElementById('overlay').classList.add('show');
  document.getElementById('excCancel').onclick = closeForm;
  var check = function(){
    var v = {}; document.querySelectorAll('#modal [data-x]').forEach(function(el){ v[el.dataset.x] = el.value.trim(); });
    var firmC = (EXC.commitments||[]).slice(2);
    var items = [['commitment', firmC.indexOf(v.commitment)>=0], ['principal', v.principal.length>=2], ['nodes', num(v.nodes)>0],
      ['rfs', !!v.rfs_from], ['price_range', num(v.price_min)>0||num(v.price_max)>0], ['specs', !!v.interconnect && v.specs.length>=3], ['term', num(v.term_months)>0]];
    var ok = items.every(function(x){ return x[1]; });
    document.getElementById('excCheck').innerHTML = '<b>'+(ok?'Firm: every criterion is on file':'Indicative until these are on file')+'</b> '
      + items.map(function(x){ return '<span class="'+(x[1]?'ok':'no')+'">'+(x[1]?'✓':'○')+' '+(EXC_CRIT[x[0]])+'</span>'; }).join('');
  };
  document.querySelectorAll('#modal [data-x]').forEach(function(el){ el.addEventListener('input', check); el.addEventListener('change', check); });
  check();
  document.getElementById('excSave').onclick = function(){
    var body = {}; document.querySelectorAll('#modal [data-x]').forEach(function(el){ body[el.dataset.x] = el.value; });
    if(o.id) body.id = o.id;
    excShare(body, pv0).then(function(d){ if(d){ closeForm(); toast(o.id?'Saved':'Synced to the Counter','ok'); loadCounter(); } });
  };
}
function openPostFromBook(){
  var rows = (DATA.orders||[]).filter(function(o){ return (o.side==='Bid'||o.side==='Offer'||o.side==='Ask') && /Active|Indicative/.test(o.status||'') && o.sku; });
  document.getElementById('modal').innerHTML = '<h2>Sync from my order book</h2>'
    + (rows.length ? '<div class="intake-note">Pick the orders to sync to the Counter. Counterparty names, contacts and comments stay in your desk.</div>'
      + '<div class="table-wrap" style="max-height:52vh;overflow:auto"><table><thead><tr><th></th><th>Side</th><th>SKU</th><th>Size</th><th>Region</th><th>Term</th><th class="n">Price</th></tr></thead><tbody>'
      + rows.map(function(o,i){ return '<tr><td><input type="checkbox" data-pb="'+i+'"></td><td>'+esc(o.side)+'</td><td>'+esc(o.sku)+'</td><td>'
        + esc([o.nodes?o.nodes+' nodes':'', o.quantity?o.quantity+' GPUs':''].filter(Boolean).join(' · '))+'</td><td>'+esc(o.region||'')+'</td><td>'
        + esc(o.term_months?o.term_months+' mo':'')+'</td><td class="n">'+esc(o.price||'')+'</td></tr>'; }).join('')
      + '</tbody></table></div>'
      : '<div class="empty">Your order book has no active bids or offers yet. Add them in the Order Book tab first.</div>')
    + '<div class="modal-actions"><div></div><div class="right"><button class="btn btn-sm" id="pbCancel">Cancel</button>'
    + (rows.length?'<button class="btn btn-primary btn-sm" id="pbGo">Sync selected</button>':'')+'</div></div>';
  document.getElementById('overlay').classList.add('show');
  document.getElementById('pbCancel').onclick = closeForm;
  var go = document.getElementById('pbGo'); if(!go) return;
  go.onclick = async function(){
    var pick = Array.from(document.querySelectorAll('#modal [data-pb]:checked')).map(function(c){ return rows[+c.dataset.pb]; });
    if(!pick.length) return toast('Pick at least one order','err');
    go.disabled = true; var ok = 0;
    for(var i=0;i<pick.length;i++){
      var o = pick[i];
      var d = await excShare({side:o.side==='Ask'?'Offer':o.side, sku:o.sku, nodes:o.nodes, gpus:o.quantity, region:o.region,
        term_months:o.term_months, start:o.start_date||o.availability, price:o.price, currency:o.currency||'USD',
        form_factor:o.form_factor, interconnect:o.interconnect, status:o.status==='Indicative'?'Indicative':'Active',
        principal:o.customer||o.supplier||o.company||''}, {book_ref:o.id});
      if(d) ok++;
    }
    closeForm(); toast(ok+' order'+(ok===1?'':'s')+' synced','ok'); loadCounter();
  };
}

/* ---------------- What leaves the desk ----------------
   excShare() is the only path from a member's desk to the Counter. It keeps the end party, notes and
   the exact location in DATA.floor_private (the member's desk) and sends the Counter a salted SHA-256
   fingerprint of the end party: hex(sha256(salt + '|' + name))[:12]. The salt never leaves the
   device, so the fingerprint cannot be reversed by guessing names. Showing name + salt later
   proves which end party it was. */
// Same mapping as macro_region() in the Counter server module, so the exact location never leaves the device.
function excMacro(r){
  var s = String(r||'').trim().toLowerCase(); if(!s || /^(tbc|tbd|n\/a|\?)$/.test(s)) return '';
  var out = [];
  if(/\b(us|usa|na|north america|united states|canada|america)\b|florida|texas|carolina|virginia|california|oregon|ohio|georgia|arizona|utah|nevada|new york|illinois|washington/.test(s)) out.push('North America');
  if(/europe|\beu\b|emea|uk|united kingdom|germany|france|nordic|sweden|norway|finland|iceland|spain|portugal|ital|czech|poland|netherlands|switzerland|ireland|denmark|austria|belgium/.test(s)) out.push('Europe');
  if(/apac|asia|india|japan|korea|singapore|taiwan|australia|malaysia|indonesia|thailand|vietnam|hong kong|china|philippines/.test(s)) out.push('APAC');
  if(/middle east|ksa|saudi|uae|qatar|dubai|abu dhabi|israel|bahrain|oman/.test(s)) out.push('Middle East');
  if(/latam|latin|brazil|mexico|chile|argentina|colombia/.test(s)) out.push('LatAm');
  if(/africa|kenya|nigeria|egypt|morocco/.test(s)) out.push('Africa');
  if(/\b(global|any|worldwide|flexible)\b/.test(s)) out.push('Global');
  return out.filter(function(x,i){ return out.indexOf(x)===i; }).join(' / ') || 'Other';
}
function excPrivate(id){ return ((DATA && DATA.floor_private) || {})[id] || null; }
function excHex(buf){ return Array.from(new Uint8Array(buf)).map(function(b){ return b.toString(16).padStart(2,'0'); }).join(''); }
async function excFingerprint(name, salt){
  var d = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(salt+'|'+name.trim().toLowerCase()));
  return excHex(d).slice(0,12);
}
async function excShare(body, prev){
  prev = prev || {};
  var principal = String(body.principal||'').trim(), notes = String(body.notes||'').trim(), region = String(body.region||'').trim();
  var out = Object.assign({}, body); delete out.principal; delete out.notes; delete out.ref;
  if(!BROKER){ if(principal) out.principal = principal; if(notes) out.notes = notes; return excPost(out); }
  var salt = prev.salt || excHex(crypto.getRandomValues(new Uint8Array(16)));
  if(principal.length>=2) out.principal_fp = await excFingerprint(principal, salt);
  if('region' in out) out.region = excMacro(region);
  var d = await excPost(out);
  if(d && !body.delete){
    var id = (d.order && d.order.id) || body.id;
    if(id){
      DATA.floor_private = DATA.floor_private || {};
      DATA.floor_private[id] = {principal: principal, notes: notes, region: region, salt: salt,
        book_ref: prev.book_ref || '', at: new Date().toISOString()};
      persist();
    }
  }
  return d;
}

/* ---------------- Backup (desk lives in this browser) ---------------- */
function openBackup(){
  document.getElementById('modal').innerHTML = '<h2>Backup</h2>'
    + '<div class="intake-note">Your desk is saved in this browser and nowhere else. Clearing the browser data or switching computers loses it, so keep a copy. The file is created here and saved to your computer. It is never uploaded.</div>'
    + '<div class="modal-actions"><div><label class="btn btn-sm">Restore from file<input type="file" id="bkFile" accept=".json,application/json" style="display:none"></label></div>'
    + '<div class="right"><button class="btn btn-sm" id="bkCancel">Close</button><button class="btn btn-primary btn-sm" id="bkSave">Download backup</button></div></div>';
  document.getElementById('overlay').classList.add('show');
  document.getElementById('bkCancel').onclick = closeForm;
  document.getElementById('bkSave').onclick = function(){
    var blob = new Blob([JSON.stringify(Object.assign({_bos_backup:1, _company:BROKER&&BROKER.company, _at:new Date().toISOString()}, DATA))], {type:'application/json'});
    var a = document.createElement('a'); a.href = URL.createObjectURL(blob);
    a.download = 'desk-backup-'+new Date().toISOString().slice(0,10)+'.json'; document.body.appendChild(a); a.click();
    setTimeout(function(){ URL.revokeObjectURL(a.href); a.remove(); }, 500);
    toast('Backup saved to your computer','ok');
  };
  document.getElementById('bkFile').onchange = function(e){
    var f = e.target.files[0]; if(!f) return;
    f.text().then(function(t){
      var d = JSON.parse(t); if(!d || !d._bos_backup) throw new Error('not a desk backup');
      ['_bos_backup','_company','_at'].forEach(function(k){ delete d[k]; });
      COLLECTIONS.forEach(function(c){ if(!Array.isArray(d[c])) d[c] = []; });
      DATA = d; persist(); renderAll(); closeForm(); toast('Desk restored from backup','ok');
    }).catch(function(err){ toast('Could not restore: '+err.message,'err'); });
  };
}

/* ---------------- Pricing ---------------- */
var PRC = null;
var PQ = (function(){ try{ return JSON.parse(localStorage.getItem((BROKER?'bos_'+BROKER.tenant:'scd')+'_quote')||'null'); }catch(e){ return null; } })()
  || {chip:'B300', gpus:256, term:12, cost:'', margin:0.25, marginMode:'abs', split:0, client:'', start:''};
function loadPricing(){
  if(PRC){ renderPricing(); return; }
  fetch('/api/pricing',{cache:'no-store'}).then(function(r){ return r.ok?r.json():null; })
    .then(function(d){ if(d&&d.ok){ PRC=d; renderPricing(); } }).catch(function(){});
}
function p2(v){ return v==null||v===''||isNaN(v) ? '–' : '$'+Number(v).toFixed(2); }
function refFor(chip){ return ((PRC&&PRC.chips)||[]).find(function(c){ return c.chip===chip; }) || {}; }
function renderPricing(){
  var pane = document.getElementById('pane-pricing'); if(!pane) return;
  if(!PRC){ pane.innerHTML = '<div class="empty" style="padding:22px 2px">Loading reference prices…</div>'; loadPricing(); return; }
  var fwdCols = []; PRC.chips.forEach(function(c){ Object.keys(c.forward||{}).forEach(function(k){ if(fwdCols.indexOf(k)<0) fwdCols.push(k); }); });
  var ref = PRC.chips.map(function(c){
    return '<tr><td><b>'+esc(c.chip)+'</b></td><td class="n">'+p2(c.on_demand)+'</td><td class="n">'+p2(c.reserved_1y)+'</td><td class="n">'+p2(c.index)
      + (c.index_label?' <span class="muted" style="font-size:10.5px">'+esc(c.index_label)+'</span>':'')+'</td>'
      + fwdCols.map(function(k){ return '<td class="n">'+p2((c.forward||{})[k])+'</td>'; }).join('')+'</tr>'; }).join('');
  var r = refFor(PQ.chip), od = r.on_demand || r.index || 0;
  var ladder = PRC.term_ladder.map(function(t){
    var lo = od ? od*(1-t.disc_hi) : null, hi = od ? od*(1-t.disc_lo) : null;
    return '<tr><td>'+esc(t.term)+'</td><td class="n">'+(t.disc_hi?Math.round(t.disc_lo*100)+'–'+Math.round(t.disc_hi*100)+'%':'–')+'</td><td class="n">'
      + (od ? (t.disc_hi? p2(lo)+' – '+p2(hi) : p2(od)) : '–')+'</td></tr>'; }).join('');
  // quote template
  var suggested = r.reserved_1y || (od ? od*0.7 : 0);
  var hrs = PRC.hours_per_month || 730, gpus = num(PQ.gpus), term = num(PQ.term)||1, cost = num(PQ.cost) || suggested;
  var margin = PQ.marginMode==='pct' ? cost*num(PQ.margin)/100 : num(PQ.margin);
  var client = num(PQ.client) || (cost ? cost + margin : 0);
  if(num(PQ.client)) margin = client - cost;
  var monthly = client*gpus*hrs, tcv = monthly*term, gross = margin*gpus*hrs*term, mine = gross*(1-num(PQ.split)/100);
  var opt = function(v,l,cur){ return '<option value="'+esc(v)+'"'+(String(v)===String(cur)?' selected':'')+'>'+esc(l)+'</option>'; };
  var F = function(k,l,v,ph){ return '<div class="fld"><label>'+l+'</label><input data-pq="'+k+'" value="'+esc(v==null?'':v)+'" placeholder="'+esc(ph||'')+'"></div>'; };
  var quote = quoteText({chip:PQ.chip, gpus:gpus, term:term, client:client, monthly:monthly, tcv:tcv, start:PQ.start});
  pane.innerHTML =
    '<div class="exc-head"><div><div class="exc-title">Pricing</div><div class="exc-sub">Reference prices to anchor a quote, the term discount ladder, and a quote template you can copy into a mail or chat.</div></div></div>'
    + '<div class="section-h">Reference prices · $/GPU-hr'+(PRC.as_of?' · as of '+esc(PRC.as_of):'')+'</div>'
    + '<div class="table-wrap"><table><thead><tr><th>Chip</th><th class="n">On-demand median</th><th class="n">1-yr reserved median</th><th class="n">Rental index</th>'
    + fwdCols.map(function(k){ return '<th class="n">Implied fwd '+esc(k)+'</th>'; }).join('')+'</tr></thead><tbody>'+ref+'</tbody></table></div>'
    + '<div class="exc-foot">'+esc(PRC.note||'')+' Sources: '+PRC.sources.map(function(s){ return '<a href="'+esc(s.url)+'" target="_blank" rel="noopener">'+esc(s.source)+'</a>'; }).join(' · ')+'</div>'
    + '<div class="prc-grid"><div>'
    + '<div class="section-h">Quote template</div><div class="form-grid">'
    + '<div class="fld"><label>Chip</label><select data-pq="chip">'+PRC.chips.map(function(c){ return opt(c.chip,c.chip,PQ.chip); }).join('')+'</select></div>'
    + F('gpus','GPUs',PQ.gpus,'256')
    + '<div class="fld"><label>Term</label><select data-pq="term">'+TERMS.map(function(t){ return opt(t.v,t.l,PQ.term); }).join('')+'</select></div>'
    + F('start','Start','',PQ.start||'Q1 2027')
    + F('cost','Supplier price $/GPU-hr'+(num(PQ.cost)?'':' (suggested: 1-yr ref.)'),PQ.cost, suggested?String(suggested.toFixed(2)):'')
    + '<div class="fld"><label>Your margin</label><div style="display:flex;gap:6px"><input data-pq="margin" value="'+esc(PQ.margin)+'" style="flex:1"><select data-pq="marginMode">'+opt('abs','$/GPU-hr',PQ.marginMode)+opt('pct','% of cost',PQ.marginMode)+'</select></div></div>'
    + F('client','Client price override $/GPU-hr',PQ.client,'auto')
    + F('split','Co-broker split %',PQ.split,'0')
    + '</div></div><div>'
    + '<div class="section-h">Result</div><div class="prc-out">'
    + [['Client price', p2(client)+'/GPU-hr'], ['vs on-demand median', od&&client?Math.round((client/od-1)*100)+'%':'–'],
       ['Monthly contract value', money(monthly)], ['Total contract value', money(tcv)],
       ['Gross spread', money(gross)], ['Your share', money(mine)], ['Your share / month', money(mine/term)]]
       .map(function(k){ return '<div class="prc-kv"><span>'+k[0]+'</span><b>'+k[1]+'</b></div>'; }).join('')
    + '</div><div class="section-h" style="margin-top:16px">Term ladder · '+esc(PQ.chip)+' from '+(od?p2(od):'–')+' on-demand</div>'
    + '<div class="table-wrap"><table><thead><tr><th>Term</th><th class="n">Typical discount</th><th class="n">Implied range</th></tr></thead><tbody>'+ladder+'</tbody></table></div>'
    + '</div></div>'
    + '<div class="section-h" style="margin-top:20px">Quote text</div><textarea class="prc-quote" id="pqText" readonly>'+esc(quote)+'</textarea>'
    + '<div style="margin-top:8px"><button class="btn btn-sm" id="pqCopy">Copy quote</button></div>';
  pane.querySelectorAll('[data-pq]').forEach(function(el){
    el.onchange = function(){ PQ[el.dataset.pq] = el.value;
      try{ localStorage.setItem((BROKER?'bos_'+BROKER.tenant:'scd')+'_quote', JSON.stringify(PQ)); }catch(e){}
      renderPricing(); };
  });
  document.getElementById('pqCopy').onclick = function(){
    var t = document.getElementById('pqText'); t.select();
    (navigator.clipboard ? navigator.clipboard.writeText(t.value) : Promise.reject()).then(function(){ toast('Quote copied','ok'); })
      .catch(function(){ document.execCommand('copy'); toast('Quote copied','ok'); });
  };
}
function quoteText(q){
  var termL = (TERMS.find(function(t){ return t.v===q.term; })||{l:q.term+' months'}).l;
  return 'Indicative quote: '+q.chip+'\n\n'
    + 'Capacity: '+(q.gpus?Math.round(q.gpus).toLocaleString()+' x '+q.chip+' GPUs ('+Math.round(q.gpus/8)+' nodes)':'to be sized')+'\n'
    + 'Term: '+termL+'\n'
    + 'Start: '+(q.start||'to be agreed')+'\n'
    + 'Price: '+(q.client?'$'+q.client.toFixed(2)+' per GPU-hour':'on request')+'\n'
    + (q.monthly?'Monthly: approx. '+money(q.monthly)+' (730 hours)\n':'')
    + (q.tcv?'Total contract value: approx. '+money(q.tcv)+'\n':'')
    + '\nIndicative and subject to availability, final hardware spec, KYC and contract. Valid 7 days.';
}

/* ---------------- CRM import (CSV) ---------------- */
var CRMI = null;
function parseCSV(text){
  var rows = [], row = [], f = '', q = false, i = 0, c;
  text = text.replace(/^﻿/, '');
  var delim = (text.split('\n')[0].split(';').length > text.split('\n')[0].split(',').length) ? ';' : ',';
  for(; i<text.length; i++){
    c = text[i];
    if(q){ if(c==='"'){ if(text[i+1]==='"'){ f+='"'; i++; } else q=false; } else f+=c; continue; }
    if(c==='"') q=true;
    else if(c===delim){ row.push(f); f=''; }
    else if(c==='\n' || c==='\r'){ if(c==='\r'&&text[i+1]==='\n') i++; row.push(f); f=''; if(row.some(function(x){return x.trim();})) rows.push(row); row=[]; }
    else f+=c;
  }
  row.push(f); if(row.some(function(x){return x.trim();})) rows.push(row);
  return rows;
}
var CRM_FIELDS = [
  ['name','Full name',/^(full ?name|name|contact( name)?|person)$/i],
  ['first','First name',/^first[ _]?name|^given/i],
  ['last','Last name',/^last[ _]?name|^surname|^family/i],
  ['company','Company',/company|organi[sz]ation|account( name)?$|^org/i],
  ['email','Email',/e-?mail/i],
  ['phone','Phone',/phone|mobile|tel/i],
  ['title','Title / role',/title|position|role|job/i],
  ['linkedin','LinkedIn',/linkedin|profile url|^url$/i],
  ['website','Website',/website|domain|web/i],
  ['category','Type (supplier / customer / broker)',/^(type|category|lifecycle|segment|relationship|contact type|account type)/i],
  ['stage','Pipeline stage',/stage|status|deal stage/i],
  ['warmth','Warmth (hot / warm / cool)',/warmth|temperature|rating|priority/i],
  ['notes','Notes',/note|description|comment|context/i],
];
function openCrmImport(){
  CRMI = {rows:null, map:{}, cat:'Customer', pipe:true};
  crmiRender();
  document.getElementById('overlay').classList.add('show');
}
function crmiRender(){
  var m = document.getElementById('modal');
  if(!CRMI.rows){
    m.innerHTML = '<h2>Import your CRM</h2><div class="intake-note">Export contacts from HubSpot, Pipedrive, Salesforce, Attio, Google Sheets or LinkedIn as a <b>CSV</b> and drop it here. '
      + 'The file is read on your side and saved in your desk only. It never goes to the Counter, and nobody else can see it, us included. Nothing is saved until you check the mapping. Duplicates are skipped.</div>'
      + '<div class="drop" id="crmiDrop"><b>Drop a CSV here</b> or click to choose<input type="file" id="crmiFile" accept=".csv,text/csv" hidden></div>'
      + '<div class="modal-actions"><div></div><div class="right"><button class="btn btn-sm" id="crmiCancel">Cancel</button></div></div>';
    var drop = document.getElementById('crmiDrop'), file = document.getElementById('crmiFile');
    drop.onclick = function(){ file.click(); };
    drop.ondragover = function(e){ e.preventDefault(); drop.classList.add('over'); };
    drop.ondragleave = function(){ drop.classList.remove('over'); };
    drop.ondrop = function(e){ e.preventDefault(); if(e.dataTransfer.files[0]) crmiRead(e.dataTransfer.files[0]); };
    file.onchange = function(){ if(file.files[0]) crmiRead(file.files[0]); };
    document.getElementById('crmiCancel').onclick = closeForm;
    return;
  }
  var hdr = CRMI.rows[0], body = CRMI.rows.slice(1);
  var sel = function(k){ return '<select data-cm="'+k+'"><option value="">–</option>'+hdr.map(function(h,i){
    return '<option value="'+i+'"'+(String(CRMI.map[k])===String(i)?' selected':'')+'>'+esc(h)+'</option>'; }).join('')+'</select>'; };
  var prev = crmiBuild().slice(0,5);
  m.innerHTML = '<h2>Import your CRM · '+body.length+' rows</h2>'
    + '<div class="form-grid">'+CRM_FIELDS.map(function(f){ return '<div class="fld"><label>'+f[1]+'</label>'+sel(f[0])+'</div>'; }).join('')
    + '<div class="fld"><label>Default type (when the file has none)</label><select id="crmiCat">'+['Customer','Supplier','Broker','Other'].map(function(c){ return '<option'+(c===CRMI.cat?' selected':'')+'>'+c+'</option>'; }).join('')+'</select></div>'
    + '<div class="fld fld-check" style="align-items:center;gap:8px"><input type="checkbox" id="crmiPipe"'+(CRMI.pipe?' checked':'')+'><label style="text-transform:none;letter-spacing:0;font-size:12px">Put each company on its pipeline board (first stage unless the file says otherwise)</label></div>'
    + '</div><div class="section-h" style="margin-top:14px">Preview</div><div class="table-wrap"><table><thead><tr><th>Name</th><th>Company</th><th>Email</th><th>Title</th><th>Type</th></tr></thead><tbody>'
    + prev.map(function(c){ return '<tr><td>'+esc(c.name)+'</td><td>'+esc(c.company)+'</td><td>'+esc(c.email)+'</td><td>'+esc(c.title)+'</td><td>'+esc(c.category)+'</td></tr>'; }).join('')
    + '</tbody></table></div><div class="modal-actions"><div></div><div class="right"><button class="btn btn-sm" id="crmiBack">Choose another file</button>'
    + '<button class="btn btn-primary btn-sm" id="crmiGo">Import '+body.length+' contacts</button></div></div>';
  m.querySelectorAll('[data-cm]').forEach(function(s){ s.onchange = function(){ CRMI.map[s.dataset.cm] = s.value; crmiRender(); }; });
  document.getElementById('crmiCat').onchange = function(e){ CRMI.cat = e.target.value; crmiRender(); };
  document.getElementById('crmiPipe').onchange = function(e){ CRMI.pipe = e.target.checked; };
  document.getElementById('crmiBack').onclick = function(){ CRMI.rows = null; crmiRender(); };
  document.getElementById('crmiGo').onclick = crmiImport;
}
function crmiRead(file){
  if(file.size > 15*1024*1024) return toast('File is over 15 MB; split it first','err');
  var rd = new FileReader();
  rd.onload = function(){
    var rows = parseCSV(String(rd.result||''));
    if(rows.length < 2) return toast('No rows found in that file','err');
    CRMI.rows = rows; CRMI.map = {};
    rows[0].forEach(function(h,i){ CRM_FIELDS.forEach(function(f){ if(CRMI.map[f[0]]==null && f[2].test(String(h).trim())) CRMI.map[f[0]] = i; }); });
    crmiRender();
  };
  rd.readAsText(file);
}
function crmiType(v){
  v = String(v||'').toLowerCase();
  if(/suppl|vendor|provider|supply|datacenter|data center|colo|neocloud/.test(v)) return 'Supplier';
  if(/broker|partner|intro|referr|agent/.test(v)) return 'Broker';
  if(/customer|client|buyer|demand|lead|prospect|opportunity/.test(v)) return 'Customer';
  return '';
}
function crmiBuild(){
  var M = CRMI.map, g = function(r,k){ return M[k]==null||M[k]==='' ? '' : String(r[+M[k]]||'').trim(); };
  return CRMI.rows.slice(1).map(function(r){
    var name = g(r,'name') || [g(r,'first'),g(r,'last')].filter(Boolean).join(' ');
    var w = g(r,'warmth').toUpperCase();
    return {name:name, company:g(r,'company'), email:g(r,'email').toLowerCase(), phone:g(r,'phone'), title:g(r,'title'),
      linkedin:g(r,'linkedin'), website:g(r,'website'), category: crmiType(g(r,'category')) || (CRMI.cat==='Other'?'':CRMI.cat),
      stage:g(r,'stage'), warmth: /HOT|WARM|COOL/.test(w) ? w.match(/HOT|WARM|COOL/)[0] : '', context:g(r,'notes')};
  }).filter(function(c){ return c.name || c.email || c.company; });
}
function crmiImport(){
  var list = crmiBuild(), added = 0, skipped = 0, pipes = 0;
  var byEmail = new Set(DATA.contacts.map(function(c){ return (c.email||'').toLowerCase(); }).filter(Boolean));
  var byKey = new Set(DATA.contacts.map(function(c){ return (c.name||'').toLowerCase()+'|'+(c.company||'').toLowerCase(); }));
  var today = new Date().toISOString().slice(0,10);
  list.forEach(function(c){
    var key = (c.name||'').toLowerCase()+'|'+(c.company||'').toLowerCase();
    if((c.email && byEmail.has(c.email)) || (!c.email && byKey.has(key))){ skipped++; return; }
    var row = {id:uid('C'), name:c.name||c.email, company:c.company, email:c.email, phone:c.phone, title:c.title, linkedin:c.linkedin,
      website:c.website, category:c.category, warmth:c.warmth, context:c.context, source:'crm import '+today, updated_at:new Date().toISOString()};
    DATA.contacts.push(row); recordOp({type:'upsert',collection:'contacts',row:row});
    if(c.email) byEmail.add(c.email); byKey.add(key); added++;
    if(CRMI.pipe && c.company){
      var kind = c.category==='Supplier'?'supplier':c.category==='Customer'?'customer':c.category==='Broker'?'brokers':null;
      if(!kind) return;
      if(kind==='brokers'){
        DATA.brokers = DATA.brokers||[];
        if(!DATA.brokers.some(function(b){ return sameCo(b.name,c.company); })){
          var b = {id:uid('BRK'), name:c.company, stage:PIPES.brokers.indexOf(c.stage)>=0?c.stage:PIPES.brokers[0], updated_at:new Date().toISOString()};
          DATA.brokers.push(b); recordOp({type:'upsert',collection:'brokers',row:b}); pipes++; }
      } else if(!pipeRec(kind,c.company)){
        setPipe(kind, c.company, {stage: (PIPES[kind].indexOf(c.stage)>=0 && c.stage!=='Deal') ? c.stage : PIPES[kind][0], source:'crm import'}); pipes++;
      }
    }
  });
  persist(); closeForm(); renderAll();
  toast('Imported '+added+' contacts'+(pipes?', '+pipes+' companies on the pipeline':'')+(skipped?' · '+skipped+' duplicates skipped':''),'ok');
}

/* ---------------- Guided tour ---------------- */
var BOS_DOCS = 'https://www.swisscomputedesk.ch/bos';
function bosTourSteps(){ return [
  {t:null, h:'Welcome', b:'This is your Deal Desk. Order book, deals, CRM and commission, running on your side next to your own tools. The Counter is the one shared part. Two minutes, eleven steps. The tour is in the header if you want it again.', example:true},
  {t:'.bos-local', pane:'counter', h:'Your desk is yours', b:'Contacts, deals, notes and imported CRM data stay with you. We cannot see them. Nothing goes to the Counter unless you sync it.'},
  {t:'#tabs .tab[data-pane="counter"]', pane:'counter', h:'The Counter', b:'The shared OTC desk. One order book with our bids and offers, synced live, and what members sync from their desks. Members show up as an alias. Click a tile to see only what it matches.'},
  {t:'[data-excnew="Bid"]', pane:'counter', h:'Sync a bid or an offer', b:'You decide what goes to the Counter. Chip, size, region, term, RFS, specs and price range. The end party and your notes stay in your desk. An order is indicative until commitment, end party, nodes, RFS, price range, specs and term are on file. Then it is firm.'},
  {t:'#tabs .tab[data-pane="book"]', pane:'book', h:'Order book', b:'Your bids and offers with everything: counterparty, contact, comments. Only you see it. "Sync from my order book" sends the lines you pick to the Counter, without the names.'},
  {t:'#tabs .tab[data-pane="deals"]', pane:'deals', h:'Deals', b:'Your pipeline from qualification to signed, with contract value and your margin on every card. A match on the Counter opens a deal here in one click.'},
  {t:'#tabs .tab[data-pane="crmgrp"]', pane:'crmoverview', h:'CRM', b:'Supplier, customer and co-broker boards plus every contact. It fills itself as you add orders and deals.'},
  {t:'#bosImport', pane:'crmoverview', h:'Bring your CRM', b:'Export a CSV from HubSpot, Pipedrive, Salesforce, Attio, a sheet or LinkedIn and drop it here. The file is read on your side and stays in your desk. Nobody else sees it, us included.'},
  {t:'#tabs .tab[data-pane="economics"]', pane:'economics', h:'Commission', b:'Put a deal in, get your commission out. Per GPU-hour, percent of contract value or tiered, with the payment schedule and when the cash lands.'},
  {t:'#tabs .tab[data-pane="pricing"]', pane:'pricing', h:'Pricing', b:'Reference prices per chip, the term ladder and a quote you can paste into a mail.'},
  {t:'.bos-who', pane:'counter', h:'Your systems, your team', b:'Your team shares this desk wherever you run it. Plug in your own mail, chat, notes and agents. Counter keys live on your Counter account. The docs show how.', docs:true},
]; }
var BOS_TOUR_I = -1;
function bosTourKey(){ return 'bos_tour_done_' + (BROKER ? BROKER.tenant : 'scd'); }
function startTour(){ BOS_TOUR_I = 0; bosTourShow(); }
function endTour(){
  BOS_TOUR_I = -1; try{ localStorage.setItem(bosTourKey(), '1'); }catch(e){}
  ['bosTourMask','bosTourCard','bosTourRing'].forEach(function(id){ var e = document.getElementById(id); if(e) e.remove(); });
}
function bosTourShow(){
  var steps = bosTourSteps(), st = steps[BOS_TOUR_I]; if(!st) return endTour();
  if(st.pane){ try{ switchTab(st.pane); }catch(e){} }
  var mask = document.getElementById('bosTourMask') || document.body.appendChild(Object.assign(document.createElement('div'), {id:'bosTourMask'}));
  var ring = document.getElementById('bosTourRing') || document.body.appendChild(Object.assign(document.createElement('div'), {id:'bosTourRing'}));
  var card = document.getElementById('bosTourCard') || document.body.appendChild(Object.assign(document.createElement('div'), {id:'bosTourCard'}));
  mask.onclick = endTour;
  setTimeout(function(){
    var el = st.t ? document.querySelector(st.t) : null, r = el ? el.getBoundingClientRect() : null;
    if(r && r.width){ ring.style.display='block'; Object.assign(ring.style, {left:(r.left-6)+'px', top:(r.top-6)+'px', width:(r.width+12)+'px', height:(r.height+12)+'px'}); }
    else ring.style.display='none';
    card.innerHTML = '<div class="bt-n">'+(BOS_TOUR_I+1)+' / '+steps.length+'</div><h3>'+esc(st.h)+'</h3><p>'+esc(st.b)+'</p>'
      + (st.example && BROKER ? '<div class="bt-ex"><button class="btn btn-sm" id="btEx">'+(hasExampleData()?'Remove example data':'Load example data')+'</button><span>Made-up companies and deals, marked EXAMPLE, so every screen has something in it. One click removes them.</span></div>' : '')
      + (st.docs ? '<p><a href="'+BOS_DOCS+'" target="_blank" rel="noopener">Open the docs →</a></p>' : '')
      + '<div class="bt-act"><button class="btn btn-sm" id="btSkip">Skip tour</button><span style="flex:1"></span>'
      + (BOS_TOUR_I>0?'<button class="btn btn-sm" id="btBack">Back</button>':'')
      + '<button class="btn btn-primary btn-sm" id="btNext">'+(BOS_TOUR_I===steps.length-1?'Done':'Next')+'</button></div>';
    if(r && r.width){
      var top = r.bottom + 14, left = Math.min(Math.max(12, r.left), window.innerWidth - 380);
      if(top + 240 > window.innerHeight) top = Math.max(12, r.top - 250);
      Object.assign(card.style, {left:left+'px', top:top+'px', transform:'none'});
    } else Object.assign(card.style, {left:'50%', top:'30%', transform:'translateX(-50%)'});
    document.getElementById('btSkip').onclick = endTour;
    document.getElementById('btNext').onclick = function(){ BOS_TOUR_I++; bosTourShow(); };
    var bk = document.getElementById('btBack'); if(bk) bk.onclick = function(){ BOS_TOUR_I--; bosTourShow(); };
    var ex = document.getElementById('btEx'); if(ex) ex.onclick = function(){ hasExampleData() ? removeExampleData() : loadExampleData(); bosTourShow(); };
  }, st.pane ? 350 : 0);
}
function bosTourAuto(){
  var done = false; try{ done = !!localStorage.getItem(bosTourKey()); }catch(e){}
  if(!done) setTimeout(startTour, 1400);
}

/* ---------------- Example workspace (fictional, clearly marked) ---------------- */
var EX_TAG = 'EXAMPLE';
function hasExampleData(){ return ['orders','deals','contacts','accounts','brokers','tasks'].some(function(c){ return (DATA[c]||[]).some(function(r){ return r && r.example; }); }); }
function exampleRows(){
  var d = function(n){ var x = new Date(); x.setDate(x.getDate()+n); return x.toISOString().slice(0,10); };
  var o = function(id, side, co, sku, nodes, region, term, price, extra){ return Object.assign({id:'EX-O-'+id, example:true, side:side, status:'Active', company:co,
    sku:sku, nodes:nodes, quantity:nodes*8, region:region, term_months:term, price:price, currency:'USD', source:'example', quoted:d(-3),
    comment:EX_TAG+': fictional order for the walkthrough'}, extra||{}); };
  return {
    orders:[
      o('1','Bid','Example: Tamarack AI Labs','B300',64,'Europe',24,5.40,{contact:'Example: Mara Lind', form_factor:'HGX', interconnect:'InfiniBand NDR'}),
      o('2','Offer','Example: Larkspur Cloud','B300',64,'Europe',36,4.95,{contact:'Example: Jonas Petrov', form_factor:'HGX', interconnect:'InfiniBand NDR', availability:'Q2 2027'}),
      o('3','Bid','Example: Quanta Robotics','H200',16,'North America',12,3.10,{contact:'Example: Ana Ruiz'}),
      o('4','Offer','Example: Fjord Data Centers','GB300 NVL72',4,'Europe',36,6.80,{contact:'Example: Erik Holm', interconnect:'NVLink + IB XDR'})],
    deals:[
      {id:'EX-D-1', example:true, stage:'Negotiation', customer:'Example: Tamarack AI Labs', supplier:'Example: Larkspur Cloud', sku:'B300', nodes:64, quantity:512, term_months:24, region:'Europe', country:'', currency:'USD',
       demand_price:5.40, supply_price:4.95, margin_per_gpuhr:0.45, amount:Math.round(512*5.40*730*24), total_margin:Math.round(512*0.45*730*24*0.5), cobroker:'Example: Kestrel Partners (50% split)', deal_type:'GPUaaS', additional_info:EX_TAG+': fictional deal, co-brokered 50/50'},
      {id:'EX-D-2', example:true, stage:'Supply Match', customer:'Example: Quanta Robotics', supplier:'', sku:'H200', nodes:16, quantity:128, term_months:12, region:'North America', currency:'USD',
       demand_price:3.10, supply_price:'', amount:Math.round(128*3.10*730*12), deal_type:'GPUaaS', additional_info:EX_TAG+': fictional deal, looking for supply'},
      {id:'EX-D-3', example:true, stage:'Qualification', customer:'Example: Orion Media Group', supplier:'Example: Fjord Data Centers', sku:'GB300 NVL72', nodes:4, quantity:288, term_months:36, region:'Europe', currency:'USD',
       demand_price:7.20, supply_price:6.80, margin_per_gpuhr:0.40, amount:Math.round(288*7.20*730*36), deal_type:'GPUaaS', additional_info:EX_TAG+': fictional deal'},
      {id:'EX-D-4', example:true, stage:'Closed Won', customer:'Example: Pelican Bio', supplier:'Example: Larkspur Cloud', sku:'H100', nodes:8, quantity:64, term_months:6, region:'Europe', currency:'USD',
       demand_price:2.60, supply_price:2.35, margin_per_gpuhr:0.25, amount:Math.round(64*2.60*730*6), total_margin:Math.round(64*0.25*730*6), deal_type:'GPUaaS', additional_info:EX_TAG+': fictional closed deal'}],
    contacts:[
      ['Mara Lind','Tamarack AI Labs','Head of Infrastructure','Customer','HOT'], ['Jonas Petrov','Larkspur Cloud','VP Sales','Supplier','HOT'],
      ['Ana Ruiz','Quanta Robotics','CTO','Customer','WARM'], ['Erik Holm','Fjord Data Centers','Commercial Director','Supplier','WARM'],
      ['Lea Brandt','Kestrel Partners','Partner','Broker','HOT'], ['Tom Okafor','Orion Media Group','Head of ML Platform','Customer','COOL']
    ].map(function(c,i){ return {id:'EX-C-'+(i+1), example:true, name:'Example: '+c[0], company:'Example: '+c[1], title:c[2], category:c[3], warmth:c[4],
      email:c[0].toLowerCase().replace(/\s+/g,'.')+'@example.com', phone:'', context:EX_TAG+': fictional contact', source:'example'}; }),
    accounts:[
      {id:pipeId('supplier','Example: Larkspur Cloud'), example:true, kind:'supplier', name:'Example: Larkspur Cloud', stage:'Referral Agreement signed', next_step:'EXAMPLE: send the buyer\'s KYC pack'},
      {id:pipeId('supplier','Example: Fjord Data Centers'), example:true, kind:'supplier', name:'Example: Fjord Data Centers', stage:'NDA signed', next_step:'EXAMPLE: request the dataroom'},
      {id:pipeId('customer','Example: Tamarack AI Labs'), example:true, kind:'customer', name:'Example: Tamarack AI Labs', stage:'LOI signed', next_step:'EXAMPLE: MSA redlines back Friday'},
      {id:pipeId('customer','Example: Quanta Robotics'), example:true, kind:'customer', name:'Example: Quanta Robotics', stage:'Requirements qualified', next_step:'EXAMPLE: confirm RFS window'}],
    brokers:[{id:'EX-B-1', example:true, name:'Example: Kestrel Partners', stage:'Co-brokerage agreement signed', notes:EX_TAG+': fictional co-broker, 50/50 split'}],
    tasks:[
      {id:'EX-T-1', example:true, title:'EXAMPLE: send Tamarack the revised term sheet', priority:'high', status:'open', due:d(2), created:d(0), category:'', notes:'', link:''},
      {id:'EX-T-2', example:true, title:'EXAMPLE: ask Larkspur for the SLA and site photos', priority:'normal', status:'open', due:d(5), created:d(0), category:'', notes:'', link:''}]
  };
}
function loadExampleData(){
  var ex = exampleRows();
  Object.keys(ex).forEach(function(c){ DATA[c] = DATA[c] || [];
    ex[c].forEach(function(r){ if(!DATA[c].some(function(x){ return x.id===r.id; })){ DATA[c].push(r); recordOp({type:'upsert',collection:c,row:r}); } }); });
  persist(); renderAll(); toast('Example data loaded: fictional companies, marked EXAMPLE','ok');
}
function removeExampleData(){
  ['orders','deals','contacts','accounts','brokers','tasks'].forEach(function(c){
    (DATA[c]||[]).filter(function(r){ return r && r.example; }).forEach(function(r){ recordOp({type:'delete',collection:c,id:r.id}); });
    DATA[c] = (DATA[c]||[]).filter(function(r){ return !(r && r.example); }); });
  persist(); renderAll(); toast('Example data removed','ok');
}

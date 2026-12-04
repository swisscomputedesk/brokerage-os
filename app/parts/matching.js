/* ============================================================
   The host desk · matching engine
   Pure module: no DOM, no globals mutated, deterministic.
   Loaded in the browser (window.Matching) and unit-tested in
   node (scripts/test_matching.mjs) via module.exports.

   Model
   -----
   A match pairs an Active Bid with an Active Offer and evaluates
   five constraints:
     sku       gate — pairs on different SKUs are ignored entirely
     price     bid must cross offer (spread > 0), compared in USD
     quantity  cards/nodes must be same or within qtyTolerance (25%)
               of each other (relative to the larger side)
     term      durations must be within termTolerance (50%) of each
               other (relative to the longer side)
     region    known region families must not conflict
   All pass  -> "match" (ranked by total spread value).
   SKU + price pass but 1-2 others fail -> "nearMiss" with reasons,
   so the desk sees what a phone call could unblock.
   ============================================================ */
'use strict';

(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  root.Matching = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {

  const HOURS_PER_MONTH = 730;
  const DEFAULTS = { fxEurUsd: 1.08, qtyTolerance: 0.25, termTolerance: 0.50 };

  /* ---------- normalization ---------- */

  // Canonical SKU: uppercase, single spaces; aliases collapse vendor spellings.
  const SKU_ALIASES = {
    'RTXPRO6000': 'RTX PRO 6000', 'RTX PRO6000': 'RTX PRO 6000',
    'RTX PRO 6000 BLACKWELL': 'RTX PRO 6000', 'RTX 6000 PRO': 'RTX PRO 6000',
    'GB300NVL72': 'GB300 NVL72', 'GB300 NVL 72': 'GB300 NVL72',
    'H100 SXM': 'H100', 'H100 SXM5': 'H100', 'H100 PCIE': 'H100',
    'H200 SXM': 'H200', 'H200 PCIE': 'H200',
  };
  function canonSku(s) {
    const k = String(s == null ? '' : s).trim().toUpperCase().replace(/\s+/g, ' ');
    return SKU_ALIASES[k] || k;
  }

  // Region families. Unknown regions never hard-block (data is too messy to
  // reject a deal over a spelling); only known-vs-known conflicts fail.
  const REGION_FAMILIES = [
    ['EU', /europ|dach|cese|uk_|uk |nordic|germany|netherlands|france|poland|iceland|norway|sweden|finland|spain|italy|austria|switzer/i],
    ['NA', /usa|us_|us |north.?america|canada|amer/i],
    ['APAC', /apac|asia|india|japan|korea|singapore|australia/i],
    ['MEA', /mea|middle.?east|africa|uae|saudi/i],
  ];
  function regionFamily(s) {
    const v = String(s == null ? '' : s).trim();
    if (!v) return null;
    for (const [fam, re] of REGION_FAMILIES) if (re.test(v)) return fam;
    return 'UNKNOWN:' + v.toLowerCase();
  }

  const numOf = v => { const n = parseFloat(v); return isFinite(n) ? n : 0; };

  // Price in USD. order.currency: 'EUR'|'USD' (default USD).
  function toUsd(price, currency, fx) {
    const p = numOf(price);
    return (String(currency || 'USD').toUpperCase() === 'EUR') ? p * fx : p;
  }

  /* ---------- constraint evaluation ---------- */

  // Evaluate one bid×offer pair. Returns null when the SKU gate fails,
  // otherwise { ok, reasons[], econ } where econ is filled when price crosses.
  function evaluatePair(bid, offer, opts) {
    if (canonSku(bid.sku) !== canonSku(offer.sku) || !canonSku(bid.sku)) return null;

    const reasons = [];
    const bidUsd = toUsd(bid.price, bid.currency, opts.fxEurUsd);
    const offerUsd = toUsd(offer.price, offer.currency, opts.fxEurUsd);
    const spread = bidUsd - offerUsd;
    if (spread <= 0) reasons.push({ constraint: 'price', detail: `offer $${offerUsd.toFixed(2)} above bid $${bidUsd.toFixed(2)} (gap $${(-spread).toFixed(2)}/hr)` });

    const bq = numOf(bid.quantity), oq = numOf(offer.quantity);
    let fill = 1;
    if (bq && oq) {
      fill = Math.min(1, oq / bq);
      const qtyDiff = Math.abs(bq - oq) / Math.max(bq, oq);
      if (qtyDiff > opts.qtyTolerance) reasons.push({ constraint: 'quantity', detail: `qty differs ${(qtyDiff * 100).toFixed(0)}% (offer ${oq} vs bid ${bq}, > ${(opts.qtyTolerance * 100).toFixed(0)}% max)` });
    }

    const bt = numOf(bid.term_months), ot = numOf(offer.term_months);
    if (bt && ot) {
      const termDiff = Math.abs(bt - ot) / Math.max(bt, ot);
      if (termDiff > opts.termTolerance) reasons.push({ constraint: 'term', detail: `term differs ${(termDiff * 100).toFixed(0)}% (offer ${ot}mo vs bid ${bt}mo, > ${(opts.termTolerance * 100).toFixed(0)}% max)` });
    }

    const bf = regionFamily(bid.region), of_ = regionFamily(offer.region);
    if (bf && of_ && bf !== of_ && !bf.startsWith('UNKNOWN') && !of_.startsWith('UNKNOWN'))
      reasons.push({ constraint: 'region', detail: `bid wants ${bf}, offer is ${of_}` });

    const qty = (bq && oq) ? Math.min(bq, oq) : (bq || oq);
    const months = (bt && ot) ? Math.min(bt, ot) : (bt || ot || 1);
    const crossCurrency = String(bid.currency || 'USD').toUpperCase() !== String(offer.currency || 'USD').toUpperCase();

    return {
      ok: reasons.length === 0,
      reasons,
      econ: {
        sku: canonSku(bid.sku), bidUsd, offerUsd,
        spread: Math.max(spread, 0), qty, months, fill, crossCurrency,
        total: Math.max(spread, 0) * qty * HOURS_PER_MONTH * months,
      },
    };
  }

  /**
   * compute(orders, opts?) -> { matches[], nearMisses[] }
   * matches ranked by total value desc; nearMisses (price crossed OR within
   * one failed constraint) ranked the same, each carrying its blocking reasons.
   */
  function compute(orders, opts) {
    const o = Object.assign({}, DEFAULTS, opts || {});
    const live = (orders || []).filter(x => x && x.status === 'Active' && numOf(x.price) > 0);
    const bids = live.filter(x => x.side === 'Bid');
    const offers = live.filter(x => x.side === 'Offer');
    const matches = [], nearMisses = [];
    for (const b of bids) {
      for (const f of offers) {
        const r = evaluatePair(b, f, o);
        if (!r) continue;
        const item = { bid: b, offer: f, ...r.econ, reasons: r.reasons };
        if (r.ok) matches.push(item);
        else if (r.reasons.length <= 2) nearMisses.push(item);   // 3+ broken = noise
      }
    }
    const rank = (a, b) => b.total - a.total || b.spread - a.spread;
    matches.sort(rank);
    nearMisses.sort((a, b) => a.reasons.length - b.reasons.length || rank(a, b));
    return { matches, nearMisses };
  }

  return { compute, evaluatePair, canonSku, regionFamily, toUsd, HOURS_PER_MONTH, DEFAULTS };
});

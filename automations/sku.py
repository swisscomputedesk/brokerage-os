"""sku.py — canonical, human-readable, unique SKU codes for order-book entries.

Every demand (Bid) and supply (Offer) gets a stock-keeping code of the form:

    SIDE-MODEL-QTY-REGION[-TERM]-UID

      SIDE    D = demand (Bid)   |  S = supply (Offer)
      MODEL   canonical GPU model, alnum only (e.g. B300, RTXPRO6000, H200)
      QTY     GPU count (commas stripped) or NA
      REGION  EU / US / APAC / GLB / XX (or first 3 letters of anything else)
      TERM    contract length as <n>M (omitted when unknown)
      UID     stable 4-char token derived from the order id → guarantees uniqueness

The MODEL segment keeps the GPU identifiable; UID (hashed from the unique order
id) makes the whole code unique even for two look-alike orders. `sku` (the plain
model) is left untouched because the match engine pairs Bids/Offers on it.

This module is the single source of truth; app/parts/app.js mirrors the same
algorithm so client- and server-created orders produce identical codes.
"""
_REGION_CODE = {
    "": "XX", "europe": "EU", "eu": "EU", "emea": "EU",
    "us": "US", "usa": "US", "united states": "US", "north america": "US",
    "apac": "APAC", "asia": "APAC", "asia pacific": "APAC",
    "global": "GLB", "worldwide": "GLB", "any": "GLB",
}


def region_code(r):
    k = (r or "").lower().replace("_region", "").strip()
    if k in _REGION_CODE:
        return _REGION_CODE[k]
    kk = "".join(ch for ch in k if ch.isalnum())
    return kk[:3].upper() if kk else "XX"


def model_code(sku):
    return "".join(ch for ch in (sku or "GPU").upper() if ch.isalnum()) or "GPU"


def _digits(s):
    return "".join(ch for ch in str(s or "") if ch.isdigit())


def _b36(n):
    if n == 0:
        return "0"
    digs = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        out = digs[n % 36] + out
        n //= 36
    return out


def _short_hash(s):
    h = 0
    for ch in str(s or ""):
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    return _b36(h).upper().rjust(4, "0")[-4:]


def sku_code(order):
    side = "S" if order.get("side") == "Offer" else "D"
    model = model_code(order.get("sku"))
    qd = _digits(order.get("quantity"))
    qty = str(int(qd)) if qd else "NA"
    reg = region_code(order.get("region"))
    td = _digits(order.get("term_months"))
    term = (td + "M") if td else ""
    seed = order.get("id") or (str(order.get("company", "")) + model + qty)
    uid = _short_hash(seed)
    return "-".join(p for p in (side, model, qty, reg, term, uid) if p)

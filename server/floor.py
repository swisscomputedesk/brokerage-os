"""floor.py: the trading floor of a Brokerage OS network.

The floor is the one shared part. Every member desk stays on the member's side. The floor holds
only the orders members choose to share, and only these fields: side, chip, size, region at region
level, term, RFS, specs, price range, commitment, status and a salted fingerprint of the end party.

  * The host desk's own book (orders from its desk state file, HOST_STATE), sanitised the same way.
  * Member orders. Each is indicative until every criterion is on file (CRITERIA), then firm.
  * Members see each other as an alias (HMAC of the company id), the host as HOST_LABEL.
  * The ledger is encrypted at rest with AES-256-GCM (key in FLOOR_KEY_FILE, 0600).
  * Matching: same chip family, compatible regions, then cross / near (within NEAR) / open.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
HOST_LABEL = os.environ.get("HOST_LABEL", "Host")
DATA = Path(os.environ.get("BOS_DATA", HOME / "brokerage-os-data"))
HOST_STATE_FILE = Path(os.environ.get("HOST_STATE", DATA / "host" / "state.json"))
EXCH_DIR = Path(os.environ.get("FLOOR_DIR", DATA / "floor"))
LEDGER = EXCH_DIR / "floor.json"
KEY_FILE = Path(os.environ.get("FLOOR_KEY_FILE", DATA / "floor" / "floor_key"))
CONFIG = EXCH_DIR / "config.json"
LOCK = EXCH_DIR / ".lock"
REPO = Path(__file__).resolve().parent.parent
MARKET_FULL = Path(os.environ.get("MARKET_FULL", DATA / "market" / "market-full.json"))

DEFAULT_CONFIG = {
    "share_scd_book": True,              # show the host desk's own orders to brokers at all
    "scd_statuses": ["Active"],          # legacy key, no longer read: the rule is is_public()
    "show_scd_prices": True,
    "hidden_ids": [],                    # host order ids pulled from the Counter
    "max_orders_per_broker": 200,
}
SIDES = {"Bid", "Offer"}
NEAR = 0.12                              # within 12 % counts as a near match
_BLOCK = re.compile(os.environ.get("BOS_BLOCK_PATTERN") or r"(?!x)x", re.I)   # orders matching this never reach the floor


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _key() -> bytes | None:
    """32-byte AES key for the ledger at rest; created on first use. None if cryptography is missing."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
    except Exception:
        return None
    if not KEY_FILE.exists():
        KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(KEY_FILE), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_bytes(32))
    return KEY_FILE.read_bytes()[:32]


def _seal(obj) -> dict:
    k = _key()
    raw = json.dumps(obj, sort_keys=True).encode()
    if not k:
        return obj
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    return {"enc": "aes-256-gcm", "nonce": base64.b64encode(nonce).decode(),
            "ct": base64.b64encode(AESGCM(k).encrypt(nonce, raw, b"bos-floor")).decode()}


def _open(d):
    if isinstance(d, dict) and d.get("enc") == "aes-256-gcm":
        import base64
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        raw = AESGCM(_key()).decrypt(base64.b64decode(d["nonce"]), base64.b64decode(d["ct"]), b"bos-floor")
        return json.loads(raw)
    return d


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path == LEDGER:
        obj = _seal(obj)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def _locked():
    EXCH_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(CONFIG.read_text()))
    except Exception:
        pass
    return cfg


def save_config(cfg: dict) -> None:
    with _locked():
        _atomic_write(CONFIG, cfg)


def _ledger() -> dict:
    try:
        d = _open(json.loads(LEDGER.read_text()))
        if isinstance(d, dict) and isinstance(d.get("orders"), list):
            return d
    except Exception:
        pass
    return {"orders": [], "rev": 0}


# ---- normalisation ---------------------------------------------------------------------------
def chip_family(sku: str) -> str:
    s = re.sub(r"\s+", " ", str(sku or "")).upper()
    for fam in ("GB300", "GB200", "B300", "B200", "H200", "H100", "MI355X", "MI300X", "RTX PRO 6000", "L40S", "A100"):
        if fam in s:
            return fam
    if "RTX" in s and "PRO" in s:
        return "RTX PRO 6000"
    return s.strip()[:40] or "?"


def macro_region(r: str) -> str:
    s = str(r or "").strip().lower()
    if not s or s in ("tbc", "tbd", "n/a", "?"):
        return ""
    out = []
    if re.search(r"\b(us|usa|na|north america|united states|canada|america)\b|florida|texas|carolina|virginia|"
                 r"california|oregon|ohio|georgia|arizona|utah|nevada|new york|illinois|washington|chicago|atlanta|dallas|"
                 r"houston|iowa|seattle|denver|phoenix|boston|new jersey|ashburn|kansas|missouri|tennessee|wyoming|montana", s):
        out.append("North America")
    if re.search(r"europe|\beu\b|emea|uk|united kingdom|germany|france|nordic|sweden|norway|finland|iceland|"
                 r"spain|portugal|ital|czech|poland|netherlands|switzerland|ireland|denmark|austria|belgium", s):
        out.append("Europe")
    if re.search(r"apac|asia|india|japan|korea|singapore|taiwan|australia|malaysia|indonesia|thailand|vietnam|"
                 r"hong kong|china|philippines", s):
        out.append("APAC")
    if re.search(r"middle east|ksa|saudi|uae|qatar|dubai|abu dhabi|israel|bahrain|oman", s):
        out.append("Middle East")
    if re.search(r"latam|latin|brazil|mexico|chile|argentina|colombia", s):
        out.append("LatAm")
    if re.search(r"africa|kenya|nigeria|egypt|morocco", s):
        out.append("Africa")
    if re.search(r"\b(global|any|worldwide|flexible)\b", s):
        out.append("Global")
    return " / ".join(dict.fromkeys(out)) or "Other"


def _num(v):
    try:
        if v is None or v == "":
            return None
        if isinstance(v, (int, float)):
            return float(v)
        m = re.search(r"-?\d+(?:[.,]\d+)?", str(v).replace(",", ""))
        return float(m.group(0)) if m else None
    except Exception:
        return None


def _gpus(o) -> int | None:
    q = _num(o.get("quantity") or o.get("gpus"))
    if q:
        return int(q)
    n = _num(o.get("nodes"))
    if n:
        fam = chip_family(o.get("sku"))
        return int(n * (72 if "NVL72" in str(o.get("sku", "")).upper() else 8 if fam != "?" else 8))
    return None


def _clean_text(s, n=280) -> str:
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", str(s or "")).strip()
    return s[:n]


# ---- what is public: ONE rule for the Counter and the Demand Side sheets ----------------------
PUBLIC_STATUS = "Active"
DEMAND_EXTRA_STATUS = ()               # since 2026-12-10 only orders in the book (Active = qualified, scripts/order_book.py)
                                       # are shown outside. To show Indicative bids as "Early stage" again: ("Indicative",)
# Supply publish gate (hard rule, 2026-12-04): a supply offer is shown outside only when all five
# are in hand for that exact cluster. Each is a tick box on the Order Book entry; one missing = not
# published, no "indicative" exception. Fail closed: a blank box counts as missing.
SUPPLY_GATE = [
    ("gate_agreement", "broker / referral agreement signed by both sides"),
    ("gate_po", "binding hardware purchase order"),
    ("gate_dc", "data center contract"),
    ("gate_signoff", "supplier's capacity sign-off sheet"),
    ("gate_msa", "supplier MSA"),
]
# A public entry must have been confirmed (its "quoted" date) within this many days.
MAX_PUBLIC_AGE_DAYS = 30
OPEN_DEAL_STAGES = ("Qualification", "Supply Match", "Terms Alignment", "Negotiation")


def flag(v) -> bool:
    """A DealDesk checkbox: the app stores "yes" / "", scripts sometimes True."""
    return v is True or str(v or "").strip().lower() in ("yes", "true", "on", "1")


def gate_missing(o: dict) -> list[str]:
    """The supply-publish-gate items not ticked on a supply entry ([] for demand)."""
    if not isinstance(o, dict) or o.get("side") not in ("Offer", "Ask"):
        return []
    return [label for key, label in SUPPLY_GATE if not flag(o.get(key))]


def age_days(o: dict):
    """Days since the entry was last confirmed (its quoted date); None when unknown."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(o.get("quoted") or ""))
    if not m:
        return None
    try:
        d = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - d).days


def why_not_public(o: dict, state: dict | None = None) -> str:
    """"" when the Order Book entry is public, else the reason it is not. With `state`, a blank
    chip counts as filled when the entry's open deal names one (see merged)."""
    if not isinstance(o, dict) or o.get("intake"):
        return "still in Intake"
    if o.get("side") not in ("Bid", "Offer", "Ask"):
        return "no side"
    if not flag(o.get("public")):
        return "Public not ticked"
    # Demand may show while Indicative too (2026-12-08: share all live demand with co-brokers
    # and suppliers); supply stays Active-only and behind the publish gate.
    ok_status = {PUBLIC_STATUS} | (set(DEMAND_EXTRA_STATUS) if o.get("side") == "Bid" else set())
    if o.get("status") not in ok_status:
        return f"status is {o.get('status') or 'empty'}, not {PUBLIC_STATUS}"
    miss = gate_missing(o)
    if miss:
        return "supply publish gate, missing: " + "; ".join(miss)
    age = age_days(o)
    if age is None:
        return "no quoted / last-confirmed date"
    if age > MAX_PUBLIC_AGE_DAYS:
        return f"not confirmed for {age} days (limit {MAX_PUBLIC_AGE_DAYS}); re-confirm and update the quoted date"
    sku = o.get("sku") or (((linked_deal(o, state) or {}).get("sku")) if state else "")
    if not str(sku or "").strip():
        return "no chip / SKU"
    if _BLOCK.search(json.dumps(o, default=str)):
        return "blocked"
    return ""


def is_public(o: dict, state: dict | None = None) -> bool:
    """Public = the operator ticked "Public" on the Order Book entry AND its status is Active. Nothing
    else publishes an the host order, anywhere: the Counter and the Demand Side tab both call this."""
    return not why_not_public(o, state)


def _co(x) -> str:
    s = re.sub(r"\(.*?\)", "", str(x or "").lower())
    s = re.sub(r"\b(inc|ltd|gmbh|ag|llc|corp|sa)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def linked_deal(o: dict, state: dict) -> dict | None:
    """The open deal an Order Book entry belongs to (its deal_id, else same customer + chip + size)."""
    deals = [d for d in state.get("deals") or [] if isinstance(d, dict) and d.get("stage") in OPEN_DEAL_STAGES]
    d = next((d for d in deals if d.get("id") and d.get("id") == o.get("deal_id")), None)
    if d or o.get("side") != "Bid":
        return d
    return next((d for d in deals if _co(d.get("customer")) and _co(d.get("customer")) == _co(o.get("company"))
                 and str(d.get("sku") or "").upper() == str(o.get("sku") or "").upper()
                 and str(d.get("quantity") or "") == str(o.get("quantity") or "")), None)


def merged(o: dict, state: dict) -> dict:
    """The Order Book entry as it is published: its own fields, blanks filled from its open deal.
    "_deal" carries that deal for callers that need the stage (never published itself)."""
    m = dict(o)
    d = linked_deal(o, state)
    if d:
        for k, dk in (("sku", "sku"), ("nodes", "nodes"), ("quantity", "quantity"), ("term_months", "term_months"),
                      ("price", "demand_price" if o.get("side") == "Bid" else "supply_price")):
            if not str(m.get(k) or "").strip() and str(d.get(dk) or "").strip():
                m[k] = d.get(dk)
        if not str(m.get("region") or m.get("location_pref") or "").strip():
            m["region"] = " ".join(str(x) for x in (d.get("region"), d.get("country")) if x)
    m["_deal"] = d
    return m


def public_book(state: dict) -> list[dict]:
    """Every public Order Book entry (merged). The single source for anything the host shows outside."""
    return [merged(o, state) for o in state.get("orders") or [] if is_public(o, state)]


# ---- the host desk's book, sanitised -------------------------------------------------------------------
def _scd_rows(cfg: dict) -> list[dict]:
    if not cfg.get("share_scd_book", True):
        return []
    try:
        st = json.loads(HOST_STATE_FILE.read_text())
    except Exception:
        return []
    hidden = set(cfg.get("hidden_ids") or [])
    rows = []
    for o in public_book(st):
        if o.get("id") in hidden or o.get("exchange_hide"):
            continue
        rows.append(sanitised(o, cfg))
    return rows


def sanitised(o: dict, cfg: dict | None = None) -> dict:
    """One public Order Book entry (merged) as it may leave the desk: macro region only, no
    company, contact, end party, notes, source or payment detail. The Counter and every outside
    venue (scripts/venues.py) use this one filter."""
    cfg = cfg if cfg is not None else load_config()
    side = "Offer" if o.get("side") in ("Offer", "Ask") else "Bid"
    price = _num(o.get("price")) if flag(o.get("public_price")) and cfg.get("show_scd_prices", True) else None
    if price is not None and not (0.05 <= price <= 40):
        price = None                  # not a $/GPU-hr figure (per node, per month, a typo): show "open"
    return {
        "id": "scd-" + str(o.get("id")),
        "src_id": o.get("id"),
        "origin": "scd",
        "side": side,
        "status": o.get("status") or "",
        "sku": _clean_text(o.get("sku"), 60),
        "chip": chip_family(o.get("sku")),
        "form_factor": _clean_text(o.get("form_factor"), 40),
        "interconnect": _clean_text(o.get("interconnect"), 40),
        "nodes": _num(o.get("nodes")),
        "gpus": _gpus(o),
        "region": macro_region(o.get("region") or o.get("location_pref")),
        "term_months": _num(o.get("term_months")),
        "start": _clean_text(o.get("start_date") or o.get("availability"), 40),
        "price": price,
        "currency": (o.get("currency") or "USD")[:3],
        "updated_at": o.get("updated_at") or o.get("quoted") or "",
        "confirmed": str(o.get("quoted") or "")[:10],
        "hot": bool(o.get("hot")),
    }


# ---- broker orders ---------------------------------------------------------------------------
FIELDS = {"side", "sku", "form_factor", "interconnect", "nodes", "gpus", "region", "term_months", "start",
          "price", "currency", "status", "valid_until",
          "commitment", "principal_fp", "rfs_from", "rfs_to", "price_min", "price_max", "specs"}

# ---- qualification: an order is Indicative until every criterion is on file, then Firm --------
COMMITMENTS = ["", "Verbal interest", "Written mandate / LOI", "Signed term sheet", "Deposit or prepayment"]
FIRM_COMMITMENTS = set(COMMITMENTS[2:])
CRITERIA = [   # (key, label) in the order the UI shows them
    ("commitment", "written commitment (mandate / LOI, term sheet or deposit)"),
    ("principal", "end party on file (stays on your side, only a fingerprint is shared)"),
    ("nodes", "node count"),
    ("rfs", "RFS window (ready for service)"),
    ("price_range", "price range $/GPU-hr"),
    ("specs", "tech specs (interconnect + spec range)"),
    ("term", "term"),
]


def qualification(o: dict) -> list[str]:
    """Criteria still missing (empty list = Firm)."""
    miss = []
    if o.get("commitment") not in FIRM_COMMITMENTS:
        miss.append("commitment")
    if not re.fullmatch(r"[0-9a-f]{12}", str(o.get("principal_fp") or "")):
        miss.append("principal")
    if not _num(o.get("nodes")):
        miss.append("nodes")
    if not str(o.get("rfs_from") or "").strip():
        miss.append("rfs")
    if not (_num(o.get("price_min")) or _num(o.get("price_max")) or _num(o.get("price"))):
        miss.append("price_range")
    if not (str(o.get("interconnect") or "").strip() and len(str(o.get("specs") or "").strip()) >= 3):
        miss.append("specs")
    if not _num(o.get("term_months")):
        miss.append("term")
    return miss


def _fingerprint(s: str) -> str:
    import hashlib
    return hashlib.sha256(("bos-principal|" + str(s).strip().lower()).encode()).hexdigest()[:12] if s else ""


def _match_price(o: dict, side: str):
    """Bids match on the most they pay, offers on the least they take."""
    lo, hi, p = _num(o.get("price_min")), _num(o.get("price_max")), _num(o.get("price"))
    if side == "Bid":
        return hi or p or lo
    return lo or p or hi


def _coerce(payload: dict) -> dict:
    out = {}
    side = str(payload.get("side") or "").strip().title()
    if side == "Ask":
        side = "Offer"
    if side not in SIDES:
        raise ValueError("side must be Bid or Offer")
    out["side"] = side
    sku = _clean_text(payload.get("sku"), 60)
    if not sku:
        raise ValueError("chip / SKU is required")
    out["sku"] = sku
    for k in ("form_factor", "interconnect", "start", "valid_until", "rfs_from", "rfs_to"):
        out[k] = _clean_text(payload.get(k), 60)
    out["specs"] = _clean_text(payload.get("specs"), 400)
    # The end party never reaches the floor: the browser sends a fingerprint. If a plain name
    # arrives anyway (an old client, a script), hash it here and drop the name.
    fp = str(payload.get("principal_fp") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{12}", fp):
        fp = _fingerprint(payload.get("principal")) if str(payload.get("principal") or "").strip() else ""
    out["principal_fp"] = fp
    c = str(payload.get("commitment") or "")
    out["commitment"] = c if c in COMMITMENTS else ""
    out["region"] = macro_region(_clean_text(payload.get("region"), 60))   # region level only, ever
    for k in ("nodes", "gpus", "term_months", "price", "price_min", "price_max"):
        v = _num(payload.get(k))
        if v is not None and (v < 0 or v > 1e7):
            raise ValueError(f"{k} out of range")
        out[k] = v
    cur = str(payload.get("currency") or "USD").upper()[:3]
    out["currency"] = cur if re.fullmatch(r"[A-Z]{3}", cur) else "USD"
    if out["price_min"] and out["price_max"] and out["price_min"] > out["price_max"]:
        out["price_min"], out["price_max"] = out["price_max"], out["price_min"]
    if out["price"] is None and (out["price_min"] or out["price_max"]):
        out["price"] = out["price_max"] if side == "Bid" else out["price_min"]
    st = str(payload.get("status") or "Active").title()
    out["status"] = st if st in ("Active", "Indicative", "Filled", "Withdrawn") else "Active"
    if _BLOCK.search(json.dumps(out)):
        raise ValueError("not allowed")
    return out


def alias(tenant: str) -> str:
    """Stable pseudonym for a member, e.g. "M-7F3A". Keyed with the floor key so it can't be
    reversed from the slug."""
    import hashlib
    import hmac as _h
    k = _key() or b"bos-alias"
    return "M-" + _h.new(k, ("alias|" + str(tenant)).encode(), hashlib.sha256).hexdigest()[:4].upper()


def add_order(tenant: str, company: str, email: str, payload: dict, kind: str = "broker") -> dict:
    row = _coerce(payload)
    row["kind"] = kind if kind in ("broker", "supplier", "customer") else "broker"
    if row["side"] == "Offer":
        row["review"] = "pending"     # supply is shown to other members only after the operator's review
    cfg = load_config()
    with _locked():
        led = _ledger()
        mine = [o for o in led["orders"] if o.get("tenant") == tenant and o.get("status") in ("Active", "Indicative")]
        if len(mine) >= int(cfg.get("max_orders_per_broker", 200)):
            raise ValueError("too many open orders; withdraw some first")
        row.update({"id": "bx-" + secrets.token_hex(5), "tenant": tenant, "company": company,
                    "posted_by": email, "created_at": _now(), "updated_at": _now()})
        led["orders"].insert(0, row)
        led["rev"] = int(led.get("rev", 0)) + 1
        _atomic_write(LEDGER, led)
    return row


def update_order(tenant: str | None, oid: str, payload: dict, admin: bool = False) -> dict:
    with _locked():
        led = _ledger()
        for i, o in enumerate(led["orders"]):
            if o.get("id") == oid:
                if not admin and o.get("tenant") != tenant:
                    raise PermissionError("not your order")
                merged = {k: o.get(k) for k in FIELDS}
                merged.update({k: v for k, v in payload.items() if k in FIELDS})
                row = _coerce(merged)
                if not admin and row["side"] == "Offer" and row.get("status") in ("Active", "Indicative") and \
                        any(row.get(k) != o.get(k) for k in REVIEW_FIELDS):
                    o["review"] = "pending"
                o.update(row)
                o["updated_at"] = _now()
                led["orders"][i] = o
                led["rev"] = int(led.get("rev", 0)) + 1
                _atomic_write(LEDGER, led)
                return o
    raise KeyError("no such order")


# A member's offer is supply the host would be showing: it waits until the operator has checked it (2026-12-14).
REVIEW_FIELDS = ("sku", "form_factor", "interconnect", "nodes", "gpus", "region", "term_months", "start",
                 "price", "price_min", "price_max", "rfs_from", "rfs_to", "specs")


def pending_review() -> list[dict]:
    return [o for o in _ledger()["orders"] if o.get("review") == "pending" and o.get("status") in ("Active", "Indicative")]


def set_review(oid: str, ok: bool, note: str = "") -> dict:
    with _locked():
        led = _ledger()
        for o in led["orders"]:
            if o.get("id") == oid:
                o["review"] = "approved" if ok else "rejected"
                o["review_note"] = _clean_text(note, 200)
                o["reviewed_at"] = _now()
                led["rev"] = int(led.get("rev", 0)) + 1
                _atomic_write(LEDGER, led)
                return o
    raise KeyError("no such order")


def delete_order(tenant: str | None, oid: str, admin: bool = False) -> None:
    with _locked():
        led = _ledger()
        keep = []
        hit = False
        for o in led["orders"]:
            if o.get("id") == oid:
                if not admin and o.get("tenant") != tenant:
                    raise PermissionError("not your order")
                hit = True
                continue
            keep.append(o)
        if not hit:
            raise KeyError("no such order")
        led["orders"] = keep
        led["rev"] = int(led.get("rev", 0)) + 1
        _atomic_write(LEDGER, led)


def _broker_rows(viewer_tenant: str | None, admin: bool) -> list[dict]:
    rows = []
    for o in _ledger()["orders"]:
        if o.get("status") not in ("Active", "Indicative") and not (admin or o.get("tenant") == viewer_tenant):
            continue
        mine = viewer_tenant is not None and o.get("tenant") == viewer_tenant
        if o.get("review") in ("pending", "rejected") and not (admin or mine):
            continue                  # a member's offer waits for the host desk's review before others see it
        r = {k: o.get(k) for k in ("id", "side", "status", "sku", "form_factor", "interconnect", "nodes", "gpus",
                                   "term_months", "start", "price", "currency", "updated_at", "created_at",
                                   "valid_until", "commitment", "rfs_from", "rfs_to", "price_min", "price_max", "specs")}
        r["origin"] = "broker"
        r["kind"] = o.get("kind") or "broker"
        r["review"] = o.get("review") or ""
        r["review_note"] = o.get("review_note") or "" if (mine or admin) else ""
        r["missing"] = qualification(o)
        r["firm"] = not r["missing"]
        # the end party is never disclosed: its owner sees it, the host sees only a fingerprint for disputes
        r["principal_on_file"] = bool(o.get("principal_fp"))
        if mine or admin:
            r["principal_fp"] = o.get("principal_fp") or ""
        r["chip"] = chip_family(o.get("sku"))
        r["region"] = macro_region(o.get("region"))
        r["region_macro"] = r["region"]
        r["alias"] = alias(o.get("tenant"))
        if r.get("gpus") is None and r.get("nodes"):
            r["gpus"] = _gpus(o)
        r["mine"] = mine
        if mine or admin:
            r["company"] = o.get("company") or ""
            r["posted_by"] = o.get("posted_by") or ""
            r["tenant"] = o.get("tenant") or ""
        rows.append(r)
    return rows


# ---- matching --------------------------------------------------------------------------------
def _region_ok(a: str, b: str) -> bool:
    if not a or not b or "Global" in (a + b):
        return True
    return bool(set(a.split(" / ")) & set(b.split(" / ")))


def match(orders: list[dict]) -> list[dict]:
    bids = [o for o in orders if o["side"] == "Bid" and o.get("status") in ("Active", "Indicative")]
    offers = [o for o in orders if o["side"] == "Offer" and o.get("status") in ("Active", "Indicative")
              and o.get("review") not in ("pending", "rejected")]
    out = []
    for b in bids:
        for f in offers:
            if b["chip"] != f["chip"] or b["chip"] == "?":
                continue
            if b.get("origin") == f.get("origin") == "scd":
                continue                      # the host's own internal crosses live in its own desk
            if b.get("tenant") and b.get("tenant") == f.get("tenant"):
                continue
            rb, rf = b.get("region_macro", b.get("region", "")), f.get("region_macro", f.get("region", ""))
            if not _region_ok(rb, rf):
                continue
            bp, fp = _match_price(b, "Bid"), _match_price(f, "Offer")
            if bp and fp:
                if bp >= fp:
                    kind = "cross"
                elif (fp - bp) / fp <= NEAR:
                    kind = "near"
                else:
                    continue
                spread = round(bp - fp, 4)
            else:
                kind, spread = "open", None   # one side unpriced: worth a call
            tb, tf = b.get("term_months"), f.get("term_months")
            term_ok = not tb or not tf or tf >= tb or abs(tf - tb) <= 3
            qb, qf = b.get("gpus"), f.get("gpus")
            qty = None if not qb or not qf else round(min(qb, qf) / max(qb, qf), 2)
            score = {"cross": 3, "near": 2, "open": 1}[kind] + (0.5 if term_ok else 0) + (qty or 0.3)
            firm = bool(b.get("firm") and f.get("firm"))
            score += 1 if firm else 0
            out.append({"bid": b["id"], "offer": f["id"], "chip": b["chip"], "kind": kind, "spread": spread,
                        "term_ok": term_ok, "qty_fit": qty, "firm": firm, "score": round(score, 2)})
    out.sort(key=lambda m: -m["score"])
    return out[:200]


def view(viewer_tenant: str | None, admin: bool = False) -> dict:
    """The floor as one viewer sees it. viewer_tenant=None + admin=True is the host desk's own view."""
    cfg = load_config()
    scd = _scd_rows(cfg)
    for r in scd:
        r["region_macro"] = r["region"]
        r["kind"] = "desk"
        r["missing"] = qualification(r)
        r["firm"] = False if r["missing"] else True
        r["mine"] = admin
        if not admin:
            r.pop("src_id", None)
    brk = _broker_rows(viewer_tenant, admin)
    orders = scd + brk
    matches = match(orders)
    if not admin:
        # a broker only sees matches that involve its own orders (never the host × another broker)
        ids = {o["id"] for o in orders if o.get("mine") and o.get("origin") == "broker"}
        matches = [m for m in matches if m["bid"] in ids or m["offer"] in ids]
        for o in orders:
            o.pop("tenant", None)
    for o in orders:
        if o.get("origin") == "scd":
            o["label"] = HOST_LABEL
        elif o.get("mine") and not admin:
            o["label"] = "You"
        else:
            kind = {"supplier": "Supplier", "customer": "Customer"}.get(o.get("kind"), "Broker")
            o["label"] = f'{o.get("company")} ({o.get("alias")})' if admin else f'{kind} {o.get("alias")}'
        if not admin and o.get("origin") == "broker" and not o.get("mine"):
            o.pop("principal_fp", None)
        o.pop("region_macro", None) if not admin else None
    return {"ok": True, "asof": _now(), "orders": orders, "matches": matches,
            "criteria": CRITERIA, "commitments": COMMITMENTS,
            "share_scd_book": cfg.get("share_scd_book", True), "hidden_ids": cfg.get("hidden_ids", []) if admin else []}


def set_hidden(scd_order_id: str, hidden: bool) -> list:
    cfg = load_config()
    ids = [i for i in (cfg.get("hidden_ids") or []) if i != scd_order_id]
    if hidden:
        ids.append(scd_order_id)
    cfg["hidden_ids"] = ids
    save_config(cfg)
    return ids


# ---- pricing reference -----------------------------------------------------------------------
# Rule-of-thumb term ladder (discount vs on-demand), from the desk's market reference.
TERM_LADDER = [
    {"term": "On-demand", "months": 0, "disc_lo": 0.0, "disc_hi": 0.0},
    {"term": "1-3 months", "months": 3, "disc_lo": 0.20, "disc_hi": 0.40},
    {"term": "6 months", "months": 6, "disc_lo": 0.25, "disc_hi": 0.40},
    {"term": "12 months", "months": 12, "disc_lo": 0.25, "disc_hi": 0.45},
    {"term": "24 months", "months": 24, "disc_lo": 0.35, "disc_hi": 0.50},
    {"term": "36 months", "months": 36, "disc_lo": 0.45, "disc_hi": 0.60},
]


def pricing_reference() -> dict:
    """Public reference prices (the same figures GetDeploying CC BY
    + Silicon Data + Polymarket implied forwards) plus the term ladder brokers price from."""
    try:
        mf = json.loads(MARKET_FULL.read_text())
    except Exception:
        mf = {"groups": [], "as_of": "", "note": ""}
    chips: dict[str, dict] = {}
    for g in mf.get("groups", []):
        title = g.get("title", "")
        for it in g.get("items", []):
            lab = str(it.get("label", ""))
            fam = chip_family(lab)
            if fam == "?":
                continue
            v = _num(it.get("value"))
            c = chips.setdefault(fam, {"chip": fam})
            if title.startswith("On-demand"):
                c["on_demand"] = v
            elif title.startswith("1-yr"):
                c["reserved_1y"] = v
            elif "rental ind" in title.lower():
                c.setdefault("index", v)
                c["index_label"] = f"{g.get('source', '')} {lab}".strip()
            elif "forward" in title.lower():
                c["forward"] = dict(zip(g.get("cols") or [], [_num(x) for x in it.get("values") or []]))
                c["curve"] = it.get("curve") or {}
    # live desk-local metrics (B300 on-demand median etc.) fill gaps
    try:
        mm = json.loads((MARKET_FULL.parent / "market_metrics.json").read_text()).get("metrics", {})
        b3 = _num((mm.get("b300_od_median") or {}).get("value"))
        if b3 and "B300" in chips and not chips["B300"].get("index"):
            chips["B300"]["index"], chips["B300"]["index_label"] = b3, "B300 median on-demand"
    except Exception:
        pass
    order = ["GB300", "B300", "B200", "H200", "H100"]
    rows = sorted(chips.values(), key=lambda c: order.index(c["chip"]) if c["chip"] in order else 99)
    sources = [{"title": g.get("title"), "source": g.get("source"), "url": g.get("url")} for g in mf.get("groups", [])]
    return {"ok": True, "as_of": mf.get("as_of", ""), "note": mf.get("note", ""), "chips": rows,
            "term_ladder": TERM_LADDER, "sources": sources, "hours_per_month": 730}


def market_files() -> tuple[bytes, bytes]:
    """the host desk's market feed for the Market tab (no excluded-source values)."""
    a = MARKET_FULL.parent
    try:
        m = json.loads((a / "market_metrics.json").read_text())
        m["metrics"] = {k: v for k, v in (m.get("metrics") or {}).items()
                        if "excluded-source" not in json.dumps(v).lower()}
        mb = json.dumps(m).encode()
    except Exception:
        mb = b'{"metrics":{}}'
    try:
        hb = b"\n".join(l for l in (a / "market_history.jsonl").read_bytes().splitlines()
                        if b"excluded-source" not in l.lower())
    except Exception:
        hb = b""
    return mb, hb


if __name__ == "__main__":       # quick look: python3 server/floor.py
    v = view(None, admin=True)
    print(len(v["orders"]), "orders,", len(v["matches"]), "matches")
    for m in v["matches"][:8]:
        print(" ", m)
    print(json.dumps(pricing_reference()["chips"], indent=1)[:1200])

#!/usr/bin/env python3
"""order_book_overview.py: One Slack post that always shows the current book, edited in place.
"""
import hashlib
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bos_config as C
import desk_api
import felix_catalog as cat

BOOK_URL = C.PUBLIC_URL + "/book"
STATE_F = C.DATA / "felix" / "order_book_overview.json"
NEW_HOURS = 24

SUPPLY_GATE = ("gate_agreement", "gate_po", "gate_dc", "gate_signoff", "gate_msa")


def _load():
    try:
        return json.loads(STATE_F.read_text())
    except Exception:
        return {}


def _save(s):
    STATE_F.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_F.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(STATE_F)


def _name(o):
    c = str(o.get("company") or "?").strip()
    return c.split(" (")[0].split(" - ")[0].strip() or c


def _pinned(o):
    try:
        import order_book
        return order_book.pinned(o)
    except Exception:
        return False


def _line(o, new):
    bits = [("🆕 " if new else "") + f"*{_name(o)}*", cat.summary(o) or (o.get("sku") or "")]
    p = str(o.get("price") or "").strip()
    if p:
        bits.append(("$" if (o.get("currency") or "USD") == "USD" and not p.startswith("$") else "") + p)
    r = str(o.get("region") or "").split(" (")[0].strip()
    if r:
        bits.append(r)
    miss = cat.missing(o, 1)
    if miss:
        labels = [(cat.entry(o.get("side"), k) or {"label": k})["label"].lower() for k in miss]
        bits.append("_open: " + ", ".join(labels[:4]) + (" …" if len(labels) > 4 else "") + "_")
    if o.get("side") != "Bid":
        n = sum(bool(o.get(g)) for g in SUPPLY_GATE)
        bits.append("✅ gate 5/5 · quotable" if n == len(SUPPLY_GATE) else f"⛔ gate {n}/5 · not quotable")
    return "• " + " · ".join(b for b in bits if b) + (" 📌" if _pinned(o) else "") + f"  `{o.get('id')}`"


def build(state=None, seen=None, t=None, base=None):
    t = t or time.time()
    base = base or t
    state = state or desk_api.get_state()
    orders = [o for o in state.get("orders") or [] if isinstance(o, dict)]
    act = [o for o in orders if o.get("status") == "Active"]
    ind = sum(1 for o in orders if o.get("status") == "Indicative")
    seen = {k: v for k, v in (seen or {}).items() if any(o.get("id") == k for o in act)}
    for o in act:
        seen.setdefault(o.get("id"), t)
    bids = sorted((o for o in act if o.get("side") == "Bid"), key=lambda o: _name(o).lower())
    offers = sorted((o for o in act if o.get("side") != "Bid"), key=lambda o: _name(o).lower())
    is_new = lambda o: seen.get(o.get("id"), base) > base and t - seen.get(o.get("id"), t) < NEW_HOURS * 3600
    out = [f"*Order book* · {len(act)} active · {len(bids)} bids · {len(offers)} offers · <{BOOK_URL}|open in DealDesk>",
           f"_{ind} indicative not shown · 🆕 = in the book since less than {NEW_HOURS} h · 📌 = set Active by you_", ""]
    out.append(f"*Bids (buyers) · {len(bids)}*")
    out += [_line(o, is_new(o)) for o in bids] or ["• none"]
    out.append("")
    out.append(f"*Offers (supply) · {len(offers)}*")
    out += [_line(o, is_new(o)) for o in offers] or ["• none"]
    return "\n".join(out)[:39000], seen


def update(new=False, dry=False):
    import felix as F
    s = _load()
    s.setdefault("base", time.time())
    text, seen = build(seen=s.get("seen"), base=s["base"])
    digest = hashlib.sha256(text.encode()).hexdigest()
    s["seen"] = seen
    stamp = time.strftime("%d %b %H:%M", time.localtime())
    full = text + f"\n\n_updated {stamp}_"
    if dry:
        print(full)
        return "dry"
    if not new and s.get("ts") and s.get("digest") == digest:
        _save(s)
        return "unchanged"
    sl = F.Slack("bot")
    if s.get("ts") and not new:
        r = sl.api("chat.update", post=True, channel=F.BOOK, ts=s["ts"], text=full)
        if r.get("ok"):
            s["digest"] = digest
            _save(s)
            return "edited"
        if r.get("error") not in ("message_not_found", "cant_update_message", "edit_window_closed"):
            _save(s)
            return f"edit failed: {r.get('error')}"
    r = sl.post(F.BOOK, full)
    if not r.get("ok"):
        _save(s)
        return f"post failed: {r.get('error')}"
    old = s.get("ts")
    s.update(ts=r["ts"], digest=digest)
    _save(s)
    sl.api("pins.add", post=True, channel=F.BOOK, timestamp=r["ts"])
    if old and old != r["ts"]:
        sl.api("pins.remove", post=True, channel=F.BOOK, timestamp=old)
    return "posted and pinned"


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "show"
    if cmd == "show":
        s = _load()
        print(build(seen=s.get("seen"), base=s.get("base"))[0])
        return 0
    if cmd == "update":
        print("ORDER_BOOK_OVERVIEW: " + update(new="--new" in argv, dry="--dry" in argv))
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())

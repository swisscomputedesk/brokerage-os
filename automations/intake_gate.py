#!/usr/bin/env python3
"""intake_gate.py: Decides what may become an order: a real party, a real size, a real chip, not a duplicate, not our own message.
"""
import datetime, json, os, re, sys, time
import bos_config as C
from pathlib import Path

STATE_FILE = C.DATA / "state" / "state.json"
DECISIONS = Path(os.environ.get("INTAKE_DECISIONS") or
                 C.DATA / "inbound" / "decisions.jsonl")


SKU_FAMILIES = ["gb300", "gb200", "b300", "b200", "b100", "h200", "h100", "h20",
                "a100", "l40s", "l40", "mi355x", "mi355", "mi325x", "mi325", "mi300x",
                "mi300", "r200", "rubin", "rtx pro 6000", "rtx 6000", "rtx"]
ANON = re.compile(r"^\s*(supplier|buyer|client|offtaker)\s*-?\d+", re.I)
OWN_FIRM = C.OWN
OUR_CODE = re.compile(r"\b(suppl?i?er|buyer)\s*-?0\d\b", re.I)


HEDGE = re.compile(
    r"\b(inquiry only|price inquiry|pricing inquiry|not a (firm|new)|not firm|"
    r"no firm|fragment|"
    r"status update|"
    r"side not stated|unclear (if|whether) this is a (bid|offer)|inquiry, not)",
    re.I)
SUFFIXES = ("technologycorporation", "corporation", "technologies", "technology",
            "research", "inference", "compute", "cloud", "labs", "group", "inc", "llc",
            "ltd", "gmbh", "ag", "sa", "ai", "io")
CHANNEL_NOISE = ("general", "random", "admin", "order-book")
LOOKBACK_DAYS = 60


def norm(name):
    s = re.sub(r"\(.*?\)", "", (name or "").lower())
    s = re.sub(r"[^a-z0-9]", "", s)
    for suf in SUFFIXES:
        if s.endswith(suf) and len(s) - len(suf) >= 3:
            s = s[:-len(suf)]
    return s


def same_company(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return False
    return a == b or (min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a)))


def sku_families(sku):
    s = (sku or "").lower()
    out = set()
    for f in SKU_FAMILIES:
        if f in s:
            out.add(f)
            s = s.replace(f, " ")
    return out


def _num(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def gpu_range(row):
    for key, mult in (("quantity", 1), ("nodes", 8)):
        nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(row.get(key) or "").replace(",", ""))]
        if nums:
            return min(nums) * mult, max(nums) * mult
    return None


def overlaps(a, b, tol=0.25):
    if not a or not b:
        return True
    return a[0] * (1 - tol) <= b[1] and b[0] * (1 - tol) <= a[1]


def _looks_anonymised(v):
    return bool(re.match(r"(?i)^(buyer|supplier|seller|client|customer|party)[\s_-]*\d", str(v or "").strip()))


def _blank(v):
    return v is None or str(v).strip().lower() in ("", "?", "-", "—", "tbd", "n/a", "none")


def _known_names(state):
    names = []
    for a in state.get("accounts", []):
        names.append(a.get("name"))
    for b in state.get("brokers", []):
        names.append(b.get("name"))
        names += b.get("aliases") or []
    for d in state.get("deals", []):
        names += [d.get("customer"), d.get("supplier")]
    return [n for n in names if n and not ANON.match(n)]


def channel_company(state, channel):
    ch = (channel or "").lstrip("#").lower()
    if not ch.endswith(C.CHANNEL_SUFFIX) or ch in CHANNEL_NOISE:
        return ""
    return _resolve(state, ch[:-4])


PUBLIC_MAIL = ("gmail", "googlemail", "yahoo", "outlook", "hotmail", "icloud", "proton", "protonmail", "gmx", "web")


def email_company(state, addr):
    dom = (addr or "").rsplit("@", 1)[-1].lower()
    stem = dom.split(".")[0] if "." in dom else ""
    if not stem or stem in PUBLIC_MAIL or stem == C.OWN_STEM:
        return ""
    return _resolve(state, stem)


def _resolve(state, slug):
    slug = re.sub(r"[^a-z0-9]", "", (slug or "").lower())
    if len(slug) < 3:
        return ""
    for n in _known_names(state):
        k = re.sub(r"[^a-z0-9]", "", n.lower())
        if k == slug or (len(slug) >= 4 and k.startswith(slug)):
            return n
    for c in state.get("companies", []):
        n = c.get("company") or ""
        if re.sub(r"[^a-z0-9]", "", n.lower()) == slug:
            return n
    return ""


def _recent(ts):
    if not ts:
        return True
    try:
        d = datetime.date.fromisoformat(str(ts)[:10])
    except ValueError:
        return True
    return (datetime.date.today() - d).days <= LOOKBACK_DAYS


DEAD_STATUS = ("expired", "traded", "cancelled", "canceled", "lost", "closed", "filled")


def reference_pool(state):
    pool = []
    for o in state.get("orders", []):
        if str(o.get("status") or "").lower() in DEAD_STATUS:
            continue
        pool.append((("Intake " if o.get("intake") else "book ") + o.get("id", "?"),
                     [o.get("company")], o.get("sku"), gpu_range(o),
                     {"coll": "orders", "id": o.get("id"), "status": o.get("status")},
                     o.get("side") or ""))
    for d in state.get("deals", []):
        if d.get("stage") == "Closed Lost":
            continue
        label = f"deal {d.get('id')} ({d.get('customer') or d.get('supplier')})"
        pool.append((label, [d.get("customer")], d.get("sku"), gpu_range(d), None, "Bid"))
        pool.append((label, [d.get("supplier")], d.get("sku"), gpu_range(d), None, "Offer"))
    for l in state.get("demand_leads", []):
        if l.get("status") == "open" or _recent(l.get("dropped_at")):
            pool.append((f"demand lead {l.get('id')}" + (" (dropped)" if l.get("status") != "open" else ""),
                         [l.get("company")], l.get("sku"), gpu_range(l),
                         {"coll": "demand_leads", "id": l.get("id"), "status": "open"}
                         if l.get("status") == "open" else None, l.get("side") or "Bid"))
    for a in state.get("archive", []):
        r = a.get("record") or {}
        if a.get("collection") == "orders" and _recent(a.get("deletedAt")):
            pool.append((f"archived {r.get('id', '?')}", [r.get("company")], r.get("sku"), gpu_range(r), None,
                         r.get("side") or ""))
    return pool


def find_duplicate_entry(row, pool):
    fam = sku_families(row.get("sku"))
    rng = gpu_range(row)
    side = row.get("side") or ""
    hits = []
    for entry in pool:
        label, companies, sku, prng = entry[:4]
        eside = entry[5] if len(entry) > 5 else ""
        if side and eside and side != eside:
            continue
        if not any(same_company(row.get("company"), c) for c in companies):
            continue
        pfam = sku_families(sku)
        if fam and pfam and not (fam & pfam):
            continue
        if overlaps(rng, prng):
            hits.append(entry)
    if not hits:
        return None
    return next((h for h in hits if len(h) > 4 and h[4]), hits[0])


def find_duplicate(row, pool):
    e = find_duplicate_entry(row, pool)
    return e[0] if e else ""


UPDATE_KEYS = ("price", "availability", "quantity", "nodes", "term_months")
FILL_KEYS = ("region", "interconnect", "payment_terms", "tenancy", "contact", "fee")


def _same(key, a, b):
    if key in ("price", "fee", "term_months"):
        x, y = _num(a), _num(b)
        if x is not None and y is not None:
            return abs(x - y) < 1e-6
    if key in ("quantity", "nodes"):
        ra = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", str(a or "").replace(",", ""))]
        rb = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", str(b or "").replace(",", ""))]
        if ra and rb:
            return (min(ra), max(ra)) == (min(rb), max(rb))
    return re.sub(r"\s+", " ", str(a or "")).strip().lower() == re.sub(r"\s+", " ", str(b or "")).strip().lower()


def updates_for(row, existing, said_on=""):
    if said_on:
        dates = [str(existing.get(k) or "")[:10] for k in ("quoted", "updated", "updated_at")]
        last = max((d for d in dates if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)), default="")
        if last and said_on < last:
            return {}
    out = {}
    for k in UPDATE_KEYS:
        v = row.get(k)
        if _blank(v) or _same(k, v, existing.get(k)):
            continue
        out[k] = str(v)
    if "quantity" in out and "nodes" not in out and not _blank(existing.get("nodes")) and _blank(row.get("nodes")):
        q = _num(out["quantity"])
        if q and q % 8 == 0:
            out["nodes"] = str(int(q // 8))
        else:
            out["nodes"] = ""


    size = {k: out.pop(k) for k in ("nodes", "quantity") if k in out}
    if size and not _blank(existing.get("nodes") or existing.get("quantity")):
        if not out:
            return {"_size_review": f"size {existing.get('nodes') or existing.get('quantity')} -> "
                                    f"{size.get('nodes') or size.get('quantity')}"}
    elif size:
        out.update(size)
    if not out:
        return {}
    for k in FILL_KEYS:
        if not _blank(row.get(k)) and _blank(existing.get(k)):
            out[k] = str(row[k])
    if not _blank(row.get("quoted")):
        out["quoted"] = row["quoted"]
    return out


DISPOSITIONS = ("order", "updated", "lead", "held", "not_commercial", "error")


def record_decision(source, msg_id, disposition, reason="", sender="", text="", permalink="",
                    party="", ref="", channel="", thread="", company="", **extra):
    disp = str(disposition or "").strip()
    head, _, tail = disp.partition(" ")
    if head in DISPOSITIONS:
        disp, ref = head, ref or tail.strip()
    party = company or party or ""
    if not party and source == "slack" and channel.lstrip("#").endswith(C.CHANNEL_SUFFIX):
        party = channel.lstrip("#")[:-4]
    ids = [f"{'slack' if source == 'slack' else 'mail'}:{msg_id}"] if msg_id else []
    ids += [x for x in extra.pop("msg_ids", []) if x]
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "source": source,
           "msg_id": msg_id, "permalink": permalink, "party": party, "sender": sender,
           "text": (text or "")[:500], "disposition": disp, "ref": ref, "reason": reason,
           "msg_ids": ids, "channel": channel, "thread": thread}
    row.update({k: v for k, v in extra.items() if v not in (None, "")})
    try:
        DECISIONS.parent.mkdir(parents=True, exist_ok=True)
        with open(DECISIONS, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"[intake_gate] could not write {DECISIONS}: {e}", file=sys.stderr)
    return row


NODE_RANGE = re.compile(r"\b(\d{1,4})(?:\s*(?:-|–|to)\s*(\d{1,4}))?\s*(?:nodes|servers)\b", re.I)


def fill_count(row):
    if gpu_range(row):
        return
    m = NODE_RANGE.search(row.get("comment") or "")
    if m:
        lo, hi = m.group(1), m.group(2) or m.group(1)
        row["nodes"] = lo if lo == hi else f"{lo}-{hi}"
        row["quantity"] = str(int(lo) * 8) if lo == hi else f"{int(lo) * 8}-{int(hi) * 8}"


def merge_alternatives(rows):
    out = []
    for r in rows:
        twin = next((o for o in out if o.get("side") == r.get("side")
                     and norm(o.get("company")) == norm(r.get("company"))
                     and gpu_range(o) == gpu_range(r)
                     and (sku_families(o.get("sku")) == sku_families(r.get("sku"))
                          or (o.get("side") == "Bid" and o.get("availability") == r.get("availability")))),
                    None)
        if twin is None:
            out.append(dict(r))
            continue
        if r.get("sku") and r["sku"] not in (twin.get("sku") or ""):
            twin["sku"] = f"{twin['sku']} / {r['sku']}" if twin.get("sku") else r["sku"]
        extra = " · ".join(str(x) for x in (r.get("price") and f"${r['price']}",
                                             r.get("term_months") and f"{r['term_months']}m") if x)
        if extra:
            twin["comment"] = (twin.get("comment", "") + f" · alt: {extra}").lstrip(" ·")
    return out


def inherit_class(row, state):
    if sku_families(row.get("sku")) or not gpu_range(row) or _blank(row.get("company")):
        return
    fams, ids = set(), []
    for o in state.get("orders", []):
        if (o.get("side") == row.get("side") and same_company(o.get("company"), row.get("company"))
                and str(o.get("status") or "").lower() not in DEAD_STATUS):
            fams |= sku_families(o.get("sku"))
            ids.append(o.get("id"))
    if len(fams) == 1:
        fam = fams.pop()
        row["sku"] = fam.upper() if fam.islower() and " " not in fam else fam.title()
        note = f"GPU class from {', '.join(i for i in ids[:3] if i)}"
        row["comment"] = (str(row["comment"]) + " · " + note) if row.get("comment") else note


def _check(row, pool, lead_ok=False, trusted=False):
    if _blank(row.get("company")) and not trusted:
        return "no counterparty", None
    if ANON.match(str(row.get("company"))):
        return "anonymised code (our own material)", None
    if OWN_FIRM.search(str(row.get("company") or "")):
        return "our own firm as counterparty", None
    fam = sku_families(row.get("sku"))
    rng = gpu_range(row)
    if not trusted:
        if lead_ok:
            if not fam and not rng:
                return "no GPU class and no size", None
        else:
            if not fam:
                return "no GPU class", None
            if not rng:
                return "no GPU / node count", None
        if HEDGE.search(row.get("comment") or ""):
            return "not a firm ask (" + HEDGE.search(row["comment"]).group(0).lower() + ")", None
        if OUR_CODE.search(row.get("comment") or ""):
            return "reply about our own anonymised supply", None
    dup = find_duplicate_entry(row, pool)
    if dup:
        return "duplicate of " + dup[0], dup
    return "", None


def check(row, pool, lead_ok=False, trusted=False):
    return _check(row, pool, lead_ok=lead_ok, trusted=trusted)[0]


def _find(state, ref):
    return next((r for r in state.get(ref["coll"]) or [] if r.get("id") == ref["id"]), None)


def apply(rows, state, default_company="", split=None, log=print, tag="intake", trusted=False,
          result=None, channel_owner="", said_on=""):
    import demand_leads
    split = split or demand_leads.split
    result = result if result is not None else {}
    result.setdefault("held", [])
    result.setdefault("updates", [])
    for r in rows:
        if _blank(r.get("company")) and default_company:
            r["company"] = default_company
        elif channel_owner and not _resolve(state, r.get("company")) \
                and not _looks_anonymised(r.get("company")):


            log(f"[{tag}] company {r.get('company')!r} unknown → {channel_owner} (channel owner)")
            r["comment"] = (f"{r.get('comment') or ''} · parser named '{r.get('company')}'").strip(" ·")
            r["company"] = channel_owner
        fill_count(r)
        inherit_class(r, state)
    rows = merge_alternatives(rows)
    pool = reference_pool(state)
    book, leads = split(rows)
    keep_b, keep_l = [], []
    for r, is_lead, keep in [(r, False, keep_b) for r in book] + [(r, True, keep_l) for r in leads]:
        if said_on and re.fullmatch(r"\d{4}-\d{2}-\d{2}", said_on):
            r["quoted"] = said_on
        why, dup = _check(r, pool, lead_ok=True, trusted=trusted)
        what = f"{r.get('side')} {r.get('company') or '?'} {r.get('sku') or '?'} {r.get('quantity') or r.get('nodes') or '?'}"
        if why and dup and len(dup) > 4 and dup[4]:
            existing = _find(state, dup[4])
            fields = updates_for(r, existing, said_on) if existing is not None else {}
            if fields.get("_size_review"):
                why += f" (size change to review: {fields['_size_review']})"
                fields = {}
            if fields:
                log(f"[{tag}] update {dup[4]['id']} from {what}: {fields}")
                result["updates"].append((r, dup[4], fields, dup[0]))
                continue
            why += " (no new price, date, size or term)"
        if why:
            log(f"[{tag}] held back {what}: {why}")
            m = re.search(r"\b(?:O|DL|D)-[A-Z0-9]{4,}", dup[0]) if dup else None
            result["held"].append((r, why, m.group(0) if m else ""))
            continue
        keep.append(r)
        pool.append(("this run", [r.get("company")], r.get("sku"), gpu_range(r), None, r.get("side") or ""))
    return keep_b, keep_l


def _channel(src):
    m = re.match(r"slack: (#[\w-]+)", src or "")
    return m.group(1) if m else ""


def evaluate():
    import demand_leads
    st = json.loads(STATE_FILE.read_text())
    rejected = [a["record"] for a in st.get("archive", [])
                if a.get("collection") == "orders" and (a.get("record") or {}).get("intake")]
    dropped = list(st.get("demand_leads", []))
    rej_ids = {r.get("id") for r in rejected} | {l.get("order_id") for l in dropped} | {l.get("id") for l in dropped}


    base = dict(st, archive=[a for a in st["archive"] if (a.get("record") or {}).get("id") not in rej_ids],
                demand_leads=[])
    pool = reference_pool(base)

    def judge(r, pool):
        r = dict(r)
        own = sum(1 for s in [C.OWNER] if (r.get("source") or "").endswith("— " + s))
        if own:
            return "authored by the owner"
        if _blank(r.get("company")):
            r["company"] = channel_company(st, _channel(r.get("source"))) or ""
        fill_count(r)
        b, l = demand_leads.split([r])
        return check((b or l)[0], pool, lead_ok=bool(l))

    from collections import Counter
    for name, rows in (("archived intake (88)", rejected), ("dropped demand leads", dropped)):
        reasons = Counter()
        passed = []
        for r in rows:
            why = judge(r, pool)
            reasons[re.sub(r" \(.*|of .*", "", why) or "PASS"] += 1
            if not why:
                passed.append(r)
        print(f"\n{name}: {len(rows)} rows, still captured: {len(passed)}")
        for k, v in reasons.most_common():
            print(f"  {v:3d}  {k}")
        for r in passed:
            print("   pass:", r.get("source"), "|", r.get("company"), r.get("sku"), r.get("quantity"), "|", (r.get("comment") or "")[:70])

    print("\nbook orders as fresh captures (rules only, no duplicate check against themselves):")
    ok = 0
    for o in st.get("orders", []):
        b, l = demand_leads.split([dict(o)])
        why = check((b or l)[0], [], lead_ok=bool(l))
        ok += not why
        print(f"  {'PASS' if not why else 'hold'} {'lead' if l else 'book'} {o.get('id')} {o.get('company')} {o.get('sku')} {o.get('quantity')} {why}")
    print(f"  {ok}/{len(st.get('orders', []))} pass")


if __name__ == "__main__":
    if "--eval" in sys.argv:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        evaluate()
    else:
        print(__doc__)

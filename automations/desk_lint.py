#!/usr/bin/env python3
"""desk_lint.py: Checks the board against itself: stale stages, missing values, contradictions, changes without a reason.
"""
import datetime as dt
import hashlib
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bos_config as C
sys.path.insert(0, str(HERE.parent / "server"))
import desk_api
import floor as X
import journal

HOME = Path.home()
STATE_F = C.DATA / "state" / "desk_lint.json"
CHANGES = C.DATA / "logs" / "changes.jsonl"
ACTIVITY = C.DATA / "state" / "conversation_activity.json"
PUBLISH_MAP = HERE.parent / "data" / "capacity" / "publish_map.json"
ADMIN = C.channel("admin")
BY = "desk_lint"
CLOSED = ("Closed Lost", "Closed Won")
OPEN_ORDER = ("Active", "Indicative")
TBC = re.compile(r"^\s*(tbc|tbd|—|-|)\s*$", re.I)
TODAY = dt.date.today()


def norm_co(x):
    s = re.sub(r"\(.*?\)", "", str(x or "").lower())
    s = re.sub(r"\.(com|ai|at|io|xyz|net|co|ch|de|space|inc)\b", "", s)
    s = re.sub(r"\b(inc|ltd|gmbh|ag|llc|corp|sa)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def same_co(a, b):
    a, b = norm_co(a), norm_co(b)
    return bool(a and b) and (a == b or (len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a))))


def days_since(s):
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(s or ""))
    if not m:
        return None
    try:
        return (TODAY - dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))).days
    except ValueError:
        return None


def last_contact():
    out = {}
    try:
        a = json.loads(ACTIVITY.read_text())
    except Exception:
        return out
    for m in list((a.get("messages") or {}).values()) + list(a.get("meetings") or []):
        k, d = norm_co(m.get("company")), str(m.get("date") or "")[:10]
        if k and d > out.get(k, ""):
            out[k] = d
    return out


def contact_days(contacts, company):
    best = None
    for k, d in contacts.items():
        if same_co(k, company):
            n = days_since(d)
            if n is not None and (best is None or n < best):
                best = n
    return best


def excluded_now():
    try:
        return sorted((json.loads(PUBLISH_MAP.read_text()) if PUBLISH_MAP.exists() else {}).get("excluded") or [])
    except Exception:
        return None


def load_mem():
    try:
        return json.loads(STATE_F.read_text())
    except Exception:
        return {}


GONE_ORDER = ("Expired", "Traded")
BUY_SIDE = ("Bid",)


def deal_proposals(state, mem):
    deals = {d.get("id"): d for d in state.get("deals") or [] if d.get("id")}
    orders = [o for o in state.get("orders") or [] if isinstance(o, dict)]
    live = {}
    for o in orders:
        if o.get("deal_id") and o.get("status") in OPEN_ORDER and not o.get("dup_of"):
            live.setdefault((o["deal_id"], "buy" if o.get("side") in BUY_SIDE else "sell"), []).append(o["id"])
    gone = [(o, o.get("status"), "") for o in orders
            if o.get("deal_id") and o.get("status") in GONE_ORDER and not o.get("dup_of")]
    for a in state.get("archive") or []:
        r = a.get("record") or {}
        if a.get("collection") == "orders" and r.get("deal_id") and not r.get("dup_of"):
            gone.append((r, "deleted", a.get("deletedAt") or ""))
    seen = set(mem.get("p2_seen") or [])
    out, keys = [], set()
    for o, how, when in gone:
        d = deals.get(o.get("deal_id"))
        if not d or d.get("stage") in CLOSED:
            continue
        side = "buy" if o.get("side") in BUY_SIDE else "sell"
        if live.get((d["id"], side)):
            continue
        k = f"P2:{d['id']}:{o.get('id')}:{how}"
        keys.add(k)
        if k in seen:
            continue
        last = ((o.get("history") or [{}])[-1] or {})
        said = (last.get("why") or "").strip()
        reason = f"{o.get('id')} {o.get('company')} ({o.get('side')}) left the book: " + (
            "deleted" if how == "deleted" else how) + (f" (\"{said[:160]}\", {last.get('by')})" if said else "")
        other = live.get((d["id"], "sell" if side == "buy" else "buy"))
        if side == "buy" or not other:
            fields = {"stage": "Closed Lost"}
            what = "the buyer side is gone" if side == "buy" else "both sides are gone"
        else:
            fields = {"stage": "Supply Match", "supplier": "TBD"}
            what = f"the supply side is gone, the buyer order {', '.join(other)} is still open"
        out.append({"coll": "deals", "id": d["id"], "company": d.get("dealname") or d.get("customer") or "",
                    "fields": fields, "src": f"order {o.get('id')}",
                    "why": f"{reason}. Deal {d['id']} is still {d.get('stage')}, {what}.",
                    "problem": "order left the book, deal still open", "p2_key": k})
    return out, keys


def plan(state, mem):
    repairs, findings = [], []
    deals = {d.get("id"): d for d in state.get("deals") or []}
    contacts = last_contact()
    book = [o for o in state.get("orders") or [] if not o.get("intake")]

    for o in book:
        oid, st, did = o.get("id"), o.get("status"), o.get("deal_id")
        d = deals.get(did) if did else None
        if did and d is None:
            repairs.append(("orders", oid, {"deal_id": ""},
                            f"Deal link removed: deal {did} no longer exists in the Deal Tracker.", f"deal {did}"))
            continue
        if d and d.get("stage") in CLOSED and st in OPEN_ORDER:
            from_deal = str(o.get("source") or "").startswith("Deal ")
            if from_deal and d["stage"] == "Closed Won":
                repairs.append(("orders", oid, {"status": "Traded", "hot": False},
                                f"Traded: this entry was created from deal {did} ({d.get('dealname')}), "
                                f"which is now Closed Won.", f"deal {did}"))
                continue


            findings.append({"k": f"F3:{oid}", "kind": "F3", "id": oid,
                             "text": f"{oid} {o.get('company')} ({st}) is linked to {did} "
                                     f"\"{d.get('dealname')}\", which is {d['stage']}. Still live?"})
        age, cd = X.age_days(o), contact_days(contacts, o.get("company"))
        open_deal = d is not None and d.get("stage") not in CLOSED
        if st == "Active" and age is not None and age > X.MAX_PUBLIC_AGE_DAYS and (cd is None or cd > 14):
            repairs.append(("orders", oid, {"status": "Indicative"},
                            f"Back to Indicative: last confirmed {age} days ago ({o.get('quoted')}) and "
                            + ("no contact on record" if cd is None else f"last contact {cd} days ago")
                            + " with " + str(o.get("company")) + ". Re-confirm to make it Active again.", ""))
        elif st == "Indicative" and age is not None and age > 75 and not open_deal and (cd is None or cd > 30):
            repairs.append(("orders", oid, {"status": "Expired", "hot": False},
                            f"Expired: indicative since {o.get('quoted')} ({age} days), no open deal and "
                            + ("no contact on record." if cd is None else f"no contact for {cd} days."), ""))
        if X.flag(o.get("public")) and st == "Active":
            miss = X.gate_missing(o)
            if miss:
                findings.append({"k": f"F1:{oid}", "kind": "F1", "id": oid,
                                 "text": f"{oid} {o.get('company')} {o.get('sku')} is ticked Public but held back "
                                         f"by the supply publish gate. Missing: {'; '.join(miss)}."})
            elif age is not None and 21 < age <= X.MAX_PUBLIC_AGE_DAYS:
                findings.append({"k": f"F2:{oid}:{o.get('quoted')}", "kind": "F2", "id": oid,
                                 "text": f"{oid} {o.get('company')} {o.get('sku')} is on the Counter, last confirmed "
                                         f"{age} days ago. It leaves the Counter at {X.MAX_PUBLIC_AGE_DAYS} days "
                                         f"unless the quoted date is refreshed."})


    excl, before = excluded_now(), mem.get("excluded")
    book_mode = bool((json.loads(PUBLISH_MAP.read_text()) if PUBLISH_MAP.exists() else {}).get("book_mode"))
    if excl is not None and before is not None and not book_mode:
        for prefix in sorted(set(excl) - set(before)):
            supplier = prefix.split(":")[0].strip()
            why = (f"Supply left the capacity sheet today ({prefix.strip()}). Supply publish gate: anything "
                   f"that leaves the sheet is out of the book the same day.")
            mine = [o for o in book if o.get("side") in ("Offer", "Ask") and o.get("status") in OPEN_ORDER
                    and same_co(o.get("company"), supplier)]
            still = [p for p in excl if p.split(":")[0].strip() == supplier]
            listed = [c for c in ((json.loads(PUBLISH_MAP.read_text()) if PUBLISH_MAP.exists() else {}).get("columns") or [])
                      if str(c.get("prefix", "")).split(":")[0].strip() == supplier]
            if listed:
                findings.append({"k": f"R5:{prefix}", "kind": "R5", "id": prefix,
                                 "text": f"{prefix.strip()} left the capacity sheet but {supplier} still lists other "
                                         f"clusters. Check its {len(mine)} open offer(s) by hand."})
                continue
            for o in mine:
                repairs.append(("orders", o["id"], {"status": "Expired", "public": "", "hot": False}, why,
                                "data/capacity/publish_map.json"))
            for d in deals.values():
                if d.get("stage") in ("Terms Alignment", "Negotiation") and same_co(d.get("supplier"), supplier):
                    repairs.append(("deals", d["id"], {"stage": "Supply Match", "supplier": "TBD"},
                                    why + f" Supplier was {d.get('supplier')}. Tell the buyer.",
                                    "data/capacity/publish_map.json"))
            _ = still


    cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        for line in CHANGES.read_text().splitlines()[-4000:]:
            e = json.loads(line)
            if e.get("at", "") >= cut and journal.unexplained(e) and e.get("coll") != "tasks":
                ch = "; ".join(f"{k} {v[0] or '—'} → {v[1] or '—'}" for k, v in (e.get("ch") or {}).items()
                               if k in journal.KEY_FIELDS or k in ("created", "deleted"))
                findings.append({"k": f"F4:{e.get('id')}:{e.get('rev')}", "kind": "F4", "id": e.get("id"),
                                 "text": f"{e.get('id')} {e.get('name')}: {ch} by {e.get('by')} with no reason."})
    except FileNotFoundError:
        pass


    for d in deals.values():
        if d.get("stage") in CLOSED:
            continue
        upd = days_since(d.get("updated_at"))
        cds = [c for c in (contact_days(contacts, d.get("customer")), contact_days(contacts, d.get("supplier")))
               if c is not None]
        if upd is not None and upd > 30 and (not cds or min(cds) > 30):
            findings.append({"k": f"F5:{d['id']}", "kind": "F5", "id": d["id"],
                             "text": f"{d['id']} {d.get('dealname')} ({d.get('stage')}): no change for {upd} days, "
                                     + ("no contact on record." if not cds else f"last contact {min(cds)} days ago.")})

    import order_book
    keep = []
    for r in repairs:
        coll, rid, fields, why, src = r
        o = desk_api.find(state, coll, rid) if coll == "orders" and "status" in fields else None
        if o is not None and order_book.pinned(o):
            findings.append({"k": f"P1:{rid}:{fields['status']}", "kind": "P1", "id": rid,
                             "text": f"{rid} {o.get('company')} is in the book on your word, so I left it. I would have "
                                     f"set it {fields['status']}: {why} `order-book unpin {rid}` lets the rules decide again."})
            continue
        keep.append(r)
    return keep, findings, excl


def apply(repairs):
    done = []

    def change(state):
        del done[:]
        for coll, rid, fields, why, src in repairs:
            item = desk_api.find(state, coll, rid)
            if not item:
                continue
            ch = desk_api.set_fields(item, fields, why=why, src=src, by=BY,
                                     note_field=desk_api.NOTE_FIELD[coll], tag=BY)
            if ch:
                done.append((coll, rid, item.get("dealname") or item.get("company") or "", ch, why))
        return bool(done)
    saved, rev = desk_api.update(change, by=BY, reason="consistency pass")
    return (done if saved else []), rev


def post_admin(text):
    tok = json.loads((C.SECRETS / "slack_tokens.json").read_text())["bot"]

    data = urllib.parse.urlencode({"channel": C.channel("dealdesk"), "text": text, "unfurl_links": "false"}).encode()
    req = urllib.request.Request("https://slack.com/api/chat.postMessage", data=data,
                                 headers={"Authorization": "Bearer " + tok})
    return json.load(urllib.request.urlopen(req, timeout=30)).get("ok")


LABEL = {"F1": "Held back by the supply publish gate", "F2": "About to age off the Counter",
         "F3": "Order on a closed deal", "F4": "Changed with no reason", "F5": "Deal gone quiet",
         "R5": "Left the capacity sheet"}


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    mem = load_mem()
    state = desk_api.get_state()
    repairs, findings, excl = plan(state, mem)
    props, p2_keys = deal_proposals(state, mem)
    if cmd in ("report", "dry"):
        for p in props:
            print(f"PROPOSE {p['id']} {p['fields']}  | {p['why']}")
        for coll, rid, fields, why, _ in repairs:
            print(f"REPAIR {coll} {rid} {fields}  | {why}")
        for f in findings:
            print(f"{f['kind']} {f['text']}")
        print(f"DESK_LINT: {len(repairs)} repair(s) pending, {len(findings)} finding(s)")
        return 0
    done, rev = apply(repairs) if repairs else ([], None)
    seen = set(mem.get("seen") or [])
    fresh = [f for f in findings if f["k"] not in seen and f["kind"] != "F5"]
    lines = []
    if done:
        lines.append(f"*DealDesk consistency pass* · {len(done)} change(s), rev {rev}")
        lines += [f"• `{rid}` {name}: " + ", ".join(f"{k} {o or '—'} → {n or '—'}" for k, (o, n) in ch.items())
                  + f"\n   _{why}_" for _, rid, name, ch, why in done[:25]]
    if fresh:
        lines.append("*Needs a look*")
        lines += [f"• {LABEL.get(f['kind'], f['kind'])}: {f['text']}" for f in fresh[:25]]
    if lines:
        try:
            post_admin("\n".join(lines))
        except Exception as e:
            print(f"desk_lint: #admin post failed: {e}", file=sys.stderr)
    if props:
        try:
            import desk_sweep
            q = desk_sweep.queue_items(props, "*An order left the book, its deal is still open*")
            print(f"desk_lint: {len(q)} deal change(s) proposed: " + ", ".join(f"{x['n']} {x['id']}" for x in q))
        except Exception as e:
            print(f"desk_lint: proposing deal changes failed: {e}", file=sys.stderr)
            p2_keys -= {p["p2_key"] for p in props}
    mem["p2_seen"] = sorted(set(mem.get("p2_seen") or []) | p2_keys)[-2000:]
    mem.update({"ran": dt.datetime.now().isoformat(timespec="seconds"), "excluded": excl if excl is not None else mem.get("excluded"),
                "seen": sorted({f["k"] for f in findings}), "findings": findings,
                "last_changes": [{"coll": c, "id": i, "name": n, "why": w} for c, i, n, _, w in done],
                "digest": hashlib.sha1(json.dumps(findings, sort_keys=True).encode()).hexdigest()[:12]})
    STATE_F.write_text(json.dumps(mem, indent=1, ensure_ascii=False))
    print(f"DESK_LINT: {len(done)} repair(s) applied, {len(findings)} finding(s), {len(fresh)} new")
    return 0


if __name__ == "__main__":
    sys.exit(main())

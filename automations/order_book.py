#!/usr/bin/env python3
"""order_book.py: The gate between Indicative and Active.

An order is Active only when the party has a name, every necessary item is answered or waived, it has a
first-quoted time and it was confirmed in the last 14 days. The gate runs every 10 minutes and posts each move.
The owner can pin an order; no job may take a pinned order out.

    order_book.py status | why O-... | confirm O-... --how direct --src LINK | hold | pin | gate
"""
import argparse
import datetime as dt
import json
import random
import re
import string
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import desk_api
import felix_catalog as cat

BY = "order_book"
FRESH_DAYS = 14
LIVE = ("Active", "Indicative")
DEAL_DEAD = ("Closed Lost", "Closed Won")
PERMALINK = re.compile(r"/p(\d{10})(\d{6})")
DIRECT_WRITERS = ("felix", "slack_intake", "mail_intake", "capacity_book", "supply_portal")
UTC = dt.timezone.utc


def now():
    return dt.datetime.now(UTC)


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(v):
    s = str(v or "").strip()
    if not s:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return dt.datetime.fromisoformat(s).replace(hour=12, tzinfo=UTC)
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T"))
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    except ValueError:
        return None


def _hist(o):
    return [h for h in o.get("history") or [] if isinstance(h, dict)]


def derive_first_quoted(o):
    hist = _hist(o)
    for h in hist:
        m = PERMALINK.search(str(h.get("src") or ""))
        if m and "created" in (h.get("ch") or {}):
            return iso(dt.datetime.fromtimestamp(int(m.group(1)), UTC)), h.get("src")
    cands = []
    for v, src in ((o.get("intake_at"), "captured"), (o.get("captured_at"), "captured"), (o.get("quoted"), "quoted date"),
                   (hist[0].get("at") if hist else None, "first desk record")):
        t = parse_ts(v)
        if t:
            cands.append((t, src))
    if not cands:
        return "", ""
    t, src = min(cands, key=lambda c: c[0])
    return iso(t), src


def derive_confirmed(o):
    q = parse_ts(o.get("quoted"))
    if not q:
        return "", "", ""
    how, src, at = "indirect", "", q
    for h in reversed(_hist(o)):
        ch = h.get("ch") or {}
        if "quoted" in ch or "created" in ch:
            by = str(h.get("by") or "")
            how = "direct" if by.startswith(DIRECT_WRITERS) else "indirect"
            src = str(h.get("src") or "")
            m = PERMALINK.search(src)
            if m:
                t = dt.datetime.fromtimestamp(int(m.group(1)), UTC)
                if t.date() == q.date():
                    at = t
            break
    if o.get("fu_status") == "third-party":
        how = "indirect"
    return iso(at), how, src


def stamps(o, deals=None):
    f = {}
    if not o.get("first_quoted"):
        fq, src = derive_first_quoted(o)
        if fq:
            f["first_quoted"] = fq
            if src:
                f["first_quoted_src"] = src
    conf, q = parse_ts(o.get("confirmed_at")), parse_ts(o.get("quoted"))
    if q and (conf is None or q.date() > conf.date()):
        at, how, src = derive_confirmed(o)
        f.update(confirmed_at=at, confirmed_how=how, confirmed_src=src)
        conf = parse_ts(at)
    d = (deals or {}).get(o.get("deal_id") or "")
    if d and d.get("stage") not in DEAL_DEAD:
        t = parse_ts(d.get("updated_at"))
        if t and (conf is None or t.date() > conf.date()):
            f.update(confirmed_at=iso(t), confirmed_how="indirect", confirmed_src=f"deal {d.get('id')} ({d.get('stage')})")
            conf = t
    if conf and (q is None or conf.date() > q.date()):
        f["quoted"] = conf.date().isoformat()
    return f


OWNER_WRITERS = ("owner",)


def _jan_set_active(o):
    for e in reversed(o.get("history") or []):
        ch = (e.get("ch") or {}).get("status")
        if ch:
            if ch[1] == "Active" and str(e.get("by", "")).lower().startswith(OWNER_WRITERS):
                return e.get("at") or "", e.get("why") or "", e.get("src") or ""
            return None
    return None


def pinned(o):
    if o.get("status") != "Active":
        return False
    return bool(str(o.get("book_pin") or "").strip()) or _jan_set_active(o) is not None


DEAL_LIVE = ("Qualification", "Supply Match", "Terms Alignment", "Negotiation")


def on_deal(o, deals):
    if o.get("dup_of") or str(o.get("book_hold") or "").strip():
        return None
    d = (deals or {}).get(o.get("deal_id") or "")
    return d if d and d.get("stage") in DEAL_LIVE else None


def labels(side, keys):
    return [(cat.entry(side, k) or {"label": k})["label"] for k in keys]


def qualify(o, t=None):
    t = t or now()
    open_ = cat.missing(o, 1)
    why = []
    if cat.blank(o.get("company")):
        why.append("no counterparty")
    if open_:
        why.append("open: " + ", ".join(labels(o.get("side"), open_)))
    if not o.get("first_quoted"):
        why.append("no first-quoted time")
    conf = parse_ts(o.get("confirmed_at"))
    if conf is None:
        why.append("never confirmed")
    elif (t - conf).days > FRESH_DAYS:
        why.append(f"not confirmed since {conf.date().isoformat()}")
    if o.get("fu_status") == "third-party" and o.get("confirmed_how") != "direct":
        why.append("only reported by a third party")
    if o.get("dup_of"):
        why.append(f"same order as {o['dup_of']} (counted once)")
    if str(o.get("book_hold") or "").strip():
        why.append("held: " + str(o["book_hold"]).strip())
    return {"ok": not why, "open": open_, "why": why}


def confirm(o, how, src="", at=None, why="", by=BY):
    t = at or now()
    old = parse_ts(o.get("confirmed_at"))
    if old and old >= t and not (how == "direct" and o.get("confirmed_how") != "direct" and old.date() == t.date()):
        return {}
    f = {"confirmed_at": iso(t), "confirmed_how": how, "confirmed_src": src or "", "quoted": t.date().isoformat()}
    if not o.get("first_quoted"):
        f["first_quoted"] = iso(t)
    return desk_api.set_fields(o, f, why=why or f"order book: confirmed ({how})", src=src, by=by, stamp=False)


def apply_gate(state, t=None):
    t = t or now()
    deals = {d.get("id"): d for d in state.get("deals") or [] if isinstance(d, dict)}
    moved = {"in": [], "out": [], "stamped": 0}
    for o in state.get("orders") or []:
        if not isinstance(o, dict):
            continue
        s = stamps(o, deals)
        if s:
            for k, v in s.items():
                o[k] = v
            o["_why"] = {"why": "order book: time stamps kept in step", "by": BY}
            moved["stamped"] += 1
        if o.get("status") not in LIVE:
            continue
        if o.get("status") != "Active" and str(o.get("book_pin") or "").strip():
            desk_api.set_fields(o, {"book_pin": ""}, why="pin dropped: the owner set the order to " + str(o.get("status")), by=BY, stamp=False)
        q = qualify(o, t)
        note = " · ".join(q["why"])
        f = {}
        d = on_deal(o, deals)
        if d and not q["ok"]:
            note = f"in the book: on deal {d.get('id')} ({d.get('stage')})" + (" · " + note if note else "")
            if o.get("status") == "Indicative":
                f["status"] = "Active"
                moved["in"].append((o, f"on deal {d.get('id')} ({d.get('stage')})"))
        elif o.get("status") == "Active" and not q["ok"] and pinned(o):
            if not str(o.get("book_pin") or "").strip():
                at, jwhy, _ = _jan_set_active(o) or (iso(t), "", "")
                f["book_pin"] = f"the owner {str(at)[:16].replace('T', ' ')}" + (f": {jwhy[:120]}" if jwhy else "")
            note = "in the book on the owner's word" + (" · " + note if note else "")
        elif o.get("status") == "Active" and not q["ok"]:
            f["status"] = "Indicative"
            moved["out"].append((o, note))
        elif o.get("status") == "Indicative" and q["ok"]:
            f["status"] = "Active"
            moved["in"].append((o, f"all necessary items in, confirmed {str(o.get('confirmed_at'))[:10]} ({o.get('confirmed_how')})"))
        if (o.get("gaps") or []) != q["open"]:
            f["gaps"] = q["open"]
        if (o.get("book_note") or "") != note:
            f["book_note"] = note
        if f:
            why = ("order book gate: into the book, " + moved["in"][-1][1] if f.get("status") == "Active"
                   else "order book gate: out of the book, " + note if f.get("status") == "Indicative"
                   else "order book gate: open items updated")
            desk_api.set_fields(o, f, why=why, by=BY, stamp=False)
    return moved


def line(o):
    return f"{o.get('id')} {'demand' if o.get('side') == 'Bid' else 'supply'} {cat.summary(o)} ({o.get('company')})"


def cmd_gate(a):
    moved = {}

    def change(state):
        moved.clear()
        moved.update(apply_gate(state))
        return bool(moved["in"] or moved["out"] or moved["stamped"]) or any(o.get("_why") for o in state.get("orders") or []
                                                                               if isinstance(o, dict))
    if a.dry:
        st = desk_api.get_state()
        change(st)
    else:
        desk_api.update(change, by=BY, reason="order book gate")
    for o, why in moved.get("in", []):
        print(f"ORDER_BOOK: in   {line(o)} · {why}")
    for o, why in moved.get("out", []):
        print(f"ORDER_BOOK: out  {line(o)} · {why}")
    if not a.quiet:
        print(f"ORDER_BOOK: gate {'(dry) ' if a.dry else ''}{len(moved.get('in', []))} in, {len(moved.get('out', []))} out, "
              f"{moved.get('stamped', 0)} stamped")


    if not a.dry and not a.no_slack:
        try:
            import order_book_overview
            res = order_book_overview.update()
            if res != "unchanged":
                print(f"ORDER_BOOK: overview {res}")
        except Exception as e:
            print(f"[order_book] overview failed: {e}", file=sys.stderr)
    return 0


def cmd_status(a):
    st = desk_api.get_state()
    orders = [o for o in st.get("orders") or [] if isinstance(o, dict)]
    book = [o for o in orders if o.get("status") == "Active"]
    ind = [o for o in orders if o.get("status") == "Indicative"]
    print(f"ORDER_BOOK: {len(book)} in the book ({sum(o.get('side') == 'Bid' for o in book)} demand, "
          f"{sum(o.get('side') != 'Bid' for o in book)} supply) · {len(ind)} indicative · "
          f"{sum(o.get('status') not in LIVE for o in orders)} closed")
    for o in sorted(book, key=lambda o: (o.get("side") or "", o.get("company") or "")):
        print(f"  book  {line(o)} · first {str(o.get('first_quoted'))[:10]} · confirmed {str(o.get('confirmed_at'))[:10]} "
              f"{o.get('confirmed_how') or ''}")
    if a.all:
        for o in sorted(ind, key=lambda o: (len(cat.missing(o, 1)), o.get("company") or "")):
            print(f"  wait  {line(o)} · {' · '.join(qualify(o)['why'])}")
    return 0


def cmd_why(a):
    st = desk_api.get_state()
    for oid in a.ids:
        o = desk_api.find(st, "orders", oid)
        if not o:
            print(f"ORDER_BOOK: no order {oid}")
            continue
        q = qualify(o)
        print(f"{line(o)} · {o.get('status')} · " + ("qualified" if q["ok"] else "not in the book: " + " · ".join(q["why"])))
        print(f"  first quoted {o.get('first_quoted') or '—'} · last confirmed {o.get('confirmed_at') or '—'} "
              f"{o.get('confirmed_how') or ''} {('(' + str(o.get('confirmed_src')) + ')') if o.get('confirmed_src') else ''}")
        for tier, label, val, state in cat.form(o):
            if tier == 1:
                print(f"  [{ {'ok': 'x', 'waived': '~', 'open': ' '}[state] }] {label:<20} {val or ('(flexible)' if state == 'waived' else '')}")
    return 0


def cmd_confirm(a):
    at = parse_ts(a.at) if a.at else now()
    out = {}

    def change(state):
        hit = False
        for oid in a.ids:
            o = desk_api.find(state, "orders", oid)
            if o is not None:
                out[oid] = confirm(o, a.how, a.src or "", at, why=a.why or f"confirmed {a.how} (entered by hand)", by="owner via claude")
                hit = hit or bool(out[oid])
        apply_gate(state)
        return hit
    desk_api.update(change, by="owner via claude", reason="order book: confirmation")
    for oid in a.ids:
        print(f"ORDER_BOOK: {oid} " + (f"confirmed {a.how} at {iso(at)}" if out.get(oid) else "unchanged (not found or already newer)"))
    return 0


def cmd_hold(a):
    out = {}

    def change(state):
        for oid in a.ids:
            o = desk_api.find(state, "orders", oid)
            if o is None:
                continue
            if a.cmd == "reopen":
                if o.get("status") not in ("Expired", "Traded"):
                    continue
                f = {"status": "Indicative", "reopened_at": iso(now())}
                why = a.reason or "reopened: still live (the gate decides whether it is in the book)"
            elif a.cmd == "hold":
                f, why = {"book_hold": a.reason}, f"held out of the book: {a.reason}"
            elif a.cmd == "release":
                f, why = {"book_hold": "", "dup_of": ""}, a.reason or "released: may enter the book again"
            else:
                f, why = {"dup_of": a.of}, a.reason or f"same order as {a.of}: counted once in the book"
            out[oid] = desk_api.set_fields(o, f, why=why, by="owner via claude")
        apply_gate(state)
        return bool(out)
    desk_api.update(change, by="owner via claude", reason=f"order book: {a.cmd}")
    for oid in a.ids:
        print(f"ORDER_BOOK: {oid} " + ({"hold": "held", "release": "released", "reopen": "reopened as Indicative",
                                        "dup": f"marked as the same order as {getattr(a, 'of', '')}"}[a.cmd]
                                       if out.get(oid) else "unchanged (not found or already so)"))
    return 0


def _new_id(have):
    while True:
        i = "O-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
        if i not in have:
            return i


def lead_to_order(lead, have):
    o = {k: v for k, v in lead.items() if k not in ("missing", "status", "captured_at", "history", "order_id",
                                                     "dropped_at", "promoted_to", "promoted_at", "drop_reason")}
    o["lead_id"] = lead.get("id")
    o["id"] = _new_id(have)
    o["status"] = "Indicative"
    o["side"] = o.get("side") or "Bid"
    o.setdefault("currency", "USD")
    o["intake_at"] = lead.get("captured_at") or lead.get("quoted")
    o["quoted"] = lead.get("quoted") or lead.get("captured_at")
    o.setdefault("comment", "")
    o["_why"] = {"why": f"demand leads removed 2026-12-10: lead {lead.get('id')} is now an Indicative order with open items",
                 "by": BY}
    return o


def cmd_migrate(a):
    rep = {}

    def change(state):
        rep.clear()
        orders = state.setdefault("orders", [])
        have = {o.get("id") for o in orders if isinstance(o, dict)}
        n_intake = 0
        for o in orders:
            if isinstance(o, dict) and o.get("intake"):
                o["intake"] = False
                o["_why"] = {"why": "Intake view removed 2026-12-10: an unqualified order is Indicative, a qualified one is in the book",
                             "by": BY}
                n_intake += 1
        moved = []
        for lead in state.get("demand_leads") or []:
            if isinstance(lead, dict) and lead.get("status") == "open":
                o = lead_to_order(lead, have)
                have.add(o["id"])
                orders.insert(0, o)
                moved.append((lead.get("id"), o["id"], lead.get("company") or "?"))
        n_leads = len(state.get("demand_leads") or [])
        state["demand_leads"] = []
        g = apply_gate(state)
        rep.update(intake=n_intake, leads=moved, leads_removed=n_leads, gate=g)
        return True
    if a.dry:
        st = desk_api.get_state()
        change(st)
    else:
        desk_api.update(change, by=BY, reason="order book rebuilt 2026-12-10: no Intake, no demand leads, qualified orders only")
    g = rep["gate"]
    print(f"ORDER_BOOK: migrate {'(dry) ' if a.dry else ''}{rep['intake']} intake flags cleared · "
          f"{len(rep['leads'])} open leads became Indicative orders, {rep['leads_removed']} lead rows removed (all archived) · "
          f"gate: {len(g['in'])} in, {len(g['out'])} out, {g['stamped']} stamped")
    for lid, oid, co in rep["leads"]:
        print(f"  {lid} -> {oid} ({co})")
    for o, why in g["out"]:
        print(f"  out  {line(o)} · {why}")
    for o, why in g["in"]:
        print(f"  in   {line(o)} · {why}")
    return 0


def cmd_pin(a):
    out = {}

    def change(state):
        for oid in a.ids:
            o = desk_api.find(state, "orders", oid)
            if o is None:
                continue
            if a.cmd == "pin":
                f = {"book_pin": f"the owner {iso(now())[:16].replace('T', ' ')}" + (f": {a.why}" if a.why else ""),
                     "book_hold": "", "status": "Active"}
                why = "in the book on the owner's word" + (f": {a.why}" if a.why else "")
            else:
                f, why = {"book_pin": ""}, a.why or "unpinned: the gate decides again"
            out[oid] = desk_api.set_fields(o, f, why=why, by="owner via claude")
        apply_gate(state)
        return bool(out)
    desk_api.update(change, by="owner via claude", reason=f"order book: {a.cmd}")
    for oid in a.ids:
        print(f"ORDER_BOOK: {oid} " + (("pinned in the book" if a.cmd == "pin" else "unpinned") if out.get(oid)
                                       else "unchanged (not found or already so)"))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="order-book", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("status"); s.add_argument("--all", action="store_true")
    s = sub.add_parser("gate"); s.add_argument("--dry", action="store_true"); s.add_argument("--quiet", action="store_true")
    s.add_argument("--no-slack", action="store_true")
    s = sub.add_parser("why"); s.add_argument("ids", nargs="+")
    s = sub.add_parser("confirm"); s.add_argument("ids", nargs="+"); s.add_argument("--how", choices=("direct", "indirect"), required=True)
    s.add_argument("--src", default=""); s.add_argument("--at", default=""); s.add_argument("--why", default="")
    s = sub.add_parser("migrate"); s.add_argument("--dry", action="store_true")
    s = sub.add_parser("hold"); s.add_argument("ids", nargs=1); s.add_argument("reason")
    s = sub.add_parser("release"); s.add_argument("ids", nargs="+"); s.add_argument("--reason", default="")
    s = sub.add_parser("dup"); s.add_argument("ids", nargs=1); s.add_argument("of"); s.add_argument("--reason", default="")
    s = sub.add_parser("reopen"); s.add_argument("ids", nargs="+"); s.add_argument("--reason", default="")
    for c in ("pin", "unpin"):
        s = sub.add_parser(c); s.add_argument("ids", nargs="+"); s.add_argument("--why", default="")
    a = ap.parse_args(argv)
    return {"reopen": cmd_hold, "status": cmd_status, "gate": cmd_gate, "why": cmd_why, "confirm": cmd_confirm,
            "migrate": cmd_migrate, "hold": cmd_hold, "pin": cmd_pin, "unpin": cmd_pin, "release": cmd_hold, "dup": cmd_hold}.get(a.cmd or "status", cmd_status)(a if a.cmd else argparse.Namespace(all=False))


if __name__ == "__main__":
    sys.exit(main() or 0)

#!/usr/bin/env python3
"""demand_leads.py: Holding list for requests that are too thin to be an order yet.
"""
import argparse, datetime, json, os, random, string, subprocess, sys
import bos_config as C
from pathlib import Path

HERE = Path(__file__).resolve().parent
NOTIFY = C.NOTIFY
DESK_URL = C.DESK_URL

LABELS = {"rfs": "RFS date", "nodes": "node count", "sku": "card type",
          "region": "region", "term": "term", "price": "price"}


def _blank(v):
    return v is None or str(v).strip() in ("", "?", "-", "—", "tbd", "TBD", "n/a")


def has_class(row):
    sku = row.get("sku")
    if _blank(sku):
        return False
    try:
        from intake_gate import sku_families
        return bool(sku_families(sku))
    except Exception:
        return True


def has_size(row):
    return not (_blank(row.get("nodes")) and _blank(row.get("quantity")))


def missing(row):
    if row.get("side") != "Bid":
        return []
    out = []
    if not has_size(row):
        out.append("nodes")
    if not has_class(row):
        out.append("sku")
    return out


def gaps(row):
    out = []
    if _blank(row.get("availability")) and _blank(row.get("rfs")) and _blank(row.get("start_date")):
        out.append("rfs")
    if _blank(row.get("region")):
        out.append("region")
    if _blank(row.get("term_months")):
        out.append("term")
    if _blank(row.get("price")):
        out.append("price")
    return out


def split(rows):


    import felix_catalog as cat
    return [dict(r, gaps=cat.missing(r, 1)) for r in rows], []


def _uid():
    return "DL-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=5))


def to_lead(row):
    lead = dict(row)
    lead.pop("intake", None)
    lead["captured_at"] = lead.pop("intake_at", None) or lead.get("captured_at") or lead.get("quoted")
    if lead.get("id", "").startswith("O-"):
        lead["order_id"] = lead.pop("id")
    lead["id"] = _uid()
    lead.pop("gaps", None)
    lead["missing"] = lead.get("missing") or missing(lead)
    lead["captured_at"] = lead.get("captured_at") or datetime.date.today().isoformat()
    lead["status"] = "open"
    return lead


def who(lead):
    if lead.get("company"):
        return lead["company"]
    src = lead.get("source") or ""
    if src.startswith("slack: "):
        return src[7:].split(" — ")[0]
    if src.startswith("fwd: "):
        return src[5:].split(",")[0]
    return src or "unknown"


def _what(keys):
    miss = [LABELS[m] for m in keys if m in LABELS]
    if not miss:
        return "details"
    return ", ".join(miss[:-1]) + (" and " if len(miss) > 1 else "") + miss[-1]


def _have(row):
    return " · ".join(str(x) for x in (
        row.get("sku"),
        f"{row['nodes']} nodes" if not _blank(row.get("nodes")) else
        (f"{row['quantity']} GPU" if not _blank(row.get("quantity")) else None),
        row.get("availability"), row.get("price") and f"${row['price']}") if x)


def notice_line(lead):
    have = _have(lead)
    return f"{who(lead)}: {_what(lead.get('missing', []))} missing" + (f" ({have})" if have else "") + f" [{lead['id']}]"


def booked_line(row):
    have = _have(row)
    miss = row.get("gaps") or []
    return (f"{who(row)}: in book" + (f", missing {_what(miss)}" if miss else ", complete") +
            (f" ({have})" if have else "") + f" [{row.get('id', '?')}]")


def notice_text(leads=(), booked=()):
    booked = [b for b in booked if b.get("side") == "Bid" and b.get("gaps")]
    leads = list(leads)
    lines = [booked_line(b) for b in booked] + [
        "not in book, " + notice_line(l).replace(": ", " — ", 1) for l in leads]
    if not lines:
        return ""
    if len(lines) == 1:
        head = ("📋 Demand in book (Order Book › Intake) — " if booked else "📋 Demand request notice — ")
        msg = head + (lines[0] if booked else notice_line(leads[0]))
    else:
        msg = (f"📋 Demand intake — {len(lines)} requests, ask for the missing facts:\n" +
               "\n".join("• " + l for l in lines[:12]) +
               (f"\n… +{len(lines) - 12} more" if len(lines) > 12 else ""))
    if leads:
        msg += ("\nLeads wait in DealDesk → Order Book › Demand leads until card type and size are known.")
    return msg


def notify(leads=(), booked=()):
    msg = notice_text(leads, booked)
    if not msg or not os.path.exists(NOTIFY):
        return
    try:
        subprocess.run(["bash", NOTIFY, msg], capture_output=True, timeout=20)
    except Exception:
        pass


def _state_io():
    sys.path.insert(0, str(HERE))
    from mail_intake import _get_state, _post_state
    return _get_state, _post_state


def _write(mutate):
    get, post = _state_io()
    for _ in range(4):
        st = get(DESK_URL)
        res = mutate(st)
        st["_baseRev"] = st.get("_rev", 0)
        st.pop("supply", None); st.pop("demand", None)
        st.pop("_supplySync", None); st.pop("_demandSync", None)
        code, _ = post(DESK_URL, st)
        if code == 200:
            return res
    raise SystemExit("desk state write failed (rev conflicts)")


def cmd_list(a):
    get, _ = _state_io()
    leads = get(DESK_URL).get("demand_leads", [])
    if not a.all:
        leads = [l for l in leads if l.get("status") == "open"]
    for l in leads:
        print(f"{l['id']}  {l.get('captured_at','')}  {notice_line(l)}  | {l.get('source','')}")
    print(f"{len(leads)} lead(s)")


def cmd_complete(a):
    sys.path.insert(0, str(HERE))
    from mail_intake import sku_code, _ensure_crm
    def mut(st):
        lead = next((l for l in st.get("demand_leads", []) if l["id"] == a.id), None)
        if not lead:
            raise SystemExit(f"no lead {a.id}")
        if a.rfs: lead["availability"] = a.rfs
        if a.nodes:
            lead["nodes"] = str(a.nodes)
            if _blank(lead.get("quantity")): lead["quantity"] = str(int(a.nodes) * 8)
        if a.sku: lead["sku"] = a.sku
        if a.company: lead["company"] = a.company
        lead["missing"] = missing(lead)
        if lead["missing"]:
            return f"{a.id} still missing: " + ", ".join(LABELS[m] for m in lead["missing"])
        order = {k: v for k, v in lead.items()
                 if k not in ("id", "missing", "captured_at", "status", "order_id")}
        order["id"] = lead.get("order_id") or "O-" + "".join(
            random.choices(string.ascii_uppercase + string.digits, k=6))
        order["status"] = "Indicative"
        order["gaps"] = gaps(order)
        order["sku_code"] = sku_code(order)
        if a.intake:
            order["intake"] = True; order["intake_at"] = datetime.date.today().isoformat()
        else:
            _ensure_crm(st, order)
        st.setdefault("orders", []).insert(0, order)
        lead["status"] = "promoted"; lead["promoted_to"] = order["id"]
        lead["promoted_at"] = datetime.date.today().isoformat()
        return f"{a.id} qualified → order {order['id']} " + ("(Order Book › Intake)" if a.intake else "(order book)")
    print(_write(mut))


def cmd_drop(a):
    def mut(st):
        lead = next((l for l in st.get("demand_leads", []) if l["id"] == a.id), None)
        if not lead:
            raise SystemExit(f"no lead {a.id}")
        lead["status"] = "dropped"; lead["dropped_at"] = datetime.date.today().isoformat()
        return f"{a.id} dropped"
    print(_write(mut))


def cmd_sweep(a):
    get, _ = _state_io()
    st = get(DESK_URL)
    pending = [o for o in st.get("orders", []) if o.get("intake") and missing(o)]
    for o in pending:
        print(f"{o['id']}  {who(o)}  missing {','.join(missing(o))}")
    if a.dry_run or not pending:
        print(f"{len(pending)} intake bid(s) without card type or size would move to demand leads")
        return
    moved = []
    def mut(st):
        moved.clear()
        keep = []
        for o in st.get("orders", []):
            if o.get("intake") and missing(o):
                moved.append(to_lead(o))
            else:
                keep.append(o)
        st["orders"] = keep
        st.setdefault("demand_leads", [])[:0] = moved
        return len(moved)
    n = _write(mut)
    print(f"moved {n} intake bid(s) to demand leads")
    if not a.no_notify:
        notify(moved)


def main():
    ap = argparse.ArgumentParser(description="Demand-lead qualification gate.")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("list"); p.add_argument("--all", action="store_true"); p.set_defaults(f=cmd_list)
    p = sp.add_parser("complete"); p.add_argument("id")
    p.add_argument("--rfs"); p.add_argument("--nodes", type=int); p.add_argument("--sku")
    p.add_argument("--company"); p.add_argument("--intake", action="store_true")
    p.set_defaults(f=cmd_complete)
    p = sp.add_parser("drop"); p.add_argument("id"); p.set_defaults(f=cmd_drop)
    p = sp.add_parser("sweep"); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-notify", action="store_true"); p.set_defaults(f=cmd_sweep)
    a = ap.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()

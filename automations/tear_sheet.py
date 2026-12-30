#!/usr/bin/env python3
"""tear_sheet.py: Makes an anonymised one-page PDF of selected offers. Needs your own HTML template (see BRAND).
"""
import argparse
import datetime as dt
import html
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bos_config as C
import desk_api
import felix as F
import felix_catalog as cat

OUT = C.DATA / "felix" / "tearsheets"
BRAND = C.DATA / "templates" / "tear-sheet"
GATES = [("gate_agreement", "broker agreement signed by both"), ("gate_po", "binding hardware PO"),
         ("gate_dc", "data center contract"), ("gate_signoff", "capacity sign-off sheet"), ("gate_msa", "supplier MSA")]
REGIONS = re.compile(r"^(us|usa|united states|north america|canada|europe|eu|uk|united kingdom|nordics|iceland|norway|"
                     r"sweden|finland|denmark|germany|france|spain|italy|netherlands|switzerland|poland|czech republic|"
                     r"apac|asia|india|japan|singapore|malaysia|australia|south korea|middle east|mena|uae|oman|"
                     r"saudi arabia|latam|brazil)$", re.I)
TERMS = "Indicative. Each lot is offered on its own. Subject to availability at signing, final documentation, KYC and credit approval."


def yes(v):
    return str(v).strip().lower() in ("yes", "true", "1", "on") or v is True


def gate_missing(o):
    return [label for key, label in GATES if not yes(o.get(key))]


def region(o):
    raw = re.sub(r"_region$", "", str(o.get("region") or "").strip())
    m = re.match(r"^([^(]+?)\s*\(([^)]+)\)\s*$", raw)
    parts = [p.strip() for p in ([m.group(1), m.group(2)] if m else [raw])]
    ok = [p for p in parts if REGIONS.match(p)]
    return ", ".join(dict.fromkeys(ok)) or "On request"


def term_months(t):
    s = str(t or "").strip().lower()
    if s in ("m2m", "mtm", "month to month", "monthly"):
        return 1
    m = re.search(r"\d+", s)
    if not m:
        return None
    n = int(m.group(0))
    return n * 12 if re.search(r"\dy|year", s) else n


def grid(o):
    raw = o.get("pricing_options")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = []
    pts = []
    for r in raw or []:
        try:
            pts.append((term_months(r.get("term")), float(r.get("price")), int(float(r["down"])) if r.get("down") not in (None, "") else None))
        except (TypeError, ValueError, AttributeError):
            continue
    if not pts and not cat.blank(o.get("price")) and not cat.blank(o.get("term_months")):
        try:
            pts.append((int(o["term_months"]), float(o["price"]), None))
        except ValueError:
            pass
    return sorted([p for p in pts if p[0]], key=lambda p: (p[0], p[2] or 0))


def fmt_point(p):
    m, price, down = p
    return f"{m}m ${price:.2f}" + (f" ({down}%)" if down is not None else "")


def lot(n, o):
    nodes = None if cat.blank(o.get("nodes")) else str(o["nodes"])
    gpus = None if cat.blank(o.get("quantity")) else str(o["quantity"])
    if nodes and not gpus and nodes.isdigit():
        gpus = str(int(nodes) * 8)
    size = (f"{nodes} × {o.get('sku')}" + (f" ({gpus} GPUs)" if gpus else "")) if nodes else f"{gpus or '?'} GPUs {o.get('sku')}"
    g = grid(o)
    return {"lot": f"L{n}", "order": o.get("id"), "sku": str(o.get("sku") or ""), "nodes": nodes, "gpus": gpus, "size": size,
            "delivery": str(o.get("availability") or "on request"), "region": region(o), "grid": g,
            "interconnect": str(o.get("interconnect") or ""), "confirmed": str(o.get("quoted") or ""),
            "missing": gate_missing(o)}


def blocks(pack):
    def cell(t, bold=False):
        el = {"type": "text", "text": t}
        if bold:
            el["style"] = {"bold": True}
        return {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [el]}]}
    rows = [[cell(h, True) for h in ("Lot", "Cluster & Delivery", "Region", "Indicative Pricing ($/GPU-hr)")]]
    for l in pack["lots"]:
        rows.append([cell(l["lot"], True), cell(f"{l['size']} · {l['delivery']}"), cell(l["region"]),
                     cell(" · ".join(fmt_point(p) for p in l["grid"]) or "on request", True)])
    head = f"AVAILABLE CAPACITY ({len(pack['lots'])} lot{'s' if len(pack['lots']) != 1 else ''} · {pack['date']})"
    if pack["preview"]:
        head = "INTERNAL PREVIEW · " + head
    return [{"type": "header", "text": {"type": "plain_text", "text": head[:150]}},
            {"type": "table", "rows": rows, "column_settings": [{"is_wrapped": True}] * 4},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": f"Prepared for {pack['buyer']} · Pack with price grids attached as PDF. {TERMS}"}]}]


def logo():
    try:
        src = (BRAND / "template.html").read_text()
        m = re.search(r'<svg class="plogo".*?</svg>', src, re.S)
        return m.group(0) if m else ""
    except Exception:
        return ""


def page(pack):
    e = html.escape
    fonts = "".join(f"@font-face{{font-family:{n};src:url(file://{BRAND / f}) format('woff2');font-weight:100 900}}"
                    for n, f in (("Geist", "geist-latin.woff2"), ("'Geist Mono'", "geist-mono-latin.woff2")))
    lots = pack["lots"]
    prices = [p[1] for l in lots for p in l["grid"]]
    tot_n = sum(int(l["nodes"]) for l in lots if l["nodes"] and l["nodes"].isdigit())
    tot_g = sum(int(l["gpus"]) for l in lots if l["gpus"] and l["gpus"].isdigit())
    facts = [("Lots", str(len(lots))), ("Total capacity", f"{tot_n} nodes ({tot_g} GPUs)" if tot_n else f"{tot_g} GPUs"),
             ("Rate range", f"${min(prices):.2f} to ${max(prices):.2f} / GPU-hr" if prices else "on request"),
             ("GPU", ", ".join(dict.fromkeys(l["sku"] for l in lots))), ("Regions", ", ".join(dict.fromkeys(l["region"] for l in lots)))]
    summary = "".join(f"<tr><td class=b>{e(l['lot'])}</td><td>{e(l['size'])}</td><td>{e(l['delivery'])}</td><td>{e(l['region'])}</td>"
                      f"<td class=num>{('$%.2f to $%.2f' % (min(p[1] for p in l['grid']), max(p[1] for p in l['grid']))) if l['grid'] else 'on request'}</td></tr>"
                      for l in lots)
    sheets = ""
    for l in lots:
        terms = sorted({p[0] for p in l["grid"]})
        downs = sorted({p[2] for p in l["grid"]}, key=lambda d: -1 if d is None else d)
        look = {(p[0], p[2]): p[1] for p in l["grid"]}
        head = "".join(f"<th>{'prepay ' + str(d) + '%' if d is not None else 'price'}</th>" for d in downs)
        body = "".join(f"<tr><td class=b>{t} months</td>" + "".join(
            f"<td class=num>{('$%.2f' % look[(t, d)]) if (t, d) in look else '·'}</td>" for d in downs) + "</tr>" for t in terms)
        spec = [("Cluster", l["size"]), ("Delivery", l["delivery"]), ("Region", l["region"]),
                ("Interconnect", l["interconnect"] or "on request"), ("Confirmed by supplier", l["confirmed"] or "on request")]
        sheets += (f"<section><h2>{e(l['lot'])} · {e(l['size'])}</h2><div class=two><table class=spec>"
                   + "".join(f"<tr><td class=lbl>{e(k)}</td><td>{e(v)}</td></tr>" for k, v in spec)
                   + f"</table><table class=grid><tr><th>$/GPU-hr</th>{head}</tr>{body or '<tr><td>on request</td></tr>'}</table></div></section>")
    mark = '<div class=mark>INTERNAL PREVIEW · NOT CLEARED · DO NOT SEND</div>' if pack["preview"] else ""
    return f"""<!doctype html><meta charset=utf-8><style>{fonts}
*{{box-sizing:border-box}}body{{font-family:Geist,'Helvetica Neue',Arial,sans-serif;color:#0B0C0D;font-size:10.5px;line-height:1.5;margin:0;padding:34px 40px}}
.top{{display:flex;justify-content:space-between;align-items:flex-end;border-bottom:1.5px solid #0B0C0D;padding-bottom:10px}}
.plogo{{height:24px;width:auto;display:block}}.lbl,th{{font-family:'Geist Mono',monospace;font-size:7.8px;letter-spacing:.14em;text-transform:uppercase;color:#6B7176;font-weight:500}}
h1{{font-size:21px;letter-spacing:-.02em;margin:18px 0 2px;font-weight:600}}h2{{font-family:'Geist Mono',monospace;font-size:9px;letter-spacing:.16em;text-transform:uppercase;color:#3E6580;margin:20px 0 6px;font-weight:500}}
table{{border-collapse:collapse;width:100%}}td,th{{text-align:left;padding:5px 8px 5px 0;border-bottom:1px solid #E3E6E8;vertical-align:top}}
.num{{font-family:'Geist Mono',monospace;font-variant-numeric:tabular-nums}}.b{{font-weight:600}}
.facts{{display:flex;gap:26px;margin:12px 0 4px}}.facts div div:last-child{{font-family:'Geist Mono',monospace;font-size:11px;margin-top:2px}}
.two{{display:grid;grid-template-columns:1fr 1.25fr;gap:26px}}section{{break-inside:avoid}}
.foot{{margin-top:22px;color:#6B7176;font-size:8.6px;border-top:1px solid #E3E6E8;padding-top:8px}}
.mark{{background:#0B0C0D;color:#fff;font-family:'Geist Mono',monospace;font-size:9px;letter-spacing:.16em;padding:6px 10px;margin-bottom:14px;text-align:center}}
</style>{mark}<div class=top>{logo()}<div class=lbl>Indicative · Available capacity · {e(pack['date'])}</div></div>
<h1>Available capacity: {len(lots)} dedicated lot{'s' if len(lots) != 1 else ''}</h1><div class=lbl>Prepared for {e(pack['buyer'])}</div>
<div class=facts>{''.join(f'<div><div class=lbl>{e(k)}</div><div>{e(v)}</div></div>' for k, v in facts)}</div>
<h2>Lots</h2><table><tr><th>Lot</th><th>Cluster</th><th>Delivery</th><th>Region</th><th>$/GPU-hr</th></tr>{summary}</table>
{sheets}
<div class=foot>{e(TERMS)} Prices are the supplier's quoted points by term and prepayment; other combinations on request. Location is shared at region level until an NDA is in place.<br>{e(C.COMPANY)}</div>"""


def build(ids, buyer, preview=False):
    state = desk_api.get_state()
    lots, problems = [], []
    for n, oid in enumerate(ids, 1):
        o = desk_api.find(state, "orders", oid)
        if not o or o.get("side") != "Offer":
            problems.append(f"{oid}: not a supply order")
            continue
        if F.BLOCK.search(json.dumps(o)):
            problems.append(f"{oid}: walled")
            continue
        if o.get("status") != "Active":
            problems.append(f"{oid}: status {o.get('status')}, not in the book ({o.get('book_note') or 'order-book why ' + oid})")
            continue
        l = lot(n, o)
        if l["missing"] and not preview:
            problems.append(f"{oid}: supply publish gate, missing {', '.join(l['missing'])}")
            continue
        lots.append(l)
    if problems and not preview or not lots:
        return None, problems
    pack = {"buyer": buyer, "date": dt.date.today().strftime("%d %b %Y"), "preview": preview, "lots": lots,
            "cleared": not preview and all(not l["missing"] for l in lots)}
    slug = re.sub(r"[^a-z0-9]+", "-", buyer.lower()).strip("-")
    d = OUT / f"{dt.date.today().isoformat()}-{slug}{'-preview' if preview else ''}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "pack.json").write_text(json.dumps(pack, indent=1))
    (d / "blocks.json").write_text(json.dumps(blocks(pack), indent=1))
    src = page(pack)
    (d / "pack.html").write_text(src)
    pdf = subprocess.run(["node", str(HERE / "html2pdf.mjs")], input=src.encode(), capture_output=True, timeout=120)
    if pdf.returncode or not pdf.stdout.startswith(b"%PDF"):
        problems.append("PDF render failed: " + pdf.stderr.decode()[:200])
    else:
        name = f"Available-Capacity-{'-'.join(l['lot'] for l in lots)}-{dt.date.today().isoformat()}{'-PREVIEW' if preview else ''}.pdf"
        (d / name).write_bytes(pdf.stdout)
    return d, problems


def upload(sl, cid, path, comment_blocks, fallback):
    data = path.read_bytes()
    u = sl.api("files.getUploadURLExternal", filename=path.name, length=len(data))
    if not u.get("ok"):
        return u
    urllib.request.urlopen(urllib.request.Request(u["upload_url"], data=data, method="POST"), timeout=120).read()
    return sl.api("files.completeUploadExternal", post=True, files=json.dumps([{"id": u["file_id"], "title": path.name}]),
                  channel_id=cid, initial_comment=fallback, blocks=json.dumps(comment_blocks))


def post(d, cid):
    pack = json.loads((d / "pack.json").read_text())
    pdf = next(iter(sorted(d.glob("*.pdf"))), None)
    sl = F.Slack("bot")
    bl = json.loads((d / "blocks.json").read_text())
    fallback = f"Available capacity, {len(pack['lots'])} lots, prepared for {pack['buyer']}"
    r = upload(sl, cid, pdf, bl, fallback) if pdf else sl.api("chat.postMessage", post=True, channel=cid, text=fallback, blocks=json.dumps(bl))
    return r


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("orders", nargs="+")
    b.add_argument("--for", dest="buyer", required=True)
    b.add_argument("--preview", action="store_true")
    p = sub.add_parser("propose")
    p.add_argument("dir")
    s = sub.add_parser("send")
    s.add_argument("dir")
    s.add_argument("--channel", required=True)
    s.add_argument("--yes", action="store_true")
    a = ap.parse_args()
    if a.cmd == "build":
        d, problems = build(a.orders, a.buyer, a.preview)
        for x in problems:
            print("TEAR_SHEET: " + x)
        if d is None:
            print("TEAR_SHEET: not built" + ("" if a.preview else " (use --preview for an internal look)"))
            return 1
        print(f"TEAR_SHEET: built {d}")
        return 0
    d = Path(a.dir)
    pack = json.loads((d / "pack.json").read_text())
    if a.cmd == "propose":
        r = post(d, F.ADMIN)
        print("TEAR_SHEET: proposed in #admin" if r.get("ok") else f"TEAR_SHEET: Slack said {r.get('error')}")
        return 0 if r.get("ok") else 1
    if pack.get("preview") or not pack.get("cleared"):
        print("TEAR_SHEET: refused, this pack is a preview or not cleared by the supply publish gate")
        return 1
    if not a.yes:
        print("TEAR_SHEET: refused, sending needs the owner's yes (--yes)")
        return 1
    state = desk_api.get_state()
    for l in pack["lots"]:
        o = desk_api.find(state, "orders", l["order"])
        if not o or gate_missing(o) or o.get("status") != "Active":
            print(f"TEAR_SHEET: refused, {l['order']} no longer passes the gate")
            return 1
    name = a.channel.lstrip("#")
    cid = next((c for c, n in F.Slack("bot").channels().items() if n == name), "")
    if not cid or F.BLOCK.search(name):
        print(f"TEAR_SHEET: the app is not in #{name}")
        return 1
    r = post(d, cid)
    F.log("tear_sheet_sent", channel=name, buyer=pack["buyer"], lots=[l["order"] for l in pack["lots"]], ok=bool(r.get("ok")))
    print(f"TEAR_SHEET: sent to #{name}" if r.get("ok") else f"TEAR_SHEET: Slack said {r.get('error')}")
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

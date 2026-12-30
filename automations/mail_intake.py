#!/usr/bin/env python3
"""mail_intake.py: The same for the mailbox: classifies each mail, then reads orders out of the commercial ones.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bos_config as C
try:
    DESK_URL, GATEWAY_URL = C.DESK_URL, C.PUBLIC_URL
except ImportError:
    DESK_URL, GATEWAY_URL = C.DESK_URL, C.PUBLIC_URL
import json, os, re, base64, shutil, subprocess, sys, tempfile, glob, urllib.request, urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "server"))
from intake import parse_intake, order_like, IntakeError
import demand_leads
import intake_gate
from sku import sku_code
from gmail_ingest import (gmail_service as _gmail_service, ensure_label,
                          unprocessed_query, list_messages, mark_processed)

PROCESSED_LABEL = "dealdesk-ingested"


NOTIFY = C.NOTIFY
IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")

DEFAULTS = {
    "account": "owner",


    "query": "to:" + C.OWNER_EMAIL + " newer_than:14d",

    "inbox_query": "in:inbox -category:promotions -category:social -category:updates "
                   "-category:forums newer_than:3d",
    "sent_query": "in:sent newer_than:3d",
    "desk_url": C.DESK_URL,
    "notify": True,
    "max_messages": 60,

    "trusted_forwarders": [C.OWNER_EMAIL],

    "allow_senders": [],

    "deny_domains": C.BLOCKED_DOMAINS,
    "own_domains": [C.OWN_DOMAIN],
}
SEEN_FILE = C.DATA / "state" / "mail_intake_seen.json"
EGRESS_BLOCK = C.SECRETS / "egress_block.txt"
MAX_TRIES = 6
MAX_TEXT = 12000


def cfg():
    c = dict(DEFAULTS)
    p = HERE / "mail_intake.json"
    if p.exists():
        try: c.update(json.loads(p.read_text()))
        except Exception: pass
    return c


def _addr(s):
    if not s:
        return ""
    m = re.search(r"<([^>]+)>", s)
    return (m.group(1) if m else s).strip()


def parse_forward_header(text):
    if not text:
        return "", ""
    mf = re.search(r"^\s*From:\s*(.+)$", text, re.M | re.I)
    ms = re.search(r"^\s*Subject:\s*(.+)$", text, re.M | re.I)
    sender = mf.group(1).strip() if mf else ""
    subject = ms.group(1).strip() if ms else ""
    return sender, subject


def _b64(data):
    return base64.urlsafe_b64decode(data.encode("utf-8")) if data else b""


def gmail_service(account):
    return _gmail_service(account, tag="mail_intake")


def list_unseen(svc, c):

    return list_messages(svc, unprocessed_query(c["query"], PROCESSED_LABEL), c["max_messages"])


def _walk_parts(payload):
    stack = [payload]
    while stack:
        p = stack.pop()
        yield p
        for sp in (p.get("parts") or []):
            stack.append(sp)


def read_message(svc, mid, tmpdir):
    msg = svc.users().messages().get(userId="me", id=mid, format="full").execute()
    return read_message_payload(svc, mid, msg, tmpdir)


def mark_seen(svc, mid, label_id):
    mark_processed(svc, mid, label_id, tag="mail_intake")


def _get_state(url):
    with urllib.request.urlopen(url + "/api/state", timeout=30) as r:
        return json.loads(r.read().decode())


def _post_state(url, state):
    body = json.dumps(state).encode()
    req = urllib.request.Request(url + "/api/state", data=body,
                                 headers={"Content-Type": "text/plain;charset=utf-8", "X-Desk-Actor": "mail_intake"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def _slug(s):
    return (re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:40]) or "x"


def _ensure_crm(state, row):
    import random, string
    def rid(pfx, key):
        return f"{pfx}-{_slug(key)}-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
    company = (row.get("company") or "").strip()
    contact = (row.get("contact") or "").strip()
    cat = "Supply" if row.get("side") == "Offer" else "Demand"
    companies = state.setdefault("companies", [])
    contacts = state.setdefault("contacts", [])
    cl = company.lower()
    if company and not any((c.get("company") or "").strip().lower() == cl for c in companies):
        companies.insert(0, {"id": rid("co", company), "company": company, "category": cat,
                             "warmth": "", "region": row.get("region", ""), "business_model": "",
                             "website": "", "context": "Auto-added from email intake",
                             "source": "auto:email"})
    if company or contact:
        nl = contact.lower()
        exact = any((c.get("company") or "").strip().lower() == cl and
                    ((c.get("name") or "").strip().lower() == nl if nl else True) for c in contacts)
        blank_ok = not (not contact and company and
                        any((c.get("company") or "").strip().lower() == cl for c in contacts))
        if not exact and blank_ok:
            contacts.insert(0, {"id": rid("ct", company or contact), "company": company, "name": contact,
                                "title": "", "email": "", "phone": "", "category": cat, "warmth": "",
                                "context": "Auto-added from email intake", "last_contact": "",
                                "source": "auto:email", "telegram": "", "website": "", "linkedin": ""})


def _new_id(prefix="O-"):
    import random, string
    return prefix + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))


def append_orders(url, rows, leads=(), by="mail_intake", why="", src=""):
    import datetime
    import desk_api
    today = datetime.date.today().isoformat()
    for row in rows:
        row.setdefault("id", _new_id())
    reason = why or "auto-captured by intake"

    def mutate(state):
        state.setdefault("orders", [])
        have = {o.get("id") for o in state["orders"]}
        for row in rows:
            if row["id"] in have:
                continue
            new = dict(row)
            new["sku_code"] = sku_code(new)
            new["intake"] = False
            new["intake_at"] = today
            new["status"] = "Indicative"
            new.setdefault("_why", {"why": reason, **({"src": src} if src else {}), "by": by})
            state["orders"].insert(0, new)
        lids = {l.get("id") for l in state.get("demand_leads", [])}
        for lead in leads:
            if lead.get("id") in lids:
                continue
            new = dict(lead)
            new.setdefault("_why", {"why": reason, **({"src": src} if src else {}), "by": by})
            state.setdefault("demand_leads", []).insert(0, new)
        return bool(rows or leads)

    if url and url.rstrip("/") != desk_api.BASE:
        desk_api.BASE = url.rstrip("/")
    try:
        saved, _ = desk_api.update(mutate, by=by, reason=reason)
        return saved
    except Exception as e:
        print(f"[{by}] desk write failed: {e}", file=sys.stderr)
        return False


def apply_updates(updates, by, src="", quote=""):
    import desk_api
    if not updates:
        return []
    done = []

    def mutate(state):
        done.clear()
        for row, ref, fields, label in updates:
            item = desk_api.find(state, ref["coll"], ref["id"])
            if item is None:
                continue
            why = (f"{by}: {row.get('company') or '?'} restated {row.get('sku') or ''} "
                   f"with new {', '.join(sorted(fields))}" + (f': "{quote[:160]}"' if quote else ""))
            ch = desk_api.set_fields(item, fields, why=why, src=src, by=by,
                                     note_field=desk_api.NOTE_FIELD.get(ref["coll"]), tag=by)
            if ch:
                done.append((ref["id"], {k: v for k, (_, v) in ch.items()}))
        return bool(done)

    desk_api.update(mutate, by=by, reason=f"{by}: restated order with new terms")
    return list(done)


WEBSITE_MARKER = "WEBSITE-INBOUND"


REPLY_SUBJECT = re.compile(r"^\s*(re|aw|antw|fwd?|wg|tr)\s*:", re.I)
QUOTE_HEADER = re.compile(r"(^|\n)\s*(On .{0,200}wrote:|Am .{0,200}schrieb.{0,80}:|-{2,}\s*Original Message|-{2,}\s*Forwarded message|From:\s.+\n\s*(Sent|Date):)", re.I)


def quoted_website_block(subject, text):
    if not text or WEBSITE_MARKER not in text:
        return False
    if REPLY_SUBJECT.match(subject or ""):
        return True
    head = text.split(WEBSITE_MARKER, 1)[0]
    line = head.rsplit("\n", 1)[-1]
    return line.lstrip().startswith(">") or bool(QUOTE_HEADER.search(head))


def parse_website_inbound(text, subject=""):
    if not text or WEBSITE_MARKER not in text:
        return None
    if quoted_website_block(subject, text):
        return None
    block = text.split(WEBSITE_MARKER, 1)[1]
    block = re.split(r"---\s*END\s*---", block, 1)[0]
    fields, msg_lines, in_message = {}, [], False
    for line in block.splitlines():
        if in_message:
            msg_lines.append(line)
            continue
        m = re.match(r"\s*([A-Za-z_]+)\s*:\s*(.*)$", line)
        if not m:
            continue
        k, v = m.group(1).lower(), m.group(2).strip()
        if k == "message":
            in_message = True
            if v:
                msg_lines.append(v)
        else:
            fields[k] = v
    fields["message"] = "\n".join(msg_lines).strip()
    return fields


def append_board_inbound(url, payload):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url + "/api/board-inbound", data=body,
                                 headers={"Content-Type": "application/json", "X-Desk-Actor": "mail_intake"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status == 200, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return False, json.loads(e.read().decode() or "{}")
    except Exception as e:
        print(f"[mail_intake] board-inbound post failed: {e}", file=sys.stderr)
        return False, {}


NOREPLY = re.compile(r"^(no-?reply|do-?not-?reply|donotreply|notifications?|notify|mailer-daemon|postmaster|"
                     r"bounces?|alerts?|calendar-notification|news|newsletter|updates?|info-noreply)\b|noreply",
                     re.I)
CALENDAR_SUBJ = re.compile(r"^\s*(invitation|updated invitation|accepted|declined|tentatively accepted|"
                           r"canceled event|cancelled event|new event|event canceled|appointment (booked|canceled|"
                           r"cancelled|rescheduled))\b", re.I)


def _addrs(*values):
    out = []
    for v in values:
        out += [a.lower() for a in re.findall(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", v or "")]
    return out


def _domain(a):
    return a.rsplit("@", 1)[-1].lower()


def _blocked_addresses():
    try:
        return {l.strip().lower() for l in EGRESS_BLOCK.read_text().splitlines()
                if l.strip() and not l.startswith("#")}
    except OSError:
        return set()


def walled(c, headers, text=""):
    import desk_api
    deny = [d.lower() for d in c.get("deny_domains") or []]
    extra = _blocked_addresses()
    for a in _addrs(headers.get("from"), headers.get("to"), headers.get("cc"), headers.get("reply-to"),
                    headers.get("sender")):
        d = _domain(a)
        if a in extra or any(d == x or d.endswith("." + x) for x in deny):
            return True
    return bool(desk_api.BLOCK.search(headers.get("subject", "")) or desk_api.BLOCK.search(text or ""))


def classify(c, headers, text, has_calendar=False, me=C.OWNER_EMAIL):
    frm = (_addrs(headers.get("from")) or [""])[0]
    rcpt = _addrs(headers.get("to"), headers.get("cc"))
    own = [d.lower() for d in c.get("own_domains") or [C.OWN_DOMAIN]]
    subj = headers.get("subject", "")
    if frm and _domain(frm) in own and rcpt and all(_domain(r) in own for r in rcpt):
        return "internal / desk's own mail"
    if has_calendar or CALENDAR_SUBJ.search(subj) or "calendar-notification" in frm:
        return "calendar notification"
    if frm and NOREPLY.search(frm.split("@")[0]):
        return "no-reply sender"
    allow = [a.lower() for a in (c.get("allow_senders") or [])]
    if allow and frm not in allow and _domain(frm) not in own:
        return "sender not in allow_senders"


    own_group = C.OWN_DOMAIN in (headers.get("list-id") or "").lower().replace(".googlegroups", "")
    if not own_group and (headers.get("list-id") or (headers.get("precedence") or "").lower() in ("bulk", "list", "junk")):
        return "newsletter / list mail"
    if headers.get("list-unsubscribe") and not order_like(text):
        return "newsletter / list mail"
    if not order_like(subj + "\n" + (text or "")):
        return "no order keywords"
    return ""


QUOTE_MARKERS = [
    re.compile(r"^[ \t]*On [^\n]{0,300}(?:\n[^\n]{0,200})?\bwrote:[ \t]*$", re.M),
    re.compile(r"^[ \t]*Am [^\n]{0,300}(?:\n[^\n]{0,200})?\bschrieb[^\n]{0,80}:[ \t]*$", re.M),
    re.compile(r"^[ \t]*-{2,}\s*Original Message\s*-{2,}", re.M | re.I),
    re.compile(r"^[ \t]*_{10,}[ \t]*$", re.M),
    re.compile(r"^[ \t]*\*?From:\*?\s.+\n[ \t]*\*?(?:Sent|Date):\*?\s", re.M),
    re.compile(r"^>", re.M),
]


def split_quoted(text):
    if not text:
        return "", ""
    cut = len(text)
    for rx in QUOTE_MARKERS:
        m = rx.search(text)
        if m and m.start() < cut:
            cut = m.start()
    fwd = re.search(r"^-+\s*Forwarded message\s*-+", text, re.M | re.I)
    if fwd and fwd.start() <= cut:
        return text, ""
    new, old = text[:cut].strip(), text[cut:].strip()
    if len(new) < 15:
        return text, ""
    return new, old


def _strip_quoted_html(text):
    return re.sub(r"&#39;", "'", re.sub(r"&amp;", "&", text or ""))


def domain_company(state, addr):
    known = intake_gate.email_company(state, addr)
    if known:
        return known
    dom = _domain(addr or "")
    stem = dom.split(".")[0] if "." in dom else ""
    if not stem or stem in intake_gate.PUBLIC_MAIL or stem == C.OWN_STEM:
        return ""
    return stem[:1].upper() + stem[1:]


def load_seen():
    try:
        s = json.loads(SEEN_FILE.read_text())
    except Exception:
        s = {}
    s.setdefault("seen", {})
    s.setdefault("failures", {})
    return s


def save_seen(s):
    import time
    cut = time.time() - 30 * 86400
    s["seen"] = {k: v for k, v in s["seen"].items() if v >= cut}
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(SEEN_FILE)


def list_all(svc, query, cap=500):
    out, tok = [], None
    while len(out) < cap:
        r = svc.users().messages().list(userId="me", q=query, maxResults=min(100, cap - len(out)),
                                        **({"pageToken": tok} if tok else {})).execute()
        out += r.get("messages", []) or []
        tok = r.get("nextPageToken")
        if not tok:
            break
    return list(reversed(out))


def read_full(svc, mid, tmpdir):
    msg = svc.users().messages().get(userId="me", id=mid, format="full").execute()
    payload = msg.get("payload", {}) or {}
    headers = {h.get("name", "").lower(): h.get("value", "") for h in payload.get("headers", []) or []}
    has_cal = any((p.get("mimeType") or "").lower() == "text/calendar" or
                  (p.get("filename") or "").lower().endswith(".ics") for p in _walk_parts(payload))
    _, _, text, images = read_message_payload(svc, mid, msg, tmpdir)
    return headers, text, images, has_cal, msg.get("labelIds", []) or [], msg.get("threadId", "")


def read_message_payload(svc, mid, msg, tmpdir):
    payload = msg.get("payload", {}) or {}
    headers = {h.get("name", "").lower(): h.get("value", "") for h in payload.get("headers", []) or []}
    frm = _addr(headers.get("from", "")).lower() or "unknown"
    subject = (headers.get("subject", "") or "").strip()
    texts, html_fallback, images = [], "", []
    for p in _walk_parts(payload):
        mt = p.get("mimeType", "") or ""
        body = p.get("body", {}) or {}
        data = body.get("data")
        att_id = body.get("attachmentId")
        filename = p.get("filename", "") or ""
        if mt == "text/plain" and data:
            texts.append(_b64(data).decode("utf-8", "replace"))
        elif mt == "text/html" and data and not html_fallback:
            html_fallback = _b64(data).decode("utf-8", "replace")
        elif (mt.startswith("image/") or filename.lower().endswith(IMG_EXT)) and tmpdir:
            raw = b""
            if att_id:
                a = svc.users().messages().attachments().get(userId="me", messageId=mid, id=att_id).execute()
                raw = _b64(a.get("data", ""))
            elif data:
                raw = _b64(data)
            if raw and len(raw) > 8000:
                ext = os.path.splitext(filename)[1].lower() or ".png"
                path = os.path.join(tmpdir, f"att-{len(images)}{ext}")
                with open(path, "wb") as fh:
                    fh.write(raw)
                images.append(path)
    text = "\n".join(texts).strip()
    if not text and html_fallback:
        text = re.sub(r"<[^>]+>", " ", html_fallback)
        text = re.sub(r"\s+\n", "\n", text).strip()
    return frm, subject, text, images


class DeskWriteError(RuntimeError):
    pass


def _said_on(headers):
    import email.utils
    try:
        d = email.utils.parsedate_to_datetime(headers.get("date") or headers.get("Date") or "")
        return d.astimezone().strftime("%Y-%m-%d") if d else ""
    except Exception:
        return ""


def handle_mail(c, desk, mid, headers, text, images, kind, dry=False, parse=parse_intake):
    frm = (_addrs(headers.get("from")) or ["unknown"])[0]
    subject = (headers.get("subject") or "(no subject)").strip()
    link = f"https://mail.google.com/mail/u/0/#all/{mid}"
    base = dict(source="mail", msg_id=mid, channel=kind, thread=headers.get("_thread", ""),
                party=domain_company(desk, frm) if kind == "inbound" else "",
                msg_ids=[f"https://mail.google.com/mail/u/0/#all/{headers['_thread']}"] if headers.get("_thread") else [],
                permalink=link, sender=headers.get("from", frm), text=f"{subject}\n{text}")
    context = None
    if kind == "forward":
        orig_sender, orig_subject = parse_forward_header(text)
        src_sender = _addr(orig_sender) or frm
        source = f"fwd: {src_sender}, {orig_subject or subject}"[:90]
        default_company = intake_gate.email_company(desk, src_sender)
    elif kind == "sent":
        to = [a for a in _addrs(headers.get("to"), headers.get("cc"))
              if _domain(a) not in (c.get("own_domains") or [])]
        source = f"sent: to {to[0] if to else '?'}, {subject}"[:90]
        default_company = ""
        context = ("This email was SENT by the broker [DESK]. Extract only "
                   "bids / offers of a named third party that the email relays or that the recipient stated "
                   "in the quoted thread; company = the party that holds the capacity or the demand. "
                   "The desk's own anonymised listings (Supplier A, Buyer 16 …) are not orders.")
    else:
        source = f"mail: {frm}, {subject}"[:90]
        default_company = domain_company(desk, frm)
    new, quoted = (text, "") if kind == "forward" else split_quoted(text)
    if quoted:
        context = ((context + "\n\n") if context else "") + "Earlier mails in this thread (quoted):\n" + quoted[:6000]
    body = f"Subject: {subject}\nFrom: {headers.get('from', '')}\nTo: {headers.get('to', '')}\n\n{new}"[:MAX_TEXT]
    rows = []
    if text:
        rows += parse(text=body, source=source, context=context, strict=True)
    for img in images:
        rows += parse(image_path=img, source=source, strict=True)
    if not rows:
        return [dict(base, disposition="not_commercial", reason="parser found no bid or offer")], [], []
    res = {}
    rows, leads = intake_gate.apply(rows, desk, default_company=default_company,
                                    trusted=(kind == "forward"), tag=f"mail_intake {kind}", result=res,
                                    said_on=_said_on(headers))
    leads = [demand_leads.to_lead(l) for l in leads]
    why = f'mail_intake ({kind}): {frm}, "{subject[:120]}"'
    if dry:
        for r in rows:
            r.setdefault("id", "O-(dry)")
    elif rows or leads:
        if not append_orders(c["desk_url"], rows, leads, by="mail_intake", why=why, src=link):
            raise DeskWriteError("order-book append failed")
        desk.setdefault("orders", [])[0:0] = [dict(r, intake=True) for r in rows]
        desk.setdefault("demand_leads", [])[0:0] = leads
    out = []
    for r in rows:
        out.append(dict(base, disposition=f"order {r['id']}", reason="captured" +
                        (f", missing {', '.join(r.get('gaps') or [])}" if r.get("gaps") else ""),
                        side=r.get("side"), company=r.get("company"), sku=r.get("sku"),
                        size=r.get("nodes") and f"{r['nodes']} nodes" or r.get("quantity"), price=r.get("price")))
    for l in leads:
        out.append(dict(base, disposition=f"lead {l['id']}", reason="missing " + ", ".join(l.get("missing") or []),
                        side=l.get("side"), company=l.get("company"), sku=l.get("sku")))
    if res.get("updates"):
        if dry:
            done = [(ref["id"], f) for _, ref, f, _ in res["updates"]]
        else:
            try:
                done = apply_updates(res["updates"], by="mail_intake", src=link, quote=subject)
            except Exception as e:
                raise DeskWriteError(f"update failed: {e}")
        for rid, f in done:
            out.append(dict(base, disposition=f"updated {rid}",
                            reason="restated with new " + ", ".join(f"{k}={v}" for k, v in f.items())))
    for r, reason, dup_ref in res.get("held", []):
        out.append(dict(base, disposition="held", reason=reason, ref=dup_ref, side=r.get("side"), company=r.get("company"),
                        sku=r.get("sku"), size=r.get("nodes") and f"{r['nodes']} nodes" or r.get("quantity")))
    return out, rows, leads


def _record(d, dry):
    if dry:
        flat = re.sub(r"\s+", " ", d.get("text", ""))[:120]
        price = ("$" + str(d["price"])) if d.get("price") else ""
        print(f"[mail_intake] DRY {d['channel']} {d['sender'][:40]}: {d['disposition']} | {d.get('reason', '')}"
              f" | {d.get('side') or ''} {d.get('company') or ''} {d.get('sku') or ''} {d.get('size') or ''} {price}"
              f" | {flat}")
        return
    intake_gate.record_decision(**d)


def label_pass(svc, c, label_id, desk, dry, stats):
    msgs = list_messages(svc, unprocessed_query(c["query"], PROCESSED_LABEL), c["max_messages"])
    trusted = [a.lower() for a in (c.get("trusted_forwarders") or [C.OWNER_EMAIL])]
    for m in msgs:
        mid = m.get("id")
        tmpd = tempfile.mkdtemp(prefix=f"mailintake-{mid}-")
        try:
            frm, subject, text, images = read_message(svc, mid, tmpd)
            headers = {"from": frm, "subject": subject}
            if walled(c, headers, text):
                stats["walled"] += 1
                if not dry:
                    mark_seen(svc, mid, label_id)
                continue
            if quoted_website_block(subject, text):


                stats["skipped_replies"] = stats.get("skipped_replies", 0) + 1
                if not dry:
                    mark_seen(svc, mid, label_id)
                continue
            web = parse_website_inbound(text, subject)
            if web is not None:
                w_email = _addr(web.get("email", "")) or frm
                payload = {
                    "name": web.get("name") or (w_email.split("@")[0] if "@" in w_email else "Website visitor"),
                    "email": web.get("email") or w_email,
                    "message": web.get("message") or subject or "(website inbound)",
                    "action": web.get("action") or "request",
                    "kind": web.get("kind") or "General",
                    "company": web.get("company") or (w_email.split("@")[-1].split(".")[0] if "@" in w_email else ""),
                    "phone": web.get("phone", ""),
                    "board_title": web.get("board_title") or "Website inbound",
                    "board_id": web.get("board_id", ""),
                    "requirements": web.get("requirements", ""),
                    "source": web.get("source", ""),
                }
                if dry:
                    print(f"[mail_intake] DRY website inbound {mid}: {payload['action']} · {payload['board_title']}")
                    continue
                ok, resp = append_board_inbound(c["desk_url"], payload)
                if ok:
                    stats["inbound"] += 1
                    stats["inbound_summaries"].append(
                        f"{payload['action'].title()} · {payload['board_title']} ({payload['email']})")
                    mark_seen(svc, mid, label_id)
                else:
                    stats["errors"] += 1
                    print(f"[mail_intake] website inbound {mid} not accepted: {resp}", file=sys.stderr)
                continue
            if frm not in trusted:

                continue
            full = svc.users().messages().get(userId="me", id=mid, format="metadata").execute()
            hdrs = {h.get("name", "").lower(): h.get("value", "")
                    for h in (full.get("payload") or {}).get("headers", []) or []}
            hdrs.setdefault("subject", subject)
            try:
                decisions, rows, leads = handle_mail(c, desk, mid, hdrs, text, images, "forward", dry=dry)
            except (IntakeError, DeskWriteError) as e:
                stats["errors"] += 1
                _record(dict(source="mail", msg_id=mid, channel="forward", thread="", sender=frm,
                             permalink=f"https://mail.google.com/mail/u/0/#all/{mid}",
                             text=f"{subject}\n{text}", disposition="error", reason=f"{e}; retry next run"), dry)
                continue
            for d in decisions:
                _record(d, dry)
            stats["rows"] += rows
            stats["leads"] += leads
            if not dry:
                mark_seen(svc, mid, label_id)
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)


def business_pass(svc, c, desk, seen, dry, stats, since_days=None):
    import time
    me = C.OWNER_EMAIL
    if since_days is not None:
        after = int(time.time() - since_days * 86400)
        window = f" newer_than:{max(1, int(since_days + 0.999))}d"
    else:
        if not seen.get("watermark"):
            seen["watermark"] = int(time.time())
        after = int(seen["watermark"])
        window = ""
    ids, kinds = [], {}
    for kind, q in (("inbound", c["inbox_query"]), ("sent", c["sent_query"])):
        query = f"({q}){window} after:{after} -label:{PROCESSED_LABEL}"
        for m in list_all(svc, query):
            if m["id"] not in kinds:
                kinds[m["id"]] = kind
                ids.append(m["id"])
    todo = [i for i in ids if dry or i not in seen["seen"]][: int(c.get("max_messages") or 60)]
    for mid in todo:
        kind = kinds[mid]
        tmpd = tempfile.mkdtemp(prefix=f"mailintake-{mid}-")
        try:
            headers, text, images, has_cal, labels, thread = read_full(svc, mid, tmpd)
            headers["_thread"] = thread
            frm = (_addrs(headers.get("from")) or [""])[0]
            if kind == "inbound" and frm == me:
                kind = "sent"
            done = lambda: seen["seen"].__setitem__(mid, int(time.time()))
            if walled(c, headers, text):
                stats["walled"] += 1
                if not dry:
                    done()
                continue
            text = _strip_quoted_html(text)
            if WEBSITE_MARKER in (text or ""):
                continue
            why = classify(c, headers, text, has_cal, me=me)
            if kind == "sent" and not why and not _addrs(headers.get("to"), headers.get("cc")):
                why = "draft / no recipient"
            if why:
                stats["skipped"] += 1

                body = f"{headers.get('subject', '')}" + ("" if why in ("no order keywords", "internal / desk's own mail",
                                                                         "calendar notification", "draft / no recipient")
                                                           else f"\n{text}")
                d = dict(source="mail", msg_id=mid, channel=kind, thread=thread, sender=headers.get("from", ""),
                         permalink=f"https://mail.google.com/mail/u/0/#all/{mid}",
                         text=body, disposition="not_commercial", reason=why)
                if not dry:
                    _record(d, False)
                elif why not in ("internal / desk's own mail", "calendar notification"):
                    _record(d, True)
                if not dry:
                    done()
                continue
            try:
                decisions, rows, leads = handle_mail(c, desk, mid, headers, text, images, kind, dry=dry)
            except (IntakeError, DeskWriteError) as e:
                stats["errors"] += 1
                tries = seen["failures"].get(mid, 0) + 1
                gave_up = tries >= MAX_TRIES
                _record(dict(source="mail", msg_id=mid, channel=kind, thread=thread, sender=headers.get("from", ""),
                             permalink=f"https://mail.google.com/mail/u/0/#all/{mid}",
                             text=f"{headers.get('subject', '')}\n{text}", disposition="error",
                             reason=f"{e}; " + (f"gave up after {tries} tries" if gave_up
                                                else f"retry next run (try {tries})")), dry)
                if not dry:
                    if gave_up:
                        seen["failures"].pop(mid, None)
                        done()
                    else:
                        seen["failures"][mid] = tries
                continue
            seen["failures"].pop(mid, None)
            for d in decisions:
                _record(d, dry)
            stats["rows"] += rows
            stats["leads"] += leads
            stats["parsed"] += 1
            if not dry:
                done()
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)
    stats["listed"] += len(todo)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Gmail → DealDesk order intake.")
    ap.add_argument("--dry-run", action="store_true", help="parse and print; write nothing, mark nothing")
    ap.add_argument("--since-days", type=float, default=None,
                    help="business pass: look back this many days (default: forward from the first run)")
    ap.add_argument("--skip-label-pass", action="store_true")
    a = ap.parse_args(argv)
    c = cfg()
    svc = gmail_service(c["account"])
    if svc is None:
        print("[mail_intake] mailbox not reachable yet — run "
              "your OAuth consent script "
              f"{c['account']} to authorize, then this poller goes live.", file=sys.stderr)
        return 1

    if not a.dry_run:
        try:
            import venues
            venues.mail_run(svc)
            venues.cmd_check(quiet=True)
        except Exception as e:
            print(f"[mail_intake] venue alerts failed: {e}", file=sys.stderr)

    try:
        desk = _get_state(c["desk_url"])
    except Exception as e:
        print(f"[mail_intake] desk not reachable ({e}); retry next run.", file=sys.stderr)
        return 1

    stats = {"rows": [], "leads": [], "inbound": 0, "inbound_summaries": [], "errors": 0, "walled": 0,
             "skipped": 0, "parsed": 0, "listed": 0}
    seen = load_seen()
    try:
        label_id = ensure_label(svc, PROCESSED_LABEL)
        if not a.skip_label_pass:
            label_pass(svc, c, label_id, desk, a.dry_run, stats)
        business_pass(svc, c, desk, seen, a.dry_run, stats, since_days=a.since_days)
    except Exception as e:
        print(f"[mail_intake] list failed: {e}", file=sys.stderr)
        if not a.dry_run:
            save_seen(seen)
        return 1
    if not a.dry_run:
        save_seen(seen)

    rows, leads = stats["rows"], stats["leads"]
    added = len(rows)
    print(f"[mail_intake] business pass: {stats['listed']} mail(s) looked at, {stats['parsed']} parsed, "
          f"{stats['skipped']} not commercial, {stats['walled']} blocked; added {added} draft order(s), "
          f"{len(leads)} demand lead(s), {stats['inbound']} website inbound, {stats['errors']} error(s).")
    if a.dry_run:
        return 0
    if leads or any(r.get("side") == "Bid" for r in rows):
        demand_leads.notify(leads, booked=[r for r in rows if r.get("side") == "Bid"])
    if added and c.get("notify") and os.path.exists(NOTIFY):
        summaries = [f"{'Demand' if r.get('side') == 'Bid' else 'Supply'} · {r.get('quantity', '?')}× "
                     f"{r.get('sku', '?')} @ {r.get('price', '?')} ({r.get('company', '?')})" for r in rows]
        msg = (f"📥 Desk intake — {added} draft entr" + ("y" if added == 1 else "ies") + " from email:\n" +
               "\n".join("• " + s for s in summaries[:6]) + f"\n{DESK_URL}/ → Order Book (Indicative)")
        try:
            subprocess.run(["bash", NOTIFY, msg], capture_output=True, timeout=20)
        except Exception:
            pass

    return 1 if stats["errors"] and not (added or leads or stats["parsed"]) else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""checkin_suggest.py: Who among the partners has not heard from us for too long, with a suggested line.
"""
import argparse, datetime, json, re, sys, urllib.parse, urllib.request
import bos_config as C
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = HERE / "checkin_suggest.state.json"
SLACK_TOKENS = C.SECRETS / "slack_tokens.json"
DESK_URL = C.DESK_URL
ADMIN = C.channel("admin")
OUTREACH = C.channel("outreach")
OUTREACH_SINCE = 0.0


def home(ts):
    return OUTREACH if float(ts) >= OUTREACH_SINCE else ADMIN
OWNER = C.OWNER_SLACK
EVERY_DAYS = 14
MAX_AGE = 90
OPEN_STAGES = ("Qualification", "Supply Match", "Terms Alignment", "Negotiation")
SKIP_CHANNELS = {"admin", "order-book", "general", "random"}
HELP = "Reply in this thread: `approve` (post it to {ch}) · `skip` · `edit: <new text>`"


def log(msg):
    print(f"[checkin_suggest] {datetime.datetime.now():%Y-%m-%d %H:%M} {msg}")


def slack(method, **params):
    tok = json.loads(SLACK_TOKENS.read_text())["bot"]
    req = urllib.request.Request(f"https://slack.com/api/{method}",
                                 data=urllib.parse.urlencode(params).encode(),
                                 headers={"Authorization": f"Bearer {tok}"})
    from slack_http import urlopen as slack_urlopen
    r = json.loads(slack_urlopen(req, timeout=30).read())
    if not r.get("ok"):
        raise RuntimeError(f"Slack {method}: {r.get('error')}")
    return r


def post(channel, text, thread=None):
    p = {"channel": channel, "text": text, "unfurl_links": "false", "unfurl_media": "false"}
    if thread:
        p["thread_ts"] = thread
    return slack("chat.postMessage", **p)["ts"]


def load():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {"last_propose": "", "proposals": {}}


def save(st):
    STATE.write_text(json.dumps(st, indent=1))


def desk():
    with urllib.request.urlopen(DESK_URL + "/api/state", timeout=30) as r:
        return json.loads(r.read().decode())


def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def partner_channels():
    out, cursor = {}, ""
    while True:
        r = slack("users.conversations", types="public_channel,private_channel",
                  limit=200, exclude_archived="true", cursor=cursor)
        for c in r["channels"]:
            if c["name"].endswith(C.CHANNEL_SUFFIX) and c["name"] not in SKIP_CHANNELS:
                out[c["name"]] = c["id"]
        cursor = r.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            return out


def _rfs(x):
    v = x.get("start_date") or x.get("availability") or x.get("rfs") or ""
    if not v:
        m = re.search(r"\bRFS[:\s]+([^;.,]+)", str(x.get("hard_req") or ""))
        v = m.group(1).strip() if m else ""
    return re.sub(r"\s*\bRFS\b[:\s]*", " ", str(v), flags=re.I).strip()


def describe(x, captured=""):
    nodes, gpus = str(x.get("nodes") or "").strip(), str(x.get("quantity") or "").strip()
    size = (f"{nodes} nodes" + (f" ({gpus} GPUs)" if gpus else "")) if nodes else (f"{gpus} GPUs" if gpus else "")
    sku = str(x.get("sku") or "").strip()
    term = str(x.get("term_months") or "").strip()
    bits = [" ".join(b for b in (size, sku) if b),
            f"{term} months" if term else "",
            str(x.get("region") or "").strip(),
            f"RFS {_rfs(x)}" if _rfs(x) else ""]
    line = " · ".join(b for b in bits if b)
    if captured:
        d = _date(captured)
        when = f"{d:%b} {d.day}" if d else ""
        line = (line + f" (shared {when})") if line else f"the request you shared on {when}"
    return line or "your open request"


def _date(s):
    try:
        return datetime.date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def pending_for(state, channel):
    stem = norm(channel[:-4])
    hit = lambda v: bool(stem) and bool(v) and (stem in norm(v) or norm(v) in stem and len(norm(v)) >= 4)
    out = []
    for d in state.get("deals", []):
        if d.get("stage") in OPEN_STAGES and d.get("pending") and (hit(d.get("customer")) or hit(d.get("cobroker"))):
            out.append((f"{d['id']} {d.get('dealname', '')}", describe(d)))
    return out


def draft_pending(items):
    lines = "\n".join(f"{i}. {line}" for i, (_, line) in enumerate(items, 1))
    one = len(items) == 1
    return (f"Hi all, quick status check on {'this one' if one else 'these'}: is {'it' if one else 'each'} still live?\n\n"
            f"{lines}\n\nA one-word answer is fine (live / on hold / closed). If anything moved "
            "(size, timing, term), tell me and I'll adjust.")


def demand_for(state, channel):
    stem = norm(channel[:-4])
    cutoff = datetime.date.today() - datetime.timedelta(days=MAX_AGE)
    names = lambda *v: any(stem and stem in norm(x) for x in v if x)
    from_chan = lambda x: f"#{channel} " in (x.get("source") or "") + " "
    items, kept, deal_ids, deal_keys = [], [], set(), set()

    def facts(x):
        return (set(re.findall(r"[A-Z]+\d+[A-Z]*", str(x.get("sku") or "").upper())),
                str(x.get("nodes") or "").strip(), str(x.get("quantity") or "").strip(),
                str(x.get("term_months") or "").strip())

    def covered(f, g):
        return (f[0] <= g[0] and all(not a or a == b for a, b in zip(f[1:], g[1:])))

    def add(ref, line, x):
        f = facts(x)
        if not f[0] and not f[1] and not f[2]:
            return
        if any(covered(f, g) for g in kept):
            return
        kept.append(f)
        items.append((ref, line, f))

    for d in state.get("deals", []):
        if d.get("stage") in OPEN_STAGES and names(d.get("customer")):
            deal_ids.add(d["id"])
            deal_keys.add((str(d.get("sku", "")).upper(), str(d.get("quantity", ""))))
            add(f"{d['id']} {d.get('dealname', '')}", describe(d), d)
    for o in state.get("orders", []):
        if o.get("side") != "Bid" or o.get("status") in ("Closed", "Cancelled", "Expired", "Traded"):
            continue
        if not (from_chan(o) or names(o.get("company"))):
            continue
        if o.get("deal_id") in deal_ids or (str(o.get("sku", "")).upper(), str(o.get("quantity", ""))) in deal_keys:
            continue
        cap = o.get("intake_at") or o.get("quoted") or ""
        if _date(cap) and _date(cap) < cutoff:
            continue
        add(f"{o['id']}{' (intake)' if o.get('intake') else ''}", describe(o, cap), o)
    for l in state.get("demand_leads", []):
        if l.get("status") != "open" or not (from_chan(l) or names(l.get("company"))):
            continue
        cap = l.get("captured_at") or ""
        if _date(cap) and _date(cap) < cutoff:
            continue
        add(f"{l['id']} (lead: {', '.join(l.get('missing', []))} missing)", describe(l, cap), l)

    return [(r, ln) for i, (r, ln, f) in enumerate(items)
            if not any(j != i and g != f and covered(f, g) for j, (_, _, g) in enumerate(items))]


def draft(items):
    lines = "\n".join(f"{i}. {line}" for i, (_, line) in enumerate(items, 1))
    one = len(items) == 1
    return ("Hi all, quick check-in on the demand you brought us. "
            f"Where does {'it' if one else 'each one'} stand?\n\n{lines}\n\n"
            "Still live, on hold, or closed? If size, timing or term moved, let me know "
            "and I'll line up supply accordingly.")


def cmd_propose(a):
    st = load()
    key = "last_pending" if a.pending else "last_propose"
    last = _date(st.get(key))
    if last and (datetime.date.today() - last).days < (3 if a.pending else EVERY_DAYS) - 1 and not a.force:
        log(f"off week (last round {last}); nothing proposed")
        return
    state, chans = desk(), partner_channels()
    n = 0
    for ch, cid in sorted(chans.items()):
        if a.only and norm(a.only) not in norm(ch):
            continue
        items = pending_for(state, ch) if a.pending else demand_for(state, ch)
        if not items:
            continue
        text = draft_pending(items) if a.pending else draft(items)
        refs = "\n".join(f"• `{ref}`" for ref, _ in items)
        proposal = (f":speech_balloon: *{'Still-live check' if a.pending else 'Check-in proposal'} → #{ch}* ({len(items)} {'pending deal' if a.pending else 'open demand item'}"
                    f"{'' if len(items) == 1 else 's'})\nInternal refs:\n{refs}\n\nDraft:\n"
                    + "\n".join("> " + l for l in text.split("\n")) + "\n\n" + HELP.format(ch="#" + ch))
        if a.dry_run:
            print(proposal + "\n" + "-" * 60)
            n += 1
            continue
        ts = post(OUTREACH, proposal)
        st["proposals"][ts] = {"channel": ch, "channel_id": cid, "text": text, "status": "pending",
                               "seen": ts, "at": datetime.date.today().isoformat()}
        n += 1
    if not a.dry_run:
        st[key] = datetime.date.today().isoformat()
        save(st)
    log(f"{n} check-in proposal(s){' (dry run)' if a.dry_run else ' posted to #outreach'}")


CMD = re.compile(r"^\s*(approve|approved|send|yes|ok|skip|reject|no)\s*[.!]?\s*$", re.I)
EDIT = re.compile(r"^\s*edit\s*:\s*(.+)$", re.I | re.S)


def _unslack(t):
    t = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2 (\1)", t)
    t = re.sub(r"<(https?://[^>]+)>", r"\1", t)
    return t.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def cmd_watch(a):
    st = load()
    cutoff = (datetime.date.today() - datetime.timedelta(days=EVERY_DAYS)).isoformat()
    for ts, p in st["proposals"].items():
        if p["status"] != "pending" or p["at"] < cutoff:
            continue
        msgs = slack("conversations.replies", channel=home(ts), ts=ts, oldest=p["seen"], limit=100).get("messages", [])
        for m in sorted(msgs, key=lambda x: float(x["ts"])):
            if float(m["ts"]) <= float(p["seen"]):
                continue
            p["seen"] = m["ts"]
            if m.get("user") != OWNER or m.get("bot_id") or m.get("subtype"):
                continue
            txt = m.get("text", "")
            e = EDIT.match(txt)
            if e:
                p["text"] = _unslack(e.group(1).strip())
                post(home(ts),"Draft updated. Reply `approve` to post it to #" + p["channel"] + ".", ts)
                continue
            c = CMD.match(txt)
            if not c:
                post(home(ts),"Not taken as a command. " + HELP.format(ch="#" + p["channel"]), ts)
                continue
            if c.group(1).lower() in ("skip", "reject", "no"):
                p["status"] = "skipped"
                post(home(ts),"Skipped this round.", ts)
                log(f"#{p['channel']} skipped")
                break
            sent = post(p["channel_id"], p["text"])
            p.update(status="sent", sent_ts=sent, sent_at=datetime.datetime.now().isoformat(timespec="minutes"))
            post(home(ts),f"Posted to #{p['channel']}.", ts)
            log(f"#{p['channel']} check-in sent")
            break
    save(st)


def main():
    ap = argparse.ArgumentParser(description="Biweekly partner demand check-ins via #admin.")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("propose")
    p.add_argument("--force", action="store_true", help="ignore the 14-day cadence")
    p.add_argument("--dry-run", action="store_true", help="print proposals, post nothing")
    p.add_argument("--only", help="one partner, e.g. acme")
    p.add_argument("--pending", action="store_true", help="twice-weekly 'still live?' check of deals marked Pending")
    p.set_defaults(f=cmd_propose)
    sp.add_parser("watch").set_defaults(f=cmd_watch)
    a = ap.parse_args()
    a.f(a)


if __name__ == "__main__":
    sys.exit(main())

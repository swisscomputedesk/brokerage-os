#!/usr/bin/env python3
"""match_ingest.py: Collects the evidence: Slack, mail, meetings, orders, deals.
"""
import argparse
import datetime as dt
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bos_config as C
import match_core as mc

MAX_MAIL = 8000


def log(*a):
    print(dt.datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def ingest_slack(con, reg, st, backfill):
    from conversation_sync import Slack
    sl = Slack()
    chans, cur = [], None
    while True:
        r = sl.api("users.conversations", types="public_channel,private_channel", limit=200,
                   **({"cursor": cur} if cur else {}))
        chans += r.get("channels", [])
        cur = (r.get("response_metadata") or {}).get("next_cursor")
        if not cur:
            break
    cursors = st.setdefault("slack", {})
    n = 0
    for c in chans:
        cid, cname = c["id"], c.get("name", c["id"])
        party = reg.resolve_channel(cname)
        last = 0.0 if backfill else float(cursors.get(cid, 0))
        oldest = max(0.0, last - 14 * 86400) if last else 0.0
        msgs, cur = [], None
        while True:
            kw = {"oldest": f"{oldest:.6f}"} if oldest else {}
            if cur:
                kw["cursor"] = cur
            r = sl.api("conversations.history", channel=cid, limit=200, **kw)
            msgs += r.get("messages", [])
            cur = (r.get("response_metadata") or {}).get("next_cursor")
            if not cur:
                break
            time.sleep(1.2)
        for m in list(msgs):
            if m.get("reply_count"):
                reps = sl.api("conversations.replies", channel=cid, ts=m["ts"], limit=200).get("messages", [])
                msgs += reps[1:]
                time.sleep(0.6)
        newest = last
        for m in msgs:
            if m.get("subtype") in ("channel_join", "channel_leave", "bot_add", "channel_purpose", "channel_topic"):
                continue
            text = m.get("text") or ""
            for f in m.get("files", []) or []:
                text += f"\n[file: {f.get('name', '')}]"
            if not text.strip():
                continue
            ts = float(m["ts"])
            newest = max(newest, ts)
            when = dt.datetime.fromtimestamp(ts).strftime("%F %H:%M")
            author = sl.name(m.get("user")) if m.get("user") else m.get("username", "bot")
            n += mc.put_evidence(con, {
                "id": f"slack:{cid}:{m['ts']}", "party": party, "source": "slack", "date": when,
                "title": f"#{cname}", "author": author, "text": text,
                "link": f"https://app.slack.com/client/{C.TEAM_ID}/{cid}/p{m['ts'].replace('.', '')}",
                "struct": {"channel": cname, "thread": m.get("thread_ts")}})
        cursors[cid] = newest
        con.commit()
    log(f"slack: {len(chans)} channels, {n} new/changed messages")


def ingest_gmail(con, reg, st, since):
    from google_client import gmail
    from conversation_sync import AUTOMATED_FROM, _body, _hdr, gexec, strip_quoted
    svc = gmail()
    after = int(st.get("gmail_after") or dt.datetime.fromisoformat(since).timestamp())
    q = f"after:{after - 3600} -in:spam -in:trash -in:chats -category:promotions -category:social -category:forums"
    ids, tok = [], None
    while True:
        r = gexec(svc.users().messages().list(userId="me", q=q, pageToken=tok, maxResults=500))
        ids += [m["id"] for m in r.get("messages", [])]
        tok = r.get("nextPageToken")
        if not tok:
            break
    have = {r[0] for r in con.execute("SELECT id FROM evidence WHERE source='email'")}
    todo = [i for i in ids if f"mail:{i}" not in have]
    log(f"gmail: {len(ids)} listed, {len(todo)} to fetch")
    newest, n = after, 0
    for k, mid in enumerate(todo):
        try:
            m = gexec(svc.users().messages().get(userId="me", id=mid, format="full"))
        except Exception as e:
            log("gmail get failed", mid, e)
            continue
        time.sleep(0.1)
        pl = m["payload"]
        frm, to = _hdr(pl, "From"), ", ".join(filter(None, [_hdr(pl, "To"), _hdr(pl, "Cc")]))
        ts = int(m["internalDate"]) // 1000
        newest = max(newest, ts)
        if AUTOMATED_FROM.search(frm) and not re.search(r"\(via Google (Docs|Sheets|Slides|Drive)\)", frm):
            continue
        addrs = [a.lower() for a in re.findall(r"[\w.+-]+@[\w.-]+", frm + " " + to)]
        party = None
        for a in addrs:
            party = reg.resolve_email(a)
            if party:
                break
        subj = _hdr(pl, "Subject") or "(no subject)"
        n += mc.put_evidence(con, {
            "id": f"mail:{mid}", "party": party, "source": "email",
            "date": dt.datetime.fromtimestamp(ts).strftime("%F %H:%M"), "title": subj, "author": frm,
            "text": strip_quoted(_body(pl))[:MAX_MAIL],
            "link": f"https://mail.google.com/mail/u/0/#all/{m['threadId']}",
            "struct": {"thread": m["threadId"], "participants": sorted(set(addrs)),
                       "outbound": C.OWN_DOMAIN in frm.lower()}})
        if k % 50 == 49:
            con.commit()
            st["gmail_after"] = newest
            mc.save_json(mc.INGEST_STATE, st)
            log(f"gmail: {k + 1}/{len(todo)}")
    st["gmail_after"] = newest
    con.commit()
    log(f"gmail: {n} new messages")


def apply_merges(con):
    n = 0
    for dup, canon in mc.CANONICAL.items():
        c = con.execute("UPDATE evidence SET party=? WHERE party=?", (canon, dup)).rowcount
        con.execute("UPDATE evidence_fts SET party=? WHERE party=?", (canon, dup))
        con.execute("DELETE FROM party WHERE slug=?", (dup,))
        f = mc.PROFILES / f"{dup}.json"
        if f.exists():
            f.unlink()
        n += c
    con.commit()
    log(f"merges: {n} evidence rows folded into canonical parties")


def reresolve(con, reg):
    n = 0
    for row in con.execute("SELECT id, source, title, struct FROM evidence WHERE party IS NULL").fetchall():
        s = json.loads(row["struct"] or "{}")
        p = None
        if row["source"] == "email":
            for a in s.get("participants", []):
                p = reg.resolve_email(a)
                if p:
                    break
        elif row["source"] == "slack":
            p = reg.resolve_channel(s.get("channel") or row["title"])
        if p:
            con.execute("UPDATE evidence SET party=? WHERE id=?", (p, row["id"]))
            con.execute("UPDATE evidence_fts SET party=? WHERE id=?", (p, row["id"]))
            n += 1
    con.commit()
    log(f"re-resolved {n} orphan rows")


def _section(text, name):
    m = re.search(rf"^## {name}\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def ingest_meetings(con, reg):
    n = 0
    for f in sorted(mc.MEETINGS_DIR.glob("20*.md")):
        t = f.read_text(errors="ignore")
        if mc.BLOCK_RE.search(t[:3000]):
            continue
        date = (re.search(r"^date:\s*(\S+)", t, re.M) or [None, f.name[:10]])[1]
        title = (re.search(r'^title:\s*"?(.*?)"?$', t, re.M) or [None, f.stem])[1]
        link = (re.search(r"^web_url:\s*(\S+)", t, re.M) or [None, ""])[1]
        parties = set()
        for em in re.findall(r"[\w.+-]+@[\w.-]+\.\w+", _section(t, "Attendees") + " " + t[:1500]):
            p = reg.resolve_email(em)
            if p:
                parties.add(p)
        tl = " " + re.sub(r"[^a-z0-9]+", " ", title.lower()) + " "
        for alias, slug in reg.by_alias.items():
            if len(alias) >= 4 and f" {alias} " in tl:
                parties.add(slug)
        body = "\n\n".join(x for x in [
            "SUMMARY:\n" + _section(t, "Summary"), "ACTION ITEMS:\n" + _section(t, "Action items"),
            "TRANSCRIPT:\n" + _section(t, "Transcript")] if len(x) > 20)
        for p in (parties or {None}):
            n += mc.put_evidence(con, {"id": f"meet:{f.stem}:{p or '-'}", "party": p, "source": "meeting",
                                       "date": str(date), "title": title, "author": "granola", "text": body,
                                       "link": link, "struct": {"file": str(f), "parties": sorted(filter(None, parties))}})
    con.commit()
    log(f"meetings: {n} new/changed")


def ingest_negotiations(con, reg):
    n = 0
    for f in mc.NEG_DIR.glob("*.md"):
        if f.name == "index.md":
            continue
        t = f.read_text(errors="ignore")
        comp = (re.search(r"^company:\s*(.+)$", t, re.M) or [None, f.stem])[1].strip()
        p = reg.resolve(comp) or reg.resolve(f.stem)
        last = (re.search(r"^last_activity:\s*(\S+)", t, re.M) or [None, ""])[1]
        n += mc.put_evidence(con, {"id": f"neg:{f.stem}", "party": p, "source": "negotiation", "date": last,
                                   "title": f"{comp} — negotiation status", "author": "conversation_sync",
                                   "text": t, "link": str(f)})
    con.commit()
    log(f"negotiations: {n} new/changed")


def _line(d, keys):
    return " · ".join(f"{k}={d[k]}" for k in keys if d.get(k) not in (None, "", []))


def ingest_desk(con, reg):
    st = mc.desk_state()
    n = 0
    okeys = ["side", "company", "sku", "nodes", "quantity", "price", "currency", "region", "term_months", "status",
             "availability", "tenancy", "interconnect", "payment_terms", "hard_req", "comment", "additional_info",
             "source", "quoted"]
    for o in st.get("orders", []):
        p = reg.resolve(o.get("company"))
        n += mc.put_evidence(con, {"id": f"order:{o['id']}", "party": p, "source": "order",
                                   "date": o.get("quoted") or (o.get("updated_at") or "")[:10],
                                   "title": f"{o.get('side')} {o.get('sku')} {o.get('nodes')}N — {o.get('company')}",
                                   "author": "dealdesk", "text": _line(o, okeys), "link": "dealdesk:orders", "struct": o})
    dkeys = ["stage", "customer", "supplier", "sku", "nodes", "quantity", "term_months", "region", "country",
             "deal_type", "supply_price", "demand_price", "hard_req", "additional_info", "dealname"]
    for d in st.get("deals", []):
        for side, who in (("buyer", d.get("customer")), ("supplier", d.get("supplier"))):
            p = reg.resolve(who)
            if who:
                n += mc.put_evidence(con, {"id": f"deal:{d['id']}:{side}", "party": p, "source": "deal",
                                           "date": (d.get("updated_at") or d.get("closedate") or "")[:10],
                                           "title": d.get("dealname") or d["id"], "author": "dealdesk",
                                           "text": f"[{side} side] " + _line(d, dkeys), "link": "dealdesk:deals",
                                           "struct": {**{k: d.get(k) for k in dkeys}, "side": side, "id": d["id"]}})
    for l in st.get("demand_leads", []):
        src = l.get("source") or ""
        ch = re.search(r"#([\w-]+)", src)
        p = reg.resolve(l.get("company")) or (reg.resolve_channel(ch.group(1)) if ch else None)
        n += mc.put_evidence(con, {"id": f"lead:{l['id']}", "party": p, "source": "lead",
                                   "date": l.get("captured_at") or "", "title": f"demand lead {l.get('sku')}",
                                   "author": "dealdesk", "text": json.dumps(l, ensure_ascii=False)[:3000],
                                   "link": "dealdesk:leads", "struct": l})
    for a in st.get("accounts", []):
        if a.get("removed") or a.get("merged_into"):
            continue
        p = reg.resolve(a["name"])
        n += mc.put_evidence(con, {"id": f"acct:{a['id']}", "party": p, "source": "account",
                                   "date": a.get("updated") or "", "title": f"{a['name']} ({a.get('kind')}, {a.get('stage')})",
                                   "author": "dealdesk", "text": f"stage: {a.get('stage')}\nnext step: {a.get('next_step')}\n{a.get('note') or ''}",
                                   "link": "dealdesk:accounts"})
    for b in st.get("brokers", []):
        p = reg.resolve(b["name"])
        n += mc.put_evidence(con, {"id": f"broker:{b['id']}", "party": p, "source": "account",
                                   "date": b.get("last_interaction") or "", "title": f"{b['name']} (broker, {b.get('stage')})",
                                   "author": "dealdesk", "text": f"next step: {b.get('next_step')}\n{b.get('notes') or ''}",
                                   "link": "dealdesk:brokers"})
    con.commit()
    log(f"desk: {n} new/changed")


def ingest_wiki(con, reg):
    by = {}
    for f in mc.read_jsonl(mc.WIKI_FACTS):
        if f.get("status") == "current" and not f.get("valid_to"):
            by.setdefault(f["subject"], []).append(f)
    n = 0
    for subj, fs in by.items():
        p = reg.resolve(subj) or (subj if subj in reg.parties else None)
        if not p:
            continue
        txt = "\n".join(f"{f['predicate']}: {f['object']} (since {f.get('valid_from')}, {f.get('confidence')})" for f in fs)
        n += mc.put_evidence(con, {"id": f"wiki:{subj}", "party": p, "source": "wiki",
                                   "date": max(str(f.get("valid_from") or "") for f in fs), "title": f"wiki facts: {subj}",
                                   "author": "wiki", "text": txt, "link": f"wiki/entities/{subj}.md"})
    con.commit()
    log(f"wiki: {n} new/changed")


def ingest_feed(con, reg):
    feed = mc.load_json(mc.FD / "conversation_activity.json", {})
    have = {r[0] for r in con.execute("SELECT id FROM evidence WHERE source IN ('slack','email')")}
    n = 0
    for k, m in (feed.get("messages") or {}).items():
        p = reg.resolve(m.get("company"))
        if not p and m.get("channel") == "slack":
            p = reg.resolve_channel(m.get("title"))
        if not p:
            for a in m.get("participants", []) + [m.get("from") or ""]:
                p = reg.resolve_email(a)
                if p:
                    break
        n += mc.put_evidence(con, {"id": f"feed:{k}", "party": p, "source": "feed:" + (m.get("channel") or ""),
                                   "date": m.get("date", ""), "title": m.get("title", ""), "author": m.get("from", ""),
                                   "text": m.get("snippet", ""), "link": m.get("link", "")})
    con.commit()
    log(f"feed: {n} new/changed ({len(have)} full slack/email rows already present)")


def stats(con):
    print("by source:")
    for r in con.execute("SELECT source, count(*) n, count(party) attributed, max(date) newest FROM evidence GROUP BY source ORDER BY n DESC"):
        print(f"  {r['source']:<14} {r['n']:>6}  attributed {r['attributed']:>6}  newest {r['newest']}")
    print("parties:", con.execute("SELECT count(*) FROM party").fetchone()[0],
          "with evidence:", con.execute("SELECT count(DISTINCT party) FROM evidence WHERE party IS NOT NULL").fetchone()[0])
    for r in con.execute("SELECT party, count(*) n FROM evidence WHERE party IS NOT NULL GROUP BY party ORDER BY n DESC LIMIT 15"):
        print(f"  {r['party']:<28} {r['n']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--since", default="2026-07-01")
    ap.add_argument("--only", default="")
    ap.add_argument("--stats", action="store_true")
    a = ap.parse_args()
    con = mc.db()
    if a.stats:
        return stats(con)
    reg = mc.Registry()
    reg.save(con)
    con.commit()
    st = mc.load_json(mc.INGEST_STATE, {})
    if a.backfill:
        st.pop("gmail_after", None)
    only = set(filter(None, a.only.split(",")))
    steps = [("desk", lambda: ingest_desk(con, reg)), ("negotiations", lambda: ingest_negotiations(con, reg)),
             ("meetings", lambda: ingest_meetings(con, reg)), ("wiki", lambda: ingest_wiki(con, reg)),
             ("feed", lambda: ingest_feed(con, reg)),
             ("slack", lambda: ingest_slack(con, reg, st, a.backfill)),
             ("gmail", lambda: ingest_gmail(con, reg, st, a.since))]
    for name, fn in steps:
        if only and name not in only:
            continue
        try:
            fn()
        except Exception as e:
            log(f"{name} FAILED: {e!r}")
        mc.save_json(mc.INGEST_STATE, st)
    reresolve(con, reg)
    apply_merges(con)
    st["last_run"] = mc.now_iso()
    mc.save_json(mc.INGEST_STATE, st)


if __name__ == "__main__":
    main()

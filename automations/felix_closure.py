#!/usr/bin/env python3
"""felix_closure.py: Is the order over? Reads the channel, the board, mail and calls before every message.
"""
import datetime as dt
import bos_config as C
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path

CORPUS = C.DATA / "match" / "corpus.db"
AFTER_MAX = 220
AFTER_HEAD = 70
BEFORE = 10
MSG_CUT = 700
RECORD_MAX = 12
STATES = ("open", "closed", "not_theirs", "changed", "unclear")
STOP = ("closed", "not_theirs", "changed")

HINT = re.compile(
    r"no[\s-]?go\b|no longer (?:available|looking|interested|need)|not available any ?more|\bclosed\b|off the table|"
    r"withdr[ae]w\w*|\bpulled\b|\bsold\b|\bpass(?:ed|ing)? on\b|\bdeclin\w+|went with|\bcancel\w+|\bdead\b|"
    r"not (?:moving|going) (?:forward|ahead)|(?:won't|will not|can't|cannot) proceed|off[\s-]?market|"
    r"decided not to|not engag\w+|fell through|no deal|lost (?:it|the deal)|signed (?:with|elsewhere)", re.I)
_WS = re.compile(r"\s+")

SCHEMA = {
    "type": "object",
    "properties": {
        "state": {"type": "string", "enum": list(STATES)},
        "orders": {"type": "array", "items": {"type": "string"}},
        "ref": {"type": "string"},
        "quote": {"type": "string"},
        "reason": {"type": "string"},
        "party_role": {"type": "string", "enum": ["seller", "buyer", "both", "unclear"]},
        "role_ref": {"type": "string"},
        "role_quote": {"type": "string"},
    },
    "required": ["state", "orders", "ref", "quote", "reason", "party_role", "role_ref", "role_quote"],
}

SYSTEM = ("You check a GPU capacity broker's order book. You read what was said and decide whether an order is "
          "still open. You go by the words on the page, never by silence or by what is likely. You answer in JSON.")


def squash(s):
    return _WS.sub(" ", str(s or "")).strip().lower()


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")


def _day(ts):
    return dt.datetime.fromtimestamp(float(ts)).strftime("%-d %b %H:%M")


def channel_messages(sl, cid, anchor_ts):
    after, cur = [], None
    for _ in range(8):
        kw = {"cursor": cur} if cur else {}
        d = sl.api("conversations.history", channel=cid, oldest=f"{float(anchor_ts) - 0.000001:.6f}", limit=200, **kw)
        if not d.get("ok"):
            return None
        after += d.get("messages") or []
        cur = (d.get("response_metadata") or {}).get("next_cursor")
        if not cur:
            break
    after.sort(key=lambda m: float(m["ts"]))
    d = sl.api("conversations.history", channel=cid, latest=f"{float(anchor_ts) - 0.000001:.6f}", limit=BEFORE)
    before = sorted(d.get("messages") or [], key=lambda m: float(m["ts"])) if d.get("ok") else []
    return before, after


def thin(after):
    if len(after) <= AFTER_MAX:
        return after, 0
    cut = len(after) - AFTER_MAX
    return after[:AFTER_HEAD] + after[-(AFTER_MAX - AFTER_HEAD):], cut


def record_lines(desk, orders, parties, since, skip_cid=""):
    out = []
    names = {squash(p) for p in parties if p}
    ids = {o.get("id") for o in orders}

    def mine(v):
        v = squash(v)
        return bool(v) and any(n and (n in v or v in n) for n in names)
    for o in desk.get("orders") or []:
        if not isinstance(o, dict) or o.get("id") in ids or not mine(o.get("company")):
            continue
        if o.get("status") not in ("Expired", "Traded"):
            continue
        last = next((h for h in reversed(o.get("history") or []) if isinstance(h, dict) and h.get("why")), {})
        out.append({"kind": "board", "date": str(o.get("updated_at") or "")[:10], "link": "",
                    "who": "desk record", "role": "record",
                    "text": f"order {o.get('id')} {o.get('side')} {o.get('nodes') or '?'} nodes {o.get('sku') or ''} "
                            f"is {o.get('status')}. Reason on file: {str(last.get('why') or '')[:300]}"})
    for d in desk.get("deals") or []:
        if not isinstance(d, dict) or not (mine(d.get("customer")) or mine(d.get("supplier"))):
            continue
        if str(d.get("updated_at") or "")[:10] < since:
            continue
        out.append({"kind": "board", "date": str(d.get("updated_at") or "")[:10], "link": "", "who": "desk record",
                    "role": "record",
                    "text": f"deal {d.get('id')}: {d.get('customer')} with {d.get('supplier')}, {d.get('nodes') or '?'} nodes "
                            f"{d.get('sku') or ''}, stage {d.get('stage')}. {str(d.get('next_step') or '')[:200]}"})
    out = out[:6]
    if CORPUS.exists():
        try:
            con = sqlite3.connect(f"file:{CORPUS}?mode=ro", uri=True, timeout=5)
            slugs = sorted({slug(p) for p in parties if slug(p)})
            rows = []
            for s in slugs:
                rows += con.execute(
                    "select id, source, date, title, author, text, link from evidence "
                    "where (party = ? or party like ?) and date >= ? order by date desc limit 400",
                    (s, s + "-%", since)).fetchall()
            con.close()
            seen, picked = set(), []
            for rid, source, date, title, author, text, link in rows:
                if rid in seen or (skip_cid and skip_cid in str(rid)) or str(source).startswith("feed:"):
                    continue
                seen.add(rid)
                m = HINT.search(text or "")
                if not m:
                    continue
                a = max(0, m.start() - 320)
                picked.append({"kind": str(source), "date": str(date)[:16], "link": link or "",
                               "who": (author or title or source or "")[:60], "role": "record",
                               "text": _WS.sub(" ", (text or "")[a:a + MSG_CUT])})
            out += picked[:RECORD_MAX - len(out)]
        except Exception:
            pass
    return out


def build(sl, desk, c, orders, owner_ids, own, user_name, permalink, since_ts=None):
    anchored = bool(c.get("origin_ts") or c.get("root_ts"))
    start = c.get("origin_ts") or c.get("root_ts") or since_ts or (time.time() - 30 * 86400)
    got = channel_messages(sl, c["cid"], start)
    if got is None:
        return None
    before, after = got
    thread = []
    if c.get("root_ts"):
        thread = [m for m in (sl.thread(c["cid"], c["root_ts"]) or []) if m.get("ts") != c["root_ts"]]
    after, cut = thin(after)
    refs, lines = {}, []

    def add(tag, m, root=""):
        text = (m.get("text") or "").strip()
        if not text:
            return
        uid = m.get("user") or ""
        role = "desk" if uid in owner_ids else "felix" if own(m) else "them"
        who = "DESK (the owner)" if role == "desk" else "DESK ASSISTANT (Felix)" if role == "felix" else user_name(uid)
        refs[tag] = {"text": text, "ts": m["ts"], "who": who, "role": role, "date": _day(m["ts"]), "uid": uid,
                     "link": permalink(c["cid"], m["ts"], root)}
        lines.append(f"[{tag}] {_day(m['ts'])} · {who}: {_WS.sub(' ', text)[:MSG_CUT]}")
    for i, m in enumerate(before):
        add(f"b{i + 1}", m)
    lines.append("---- the order was booked from the next message ----" if anchored else
                 "---- the order was first said around here (no single message is on file) ----")
    for i, m in enumerate(after):
        if cut and i == AFTER_HEAD:
            lines.append(f"---- {cut} messages left out ----")
        add(f"m{i}", m)
    if thread:
        lines.append("---- replies in the thread of m0 ----")
        for i, m in enumerate(thread):
            add(f"t{i + 1}", m, c["root_ts"])
    first = after[0]["ts"] if (after and anchored) else start
    since = dt.datetime.fromtimestamp(float(first)).strftime("%Y-%m-%d")
    parties = {o.get("company") for o in orders} | {c.get("company")}
    rec = record_lines(desk, orders, parties, since, skip_cid=c["cid"])
    if rec:
        lines.append("---- the rest of the record on this company since then (board, mail, calls, other channels) ----")
        for i, r in enumerate(rec):
            tag = f"r{i + 1}"
            refs[tag] = dict(r, ts="")
            lines.append(f"[{tag}] {r['date']} · {r['kind']} · {r['who']}: {r['text']}")
    first = float(first)
    last = max([float(r["ts"]) for r in refs.values() if r.get("ts")] or [0.0])
    sig = hashlib.sha1(json.dumps([sorted(o.get("id") for o in orders), f"{last:.6f}", len(after), len(thread),
                                   [r["text"][:80] for r in rec]]).encode()).hexdigest()[:16]
    return {"lines": lines, "refs": refs, "sig": sig, "anchored": anchored,
            "n_after": max(0, len(after) - (1 if anchored else 0)) + len(thread) + cut,
            "n_record": len(rec), "last_ts": last, "first_ts": first}


def prompt(c, orders, summary, mat):
    book = "\n".join(
        f"- {o.get('id')}: booked as a {'REQUEST (they want capacity)' if o.get('side') == 'Bid' else 'OFFER (they have capacity to rent out)'} "
        f"of {o.get('company')}: {summary(o)}. Note on file: {str(o.get('comment') or '')[:300]}" for o in orders)
    return f"""The desk's assistant is about to write to the people in Slack channel #{c.get('channel')} with questions about the
order(s) below. Before it does, decide whether each order is still open. The booking was made by software {'from message m0' if mat['anchored'] else 'from this conversation'}
and can itself be wrong.

ORDERS
{book}

WHAT WAS SAID (same channel, oldest first; DESK is the broker desk itself)
{chr(10).join(mat['lines'])}

Answer with one state for the orders it applies to:
- "closed": after the order was booked someone says in words that it is off. It counts whoever says it, the desk
  included. It must be about THIS order (the same capacity or the same need), not about something else in the channel.
  What closes what:
  a REQUEST is closed when the need is gone: filled elsewhere, cancelled, no longer wanted. The buyer turning down one
  particular offer does NOT close their request; they still need capacity.
  an OFFER is closed when the capacity is gone: sold, withdrawn, pulled by the supplier, a no go. One buyer passing on it
  does NOT close the offer.
- "not_theirs": the booking is wrong about whose it is. Example: the nodes in m0 are supply the desk showed this company
  and they (or their client) are the interested buyer, yet it is booked as their offer. Asking them "where are your nodes"
  or "what is your price" would make no sense.
- "changed": it is alive but the talk has moved to another shape (another supplier, date or size) and the booked order no
  longer describes what is being discussed.
- "open": none of the above. Silence, slowness, "waiting for a reply", haggling and open questions are all "open".
- "unclear": you cannot tell from this page.

If both "closed" and "not_theirs" hold, answer "closed". Prefer "open" unless the words are on the page.
"orders": the ids the state applies to (all of them if it applies to all).
"ref": the id in square brackets of the ONE line that shows it best, for example "m17". Empty for "open".
"quote": up to 200 characters copied exactly, character for character, from that line. Empty for "open".
"reason": one plain sentence.

Separately, which side of a trade is {c.get('company') or 'the party'} (the people who are not DESK) on in the LATEST
exchange about capacity, whatever the booking says? A channel can carry both directions over time: go by the newest lines.
- "buyer": they want capacity, for themselves or for a client. Asking the desk about capacity the DESK offered (how many,
  price, duration, location, "is that including the fee") makes them a buyer, also when they are a broker.
- "seller": they have capacity to rent out, or a supplier or client of theirs does ("we have this available"), or they
  answer the desk's questions about their hardware.
- "both": the latest exchange really runs in both directions. "unclear": no capacity talk from them, or you cannot tell.
"party_role": one of those. "role_ref": the id of the line that shows it best (empty when unclear).
"role_quote": up to 200 characters copied exactly from that line (empty when unclear)."""


def verify_role(res, mat):
    role = str((res or {}).get("party_role") or "").lower()
    if role not in ("seller", "buyer", "both"):
        return {"party_role": "unclear" if role else ""}
    q = squash(res.get("role_quote"))
    refs = mat["refs"]
    r = refs.get(str(res.get("role_ref") or "").strip("[] "))
    if not (len(q) >= 4 and r and q in squash(r["text"])):
        r = next((x for x in refs.values() if len(q) >= 4 and q in squash(x["text"])), None)
    if not r or r.get("role") == "felix":
        return {"party_role": "unclear"}
    return {"party_role": role, "role_quote": _WS.sub(" ", str(res.get("role_quote"))).strip()[:220],
            "role_who": r["who"], "role_date": r["date"], "role_link": r.get("link") or ""}


def words_role(mat, user=""):
    import felix_side
    lines = [dict(r, tag=t, role="other" if (user and r.get("role") == "them" and r.get("uid") and r["uid"] != user) else r.get("role"))
             for t, r in mat["refs"].items() if r.get("ts")]
    lines.sort(key=lambda r: float(r["ts"]))
    return felix_side.role_from_lines(lines)


def party_lines(mat, user=""):
    rows = [r for t, r in mat["refs"].items() if r.get("ts") and not t.startswith("b") and r.get("role") == "them"
            and (not user or not r.get("uid") or r["uid"] == user)]
    rows.sort(key=lambda r: float(r["ts"]))
    return [r["text"][:600] for r in rows][-40:]


def verify(res, mat, order_ids):
    if not isinstance(res, dict) or res.get("state") not in STATES:
        return {"state": "unclear", "orders": [], "quote": "", "reason": "no usable answer", "ref": ""}
    out = {"state": res["state"], "reason": str(res.get("reason") or "")[:300], "ref": "", "quote": "",
           "orders": [i for i in res.get("orders") or [] if i in order_ids] or list(order_ids)}
    if out["state"] in ("open", "unclear"):
        return out
    q = squash(res.get("quote"))
    refs = mat["refs"]
    hit = None
    if len(q) >= 12:
        r = refs.get(str(res.get("ref") or "").strip("[] "))
        if r and q in squash(r["text"]):
            hit = str(res.get("ref")).strip("[] ")
        else:
            hit = next((k for k, r in refs.items() if q in squash(r["text"])), None)
    if not hit:
        out.update(state="unclear", reason="the words given for it are not in what was read: " + out["reason"])
        return out
    r = refs[hit]
    out.update(ref=hit, quote=_WS.sub(" ", str(res.get("quote"))).strip()[:220], who=r["who"], role=r["role"],
               date=r["date"], link=r.get("link") or "", ts=str(r.get("ts") or ""))
    return out


def by_words(mat, order_ids):
    for tag, r in mat["refs"].items():
        if (tag == "m0" and mat.get("anchored")) or tag.startswith("b") or r.get("role") == "felix":
            continue
        m = HINT.search(r["text"])
        if m:
            a = max(0, m.start() - 80)
            return {"state": "unclear", "orders": list(order_ids), "ref": tag, "role": r["role"], "who": r["who"],
                    "date": r["date"], "link": r.get("link") or "", "ts": str(r.get("ts") or ""), "quote": _WS.sub(" ", r["text"][a:a + 200]).strip(),
                    "reason": "closing words were said after the order was booked; not judged"}
    return {"state": "open", "orders": list(order_ids), "ref": "", "quote": "", "reason": "no closing words after it"}


def check(sl, desk, c, orders, owner_ids, own, user_name, permalink, summary, judge, prev=None, since_ts=None):
    mat = build(sl, desk, c, orders, owner_ids, own, user_name, permalink, since_ts=since_ts)
    if mat is None:
        return None
    words = words_role(mat, c.get("user") or "")
    them = party_lines(mat, c.get("user") or "")
    if prev and prev.get("sig") == mat["sig"] and prev.get("state") in STATES and (judge is None or "party_role" in prev):
        prev["words"], prev["them"] = words, them
        return prev
    ids = [o["id"] for o in orders]
    base = {"sig": mat["sig"], "n_after": mat["n_after"], "n_record": mat["n_record"], "at": time.time(),
            "first_ts": mat["first_ts"], "last_ts": mat["last_ts"], "words": words, "them": them}
    if mat["n_after"] == 0 and mat["n_record"] == 0:
        return dict(base, state="open", orders=ids, quote="", ref="", reason="nothing was said after the first message")
    if judge is None:
        return dict(base, **by_words(mat, ids))
    res = judge(prompt(c, orders, summary, mat), SCHEMA, SYSTEM)
    if res is None:
        return None
    return dict(base, **verify(res, mat, ids), **verify_role(res, mat))


def read_note(f):
    if not f:
        return ""
    first = dt.datetime.fromtimestamp(float(f["first_ts"]))
    days = (dt.datetime.now() - first).days
    said = f"first said {first.strftime('%-d %b')}" + (f" ({days} days ago)" if days >= 2 else "")
    rec = f" and {f['n_record']} other records" if f.get("n_record") else ""
    head = f"read: {said} · {f['n_after']} later messages in the channel{rec}"
    if f.get("state") == "open":
        return head + " · nothing closes it"
    return head + f" · not sure it is still open: {str(f.get('reason') or '')[:180]}"

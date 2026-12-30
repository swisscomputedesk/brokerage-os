#!/usr/bin/env python3
"""felix_inbox.py: The Felix page of the desk: every waiting draft next to the order and the last messages of the channel.
"""
import datetime as dt
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bos_config as C
import felix_catalog as cat

OUT = C.DATA / "felix" / "inbox.json"
CONTEXT_MSGS = 8
ROLE = {"Bid": "buyer", "Offer": "supplier"}
KIND = {"ask": "Ask", "nudge": "Reminder", "alive": "Still live?", "wrapup": "Thank-you", "close": "Is it over?", "side": "Which side?",
        "round": "Confirmation round"}
FIELDS = ("sku", "nodes", "quantity", "term_months", "availability", "price", "price_range", "region", "interconnect",
          "payment_terms", "end_user", "ownership", "hw_status")


def _iso(ts):
    try:
        return dt.datetime.fromtimestamp(float(ts)).isoformat(timespec="minutes")
    except Exception:
        return ""


def _plain(sl, F, text):
    t = F.MENTION.sub(lambda m: "@" + sl.name(m.group(1)), text or "")
    t = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2", t)
    t = re.sub(r"<(https?://[^>]+)>", r"\1", t)
    return t.replace("&gt;", ">").replace("&lt;", "<").replace("&amp;", "&")


def _order(o):
    side = o.get("side")
    miss = cat.missing(o, 1) + [k for k in cat.missing(o, 2) if k in ("payment_terms", "end_user", "ownership", "hw_status")]
    return {"id": o.get("id"), "company": o.get("company"), "side": side, "role": ROLE.get(side, "party"),
            "status": o.get("status"), "summary": cat.summary(o),
            "known": {k: str(o[k]) for k in FIELDS if str(o.get(k) or "").strip() not in ("", "None", "TBD")},
            "missing": [(cat.entry(side, k) or {"label": k})["label"] for k in dict.fromkeys(miss)]}


def context(sl, F, c, cache):
    cid, root = c.get("cid"), c.get("root_ts") or c.get("origin_ts")
    if not cid:
        return []
    key = (cid, root)
    if key in cache:
        return cache[key]
    msgs = {}
    if root:
        for m in sl.thread(cid, root) or []:
            m["_where"] = "thread"
            msgs[m["ts"]] = m
    d = sl.api("conversations.history", channel=cid, limit=12)
    for m in d.get("messages") or [] if d.get("ok") else []:
        if float(m["ts"]) >= float(c.get("origin_ts") or 0) - 1:
            m.setdefault("_where", "channel")
            msgs.setdefault(m["ts"], m)
    me = sl.whoami()
    out = []
    for m in sorted(msgs.values(), key=lambda m: float(m["ts"]))[-CONTEXT_MSGS:]:
        if m.get("subtype") in ("channel_join", "channel_leave"):
            continue
        who = ("Felix" if (m.get("user") == me or m.get("bot_id")) else
               "Owner" if m.get("user") in F.OWNER else sl.name(m.get("user")))
        out.append({"ts": m["ts"], "at": _iso(m["ts"]), "who": who, "where": m["_where"],
                    "mine": who in ("Felix", "Owner"), "text": _plain(sl, F, m.get("text"))[:900],
                    "link": F.permalink(cid, m["ts"], root if m["_where"] == "thread" else "")})
    cache[key] = out
    time.sleep(0.3)
    return out


def build(st, desk, F, sl):
    by_id = {o.get("id"): o for o in desk.get("orders") or [] if isinstance(o, dict)}
    muted = st.get("muted") or {}
    convs = {k: c for k, c in (st.get("convs") or {}).items() if c.get("cid") not in muted}
    cache = {}
    items = []
    for p in sorted(st.get("pending") or [], key=lambda p: p["n"]):
        c = convs.get(p.get("conv")) or (st.get("gates") or {}).get(p.get("conv")) or {}
        os_ = [by_id[i] for i in p.get("orders") or c.get("orders") or [] if i in by_id]
        it = {"n": p["n"], "ref": f"F{p['n']}", "kind": p.get("kind"), "kind_label": KIND.get(p.get("kind"), p.get("kind")),
              "created": _iso(p.get("created")), "age_h": int((time.time() - p.get("created", time.time())) / 3600),
              "card": F.permalink(p.get("admin_ch") or F.BOOK, p["admin_ts"]) if p.get("admin_ts") else "",
              "channel": c.get("channel", ""), "company": (os_[0].get("company") if os_ else c.get("company")) or "",
              "to": re.sub(r"^to:\s*", "", p.get("to") or ""), "rel": p.get("rel", "direct"),
              "asks": [(cat.entry(os_[0].get("side") if os_ else "", k) or {"label": k})["label"] for k in p.get("keys") or []],
              "read": c.get("read_note") or "", "orders": [_order(o) for o in os_]}
        if p.get("kind") == "round":
            it["round"] = [{"k": k, "channel": x.get("channel"), "company": x.get("company"), "orders": x.get("orders"),
                            "text": _plain(sl, F, x.get("text"))} for k, x in enumerate(p.get("items") or [], 1)]
            it["company"] = f"{len(it['round'])} parties"
        else:
            it["draft"] = p.get("text") or ""
            it["draft_plain"] = _plain(sl, F, p.get("text"))
            it["mentions"] = {"@" + sl.name(u): f"<@{u}>" for u in F.MENTION.findall(p.get("text") or "")}
            if p.get("kind") in ("close", "side"):
                it["finding"] = p.get("finding") or {}
            try:
                it["context"] = context(sl, F, c, cache)
            except Exception as e:
                it["context"], it["context_error"] = [], str(e)[:200]
            if c.get("cid") and (c.get("root_ts") or c.get("origin_ts")):
                it["thread"] = F.permalink(c["cid"], c.get("root_ts") or c["origin_ts"])
        items.append(it)

    t = time.time()
    needs, running = [], []
    for n in reversed(st.get("notices") or []):
        c = convs.get(n.get("conv")) or {}
        if n.get("kind") != "needs" or t - n.get("at", 0) > 7 * 86400:
            continue
        if c and (c.get("status") == "closed" or float(c.get("owner_last") or 0) > n.get("at", 0)):
            continue
        needs.append({"at": _iso(n["at"]), "text": n["text"], "channel": c.get("channel", ""), "company": c.get("company", ""),
                      "thread": F.permalink(c["cid"], c.get("root_ts")) if c.get("cid") and c.get("root_ts") else ""})
    for c in convs.values():
        os_ = [by_id[i] for i in c.get("orders") or [] if i in by_id and by_id[i].get("status") in ("Indicative", "Active")]
        if not os_ or any(p.get("conv") == c.get("key") for p in st.get("pending") or []):
            continue
        row = {"company": c.get("company"), "channel": c.get("channel"), "orders": [_order(o) for o in os_],
               "status": c.get("status"), "last_out": _iso(c.get("last_out_at")) if c.get("last_out_at") else "",
               "thread": F.permalink(c["cid"], c.get("root_ts")) if c.get("cid") and c.get("root_ts") else ""}
        if c.get("status") == "stale":
            row["why"] = "No answer after two reminders. Over to you."
            needs.append(row)
        elif c.get("status") == "third":
            row["why"] = "The message came from another company, Felix stays out."
            needs.append(row)
        elif c.get("status") == "waiting" and c.get("last_out_at"):
            row["next"] = ("on hold" if c.get("hold_until", 0) > t else "they answered, next round coming"
                           if c.get("got_reply") else f"reminder {c.get('nudges', 0) + 1}" if c.get("nudges", 0) < len(F.NUDGE_BDAYS)
                           else "handed to you if still silent")
            running.append(row)
    running.sort(key=lambda r: r["last_out"], reverse=True)
    snap = {"built": dt.datetime.now().isoformat(timespec="seconds"), "enabled": st.get("enabled", True),
            "auto": st.get("auto") or [],
            "muted": [dict(m, cid=cid) for cid, m in sorted((st.get("muted") or {}).items(), key=lambda x: x[1].get("channel") or "")],
            "items": items, "needs": needs, "running": running}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=1))
    tmp.replace(OUT)
    return f"inbox: {len(items)} items, {len(needs)} need you, {len(running)} running"


def main(argv):
    import felix as F
    import desk_api
    if argv[:1] == ["build"]:
        print("FELIX_INBOX: " + build(F.load_state(), desk_api.get_state(), F, F.Slack("bot")))
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

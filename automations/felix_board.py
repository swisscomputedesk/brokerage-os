#!/usr/bin/env python3
"""felix_board.py: The Felix board: one Slack canvas, rewritten on every run, with what waits, what runs and what is done.
"""
import datetime as dt
import hashlib
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bos_config as C
import felix_catalog as cat

NOTICE_DAYS = 7
ROLE = {"Bid": "buyer", "Offer": "supplier"}
KIND = {"ask": "ask", "nudge": "reminder", "alive": "still live?", "wrapup": "thank-you", "close": "is it over?", "side": "which side?",
        "round": "confirmation round"}


def _label(side, k):
    return (cat.entry(side, k) or {"label": k})["label"].lower()


def _day(t):
    return dt.date.fromtimestamp(t).strftime("%a %-d %b") if t else "?"


def _add_bdays(t, n):
    d = dt.date.fromtimestamp(t)
    while n > 0:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d.strftime("%a %-d %b")


def _what(orders):
    if not orders:
        return ""
    role = ROLE.get(orders[0].get("side"), "party")
    rel = (orders[0].get("rebuild") or {}).get("rel")
    if rel == "relay":
        role = f"broker for a {role}"
    return role + " · " + "; ".join(cat.summary(o) for o in orders)


def _md(s):
    s = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"[\2](\1)", s or "")
    s = re.sub(r"<(https?://[^>]+)>", r"\1", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"**\1**", s)
    return s


def build(st, desk, F):
    t = time.time()
    by_id = {o.get("id"): o for o in desk.get("orders") or [] if isinstance(o, dict)}
    muted = st.get("muted") or {}
    convs = {k: c for k, c in (st.get("convs") or {}).items() if c.get("cid") not in muted}

    def orders_of(ids):
        return [by_id[i] for i in ids or [] if i in by_id]

    def company(ids, conv=None):
        os_ = orders_of(ids)
        return (os_[0].get("company") if os_ else None) or (conv or {}).get("company") or "?"


    yes = []
    for p in sorted(st.get("pending") or [], key=lambda p: p["n"]):
        c = convs.get(p.get("conv")) or (st.get("gates") or {}).get(p.get("conv")) or {}
        os_ = orders_of(p.get("orders") or c.get("orders"))
        side = os_[0].get("side") if os_ else ""
        link = F.permalink(p.get("admin_ch") or F.BOOK, p.get("admin_ts")) if p.get("admin_ts") else ""
        kind = KIND.get(p.get("kind"), p.get("kind"))
        if p.get("kind") == "round":
            head = f"**F{p['n']} · confirmation round** · {len(p.get('items') or [])} parties asked \"still live?\""
        else:
            keys = ", ".join(_label(side, k) for k in p.get("keys") or [])
            head = f"**F{p['n']} · {company(p.get('orders'), c)}** ({_what(os_)}) · {kind}" + (f": {keys}" if keys else "")
            if p.get("kind") in ("close", "side"):
                f = p.get("finding") or {}
                head += f" · {f.get('who', '?')}: \"{str(f.get('quote') or f.get('reason') or '')[:120]}\""
        age = int((t - p.get("created", t)) / 3600)
        where = f" · #{c['channel']}" if c.get("channel") else ""
        yes.append(f"- {head}{where} · {age} h old" + (f" · [card]({link})" if link else ""))


    you = []
    seen_conv = set()
    for n in reversed(st.get("notices") or []):
        if n.get("kind") != "needs" or t - n.get("at", 0) > NOTICE_DAYS * 86400:
            continue
        c = convs.get(n.get("conv")) or {}
        if c and (c.get("status") == "closed" or float(c.get("owner_last") or 0) > n.get("at", 0)):
            continue
        if n.get("conv") in seen_conv:
            continue
        seen_conv.add(n.get("conv"))
        you.append(f"- {_day(n['at'])} · " + _md(n["text"]).replace("\n", " · ")[:400])
    for c in convs.values():
        if c.get("status") == "stale" and c.get("key") not in seen_conv:
            os_ = orders_of(c.get("orders"))
            if not os_ or all(o.get("status") not in ("Indicative", "Active") for o in os_):
                continue
            side = os_[0].get("side")
            miss = sorted({k for o in os_ for k in cat.missing(o, 1)})
            you.append(f"- **{c.get('company')}** ({_what(os_)}) · no answer after two reminders, last asked "
                       f"{_day(c.get('last_out_at'))}" + (f", still missing {', '.join(_label(side, k) for k in miss)}" if miss else "")
                       + f" · #{c.get('channel')} · over to you")
        elif c.get("status") == "third" and c.get("key") not in seen_conv:
            os_ = orders_of(c.get("orders"))
            if os_ and any(o.get("status") in ("Indicative", "Active") for o in os_):
                you.append(f"- **{c.get('company')}** ({_what(os_)}) · the message came from someone else's company, "
                           f"Felix stays out · #{c.get('channel')} · `felix resume {c['orders'][0]}` if they are the right person")


    run, new = [], []
    for c in sorted(convs.values(), key=lambda c: c.get("last_out_at") or 0, reverse=True):
        os_ = [o for o in orders_of(c.get("orders")) if o.get("status") in ("Indicative", "Active")]
        if not os_ or c.get("status") in ("closed", "paused", "stale", "third", "complete"):
            continue
        if any(p.get("conv") == c.get("key") for p in st.get("pending") or []):
            continue
        name = f"**{c.get('company')}** ({_what(os_)}) · #{c.get('channel')}"
        if c.get("status") == "waiting" and c.get("last_out_at"):
            n = c.get("nudges", 0)
            if c.get("hold_until", 0) > t:
                nxt = f"on hold until {_day(c['hold_until'])}"
            elif c.get("got_reply"):
                nxt = "they answered, Felix drafts the next round"
            elif n < len(F.NUDGE_BDAYS):
                nxt = f"reminder {n + 1} due {_add_bdays(c['last_out_at'], F.NUDGE_BDAYS[n])}"
            else:
                nxt = f"handed to you {_add_bdays(c['last_out_at'], F.STALE_BDAYS)} if still silent"
            run.append(f"- {name} · asked {_day(c['last_out_at'])} · {nxt}")
        elif c.get("status") in ("new", "old"):
            side = os_[0].get("side")
            miss = sorted({k for o in os_ for k in cat.missing(o, 1)})
            why = ("too old to open with questions, only confirmed in the Mon/Thu round" if c["status"] == "old"
                   else f"on hold (rejected, expired card or you wrote there), back {_day(c['hold_until'])}" if c.get("hold_until", 0) > t
                   else "app not in the channel, Felix cannot ask" if not c.get("reachable") else "queued, Felix opens it next")
            new.append((why, f"{c.get('company')} ({cat.summary(os_[0])})"))


    done = [f"- {_day(n['at'])} · " + _md(n["text"]).replace("\n", " · ")[:300]
            for n in reversed(st.get("notices") or []) if n.get("kind") == "info" and t - n.get("at", 0) <= NOTICE_DAYS * 86400][:25]

    groups = {}
    for why, who in new:
        groups.setdefault(re.sub(r", back .*", "", why), []).append(who)
    new_lines = [f"- **{len(v)} {k}:** " + " · ".join(v) for k, v in sorted(groups.items(), key=lambda kv: kv[0].startswith("queued"), reverse=True)]

    sent7 = 0
    try:
        for ln in F.LOG_F.read_text().splitlines()[-3000:]:
            e = json.loads(ln)
            if e.get("event") == "sent" and e.get("ts", "") >= (dt.datetime.utcnow() - dt.timedelta(days=7)).strftime("%Y-%m-%dT"):
                sent7 += 1
    except Exception:
        pass

    state = "on" if st.get("enabled", True) else "OFF"
    auto = ", ".join(st.get("auto") or []) or "no channel"
    out = [
        "# Felix board",
        f"Felix is **{state}** · auto: {auto} · **{len(yes)}** need your yes · **{len(you)}** need you · "
        f"**{len(run)}** running · {len(new)} not started · {sent7} messages sent in 7 days",
        "",
        "Answer a card in its thread: `approve` · `edit: <text>` · `reject` · `pause`. Or in a session: `felix approve F3 F4`.",
        "",
        f"## 1. Needs your yes ({len(yes)})",
        *(yes or ["- nothing waiting"]),
        "",
        f"## 2. Needs you, not Felix ({len(you)})",
        *(you or ["- nothing"]),
        "",
        f"## 3. Running by itself ({len(run)})",
        *(run or ["- nothing"]),
        "",
        f"## 4. Not started ({len(new)})",
        *(new_lines or ["- nothing"]),
        "",
        "## 5. Done without you, last 7 days",
        *(done or ["- nothing yet (collected since 15 Dec)"]),
        "",
        f"## 6. Muted channels ({len(muted)})",
        *([f"- #{m.get('channel')} · since {_day(m.get('at'))} · {m.get('why') or ''} · `felix unmute #{m.get('channel')}`"
           for m in sorted(muted.values(), key=lambda m: m.get("channel") or "")] or ["- none"]),
    ]
    return "\n".join(out)


def _slack(method, **params):
    tok = json.loads((C.SECRETS / "slack_tokens.json").read_text())["bot"]
    data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in params.items()}
    req = urllib.request.Request(f"https://slack.com/api/{method}", data=urllib.parse.urlencode(data).encode(),
                                 headers={"Authorization": f"Bearer {tok}"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def publish(st, desk, F, force=False):
    md = build(st, desk, F)
    h = hashlib.sha1(md.encode()).hexdigest()[:16]
    b = st.setdefault("board", {})
    if b.get("hash") == h and not force:
        return "board unchanged"
    stamp = dt.datetime.now().strftime("%a %-d %b %H:%M")
    body = md.replace("# Felix board", f"# Felix board\nUpdated {stamp}", 1)
    doc = {"type": "markdown", "markdown": body}
    if not b.get("canvas_id"):
        r = _slack("conversations.canvases.create", channel_id=F.BOOK, document_content=doc)
        if not r.get("ok") and r.get("error") == "channel_canvas_already_exists":
            info = _slack("conversations.info", channel=F.BOOK)
            cid = (((info.get("channel") or {}).get("properties") or {}).get("canvas") or {}).get("file_id")
            if cid:
                b["canvas_id"] = cid
        elif r.get("ok"):
            b["canvas_id"] = r.get("canvas_id")
            _slack("canvases.edit", canvas_id=b["canvas_id"],
                   changes=[{"operation": "rename", "title_content": {"type": "markdown", "markdown": "Felix board"}}])
            b["hash"] = h
            return f"board created ({b['canvas_id']})"
        else:
            return f"board: canvas create failed: {r.get('error')}"
    r = _slack("canvases.edit", canvas_id=b["canvas_id"],
               changes=[{"operation": "replace", "document_content": doc}])
    if not r.get("ok"):
        return f"board: canvas edit failed: {r.get('error')}"
    b["hash"] = h
    return "board updated"

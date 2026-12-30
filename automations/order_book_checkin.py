#!/usr/bin/env python3
"""order_book_checkin.py: The agenda for the daily walk through the book: what is open, what is stale, what nobody chases.
"""
import datetime as dt
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bos_config as C
import desk_api
import felix as F
import felix_catalog as cat

OUT = C.DATA / "felix" / "checkin"
STAGES = ["Negotiation", "Terms Alignment", "Supply Match", "Qualification"]
STALE_DEAL_DAYS = 7
MINUTES = {"deals": 8, "book": 4, "accept": 2, "felix": 4, "reach": 1, "new": 1}


def days_since(v):
    d = F.parse_date(v)
    return (dt.date.today() - d).days if d else None


def side(o):
    return "demand" if o.get("side") == "Bid" else "supply"


def line(o):
    return f"{o.get('id')} {side(o)} {cat.summary(o)} ({o.get('company')})"


def build(state, st, now=None):
    now = now or time.time()
    orders = [o for o in state.get("orders") or [] if isinstance(o, dict)]
    by_id = {o.get("id"): o for o in orders}
    live = [o for o in orders if o.get("status") in ("Indicative", "Active")]
    out = [f"# Order book check-in · {dt.date.today():%a %d %b %Y}", "",
           "20 minutes. Say for each line where it stands, what has to happen, who follows up, by when.", ""]

    deals = [d for d in state.get("deals") or [] if d.get("stage") in STAGES]
    deals.sort(key=lambda d: (STAGES.index(d["stage"]), -(days_since(d.get("updated_at")) or 0)))
    out.append(f"## 1. Deals ({len(deals)} open) · {MINUTES['deals']} min")
    for stage in STAGES:
        mine = [d for d in deals if d["stage"] == stage]
        if not mine:
            continue
        out.append(f"**{stage}**")
        for d in mine:
            age = days_since(d.get("updated_at"))
            flag = " · STALE" if age is not None and age >= STALE_DEAL_DAYS else ""
            nxt = str(d.get("next_step") or "").strip()
            out.append(f"- {d.get('id')} {d.get('dealname')}{' · hot' if d.get('hot') == 'yes' else ''}"
                       f" · last change {age if age is not None else '?'} d ago{flag}"
                       f" · next: {nxt or 'NOT SET, say it'}")
    out.append("")

    import order_book as OB

    def conf(o):
        a = days_since(o.get("confirmed_at") or o.get("quoted"))
        return f"confirmed {a if a is not None else '?'} d ago ({o.get('confirmed_how') or '?'})"
    book = sorted([o for o in live if o.get("status") == "Active"], key=lambda o: -(days_since(o.get("confirmed_at")) or 0))
    out.append(f"## 2. The book ({len(book)} orders, every necessary item answered) · {MINUTES['book']} min")
    for o in book:
        a = days_since(o.get("confirmed_at"))
        left = OB.FRESH_DAYS - (a or 0)
        out.append(f"- {line(o)} · first quoted {str(o.get('first_quoted') or '?')[:10]} · {conf(o)}"
                   + (f" · LEAVES THE BOOK IN {max(left, 0)} d" if left <= 3 else ""))
    out += [] if book else ["- empty"]
    near = [(o, OB.qualify(o)) for o in live if o.get("status") == "Indicative"]
    near = sorted([(o, q) for o, q in near if len(q["why"]) + max(len(q["open"]) - 1, 0) <= 2], key=lambda x: len(x[1]["open"]))
    out.append(f"**One or two items from the book ({len(near)})** · {MINUTES['accept']} min")
    out += [f"- {line(o)} · {'; '.join(q['why'])}" for o, q in near[:20]] or ["- none"]
    out.append("")

    convs = [c for c in st.get("convs", {}).values() if c.get("status") not in ("closed",)]

    def miss(c):
        ks = sorted({k for i in c["orders"] if i in by_id for k in cat.missing(by_id[i], 1)})
        return ", ".join(ks) or "nothing core"

    def names(c):
        return ", ".join(c["orders"]) + f" ({c.get('company')}) #{c.get('channel')}"
    out.append(f"## 3. Felix · {MINUTES['felix']} min")
    pend = st.get("pending") or []
    out.append(f"**Waiting for your approve / edit / reject ({len(pend)})**")
    for p in pend:
        c = st["convs"].get(p["conv"], {})
        out.append(f"- F{p['n']} {p['kind']} · {names(c) if c else p['conv']}")
    waiting = [c for c in convs if c["status"] == "waiting"]
    out.append(f"**Questions out, no answer yet ({len(waiting)})**")
    for c in sorted(waiting, key=lambda c: c.get("last_out_at", 0)):
        d = int((now - c.get("last_out_at", now)) // 86400)
        out.append(f"- {names(c)} · asked {d} d ago · reminders {c.get('nudges', 0)} · missing {miss(c)}")
    stale = [c for c in convs if c["status"] == "stale"]
    out.append(f"**No answer, handed to you ({len(stale)})**")
    out += [f"- {names(c)} · missing {miss(c)} · call, drop or keep?" for c in stale]
    paused = [c for c in convs if c["status"] == "paused"]
    if paused:
        out.append(f"**Paused ({len(paused)})**")
        out += [f"- {names(c)}" for c in paused]
    queued = [c for c in convs if c["status"] == "new" and c.get("reachable")
              and not any(p["conv"] == c["key"] for p in pend)
              and any(cat.missing(by_id[i], 1) for i in c["orders"] if i in by_id)]
    out.append(f"**Not asked yet, in Felix's queue ({len(queued)})**")
    out += [f"- {names(c)} · missing {miss(c)}" for c in queued]
    out.append("")

    tracked = {i for c in convs for i in c["orders"] if c.get("reachable")}
    unreach = [o for o in live if o.get("id") not in tracked and not o.get("deal_id") and cat.missing(o, 1)]
    out.append(f"## 4. Open fields nobody is chasing ({len(unreach)}) · {MINUTES['reach']} min")
    out += [f"- {line(o)} · {str(o.get('source') or '')[:50]} · missing {', '.join(cat.missing(o, 1))}" for o in unreach[:25]]
    if len(unreach) > 25:
        out.append(f"- and {len(unreach) - 25} more (`felix status`)")
    out.append("")

    old = [(o, OB.qualify(o)) for o in live if o.get("status") == "Indicative"]
    old = [(o, q) for o, q in old if not q["open"] and q["why"]]
    out.append(f"## 5. Complete but out of the book: nobody confirmed for {OB.FRESH_DAYS}+ days ({len(old)})")
    out += [f"- {line(o)} · {'; '.join(q['why'])}" for o, q in old[:25]]
    out.append("")

    new = [o for o in live if (days_since(o.get("intake_at") or (F.order_created(o) or "")) or 99) <= 1]
    out.append(f"## 6. New since yesterday ({len(new)}) · {MINUTES['new']} min")
    out += [f"- {line(o)} · {str(o.get('source') or '')[:50]}" for o in new] or ["- none"]
    out += ["", "After the walk-through: answer the F-items here, say which orders the party confirmed to you, set the next step on every deal you named."]
    return "\n".join(out)


def main():
    text = build(desk_api.get_state(), F.load_state())
    print(text)
    if "--post" in sys.argv:
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / f"{dt.date.today().isoformat()}.md").write_text(text)
        slack = text.replace("**", "*")
        slack = "\n".join(("*" + ln.lstrip("# ") + "*") if ln.startswith("#") else ln for ln in slack.splitlines())
        sl = F.Slack("bot")
        chunks, cur = [], ""
        for ln in slack.splitlines():
            if len(cur) + len(ln) > 3500:
                chunks.append(cur)
                cur = ""
            cur += ln + "\n"
        chunks.append(cur)
        first = sl.post(F.BOOK, chunks[0])
        if not first.get("ok"):
            print(f"[checkin] Slack: {first.get('error')}", file=sys.stderr)
            return 1
        for c in chunks[1:]:
            sl.post(F.BOOK, c, first.get("ts", ""))

        (OUT / f"{dt.date.today().isoformat()}.json").write_text(
            json.dumps({"channel": F.BOOK, "ts": first.get("ts", ""), "posted": time.time()}))
        print(f"CHECKIN_AGENDA: posted to #order-book (ts {first.get('ts', '')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

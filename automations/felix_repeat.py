#!/usr/bin/env python3
"""felix_repeat.py: Has this been asked before? Compares a draft with everything already sent in the channel.
"""
import re

MENTION = re.compile(r"<@\w+>")
WORD = re.compile(r"[a-z0-9][a-z0-9'.-]*")
STOP = set("""a an and are as at be but by can do does for from have here how i i'd i'm i've if in is it its it's
just me my of on or our so that the their them then there they this to us we what when which who will with would
you your yours hi hey hello thanks thank also any some still all one two few""".split())


def words(text):
    t = MENTION.sub(" ", (text or "").lower())
    return [w.strip(".'-") for w in WORD.findall(t) if w.strip(".'-") and w.strip(".'-") not in STOP]


def opening(text):
    t = MENTION.sub(" ", text or "").strip()
    return re.split(r"(?<=[.?!])\s|\n", t, maxsplit=1)[0]


def jaccard(a, b):
    a, b = set(a), set(b)
    return len(a & b) / len(a | b) if a and b else 0.0


NUM = re.compile(r"\d+(?:[.,]\d+)?")


def same_figures(a, b):
    x, y = set(NUM.findall(MENTION.sub(" ", a))), set(NUM.findall(MENTION.sub(" ", b)))
    small, big = (x, y) if len(x) <= len(y) else (y, x)
    return small <= big


def similar(a, b, whole=0.35, lead=0.4):
    if not (a or "").strip() or not (b or "").strip():
        return False
    oa, ob = opening(a), opening(b)
    return (jaccard(words(oa), words(ob)) >= lead and same_figures(oa, ob)) or jaccard(words(a), words(b)) >= whole


def is_question(text):
    return "?" in (text or "")


def desk_asks(top, threads, own, party):
    top = sorted((m for m in top if m.get("ts")), key=lambda m: float(m["ts"]))
    out = []
    seen = set()

    def thread_answered(root, ts):
        return any(party(r) and float(r["ts"]) > float(ts) for r in threads.get(root) or [])

    for i, m in enumerate(top):
        if own(m) and is_question(m.get("text")):
            ts = m["ts"]
            ans = thread_answered(ts, ts)
            if not ans:
                for n in top[i + 1:]:
                    if own(n):
                        break
                    if party(n):
                        ans = True
                        break
            out.append({"ts": ts, "root": ts, "text": m.get("text") or "", "answered": ans})
            seen.add(ts)
    for root, msgs in threads.items():
        for r in msgs:
            ts = r.get("ts")
            if not ts or ts == root or ts in seen or not own(r) or not is_question(r.get("text")):
                continue
            out.append({"ts": ts, "root": root, "text": r.get("text") or "", "answered": thread_answered(root, ts)})
            seen.add(ts)
    return sorted(out, key=lambda a: float(a["ts"]))


def followup_target(draft, asks, root="", origin=""):
    if root:
        mine = [a for a in asks if a["root"] == root]
        if mine and not mine[-1]["answered"]:
            return mine[-1]
    for a in reversed(asks):
        if origin and float(a["ts"]) < float(origin):
            break
        if not a["answered"] and similar(a["text"], draft):
            return a
    return None


def party_waiting(top, threads, own, party):
    msgs = {m["ts"]: m for m in list(top) + [r for t in threads.values() for r in t] if m.get("ts")}
    mine = [float(m["ts"]) for m in msgs.values() if own(m)]
    theirs = sorted((m for m in msgs.values() if party(m)), key=lambda m: float(m["ts"]))
    if not theirs:
        return None
    last = theirs[-1]
    if mine and max(mine) > float(last["ts"]):
        return None
    return last if is_question(last.get("text")) else None


def followup_text(user=""):
    return f"Hey <@{user}>, just a quick follow-up on the above." if user else "Hey, just a quick follow-up on the above."


def is_followup(text):
    return bool(re.search(r"\bjust a quick follow-up on the above\b", text or "", re.I))

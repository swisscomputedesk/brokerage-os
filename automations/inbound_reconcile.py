#!/usr/bin/env python3
"""inbound_reconcile.py: The safety net: every inbound message has to end up linked to something. What does not is listed as U1, U2, ...
"""
import datetime as dt
import hashlib
import json
import random
import re
import sqlite3
import string
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bos_config as C

HOME = Path.home()
FD = C.DATA
INBOUND = FD / "inbound"
LEDGER = INBOUND / "ledger.sqlite"
DECISIONS = INBOUND / "decisions.jsonl"
LINKS = INBOUND / "links.jsonl"
CORPUS = FD / "match" / "corpus.db"
ALIASES = FD / "match" / "aliases.json"
ACTIVITY = FD / "state" / "conversation_activity.json"
DESK_STATE = FD / "state" / "state.json"
JOB_HEALTH = FD / "state" / "job_health.json"
EDGES = C.NOTES / "wiki" / "graph" / "edges.jsonl"
EVALS = HERE.parent / "data" / "evals" / "inbound_reconcile.jsonl"
BY = "inbound_reconcile"

BLOCK = C.BLOCK
OWN = re.compile(C.OWN.pattern + r"|^felix hopper$|^slackbot$|"
                 r"noreply|no-reply|mailer-daemon|notifications?@|calendar-notification", re.I)
INTERNAL_CHANNELS = {"admin", "order-book", "general", "random", "desk", "alerts"}
FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "yahoo.de", "outlook.com", "hotmail.com", "icloud.com",
             "proton.me", "protonmail.com", "gmx.de", "gmx.net", "web.de", "me.com", "live.com", "aol.com"}
GRACE_H = 2
CLUSTER_DAYS = 3
DEAD = {"expired", "dropped", "closed lost", "archive", "archived"}
INTRO_RELS = {"introduced", "intermediary-for", "referred", "introduces", "introduced-deal", "refers-demand-to",
              "broker-for", "broker-on", "brokers-for", "registered-lead-of"}


SKU_RE = re.compile(r"\b(h100|h200|h20|b100|b200|b300|gb200|gb300|mi300x?|mi325x?|mi355x?|a100|l40s?|"
                    r"rtx\s?(pro\s?)?6000|cs-?3|hgx|dgx|nvl72|vera rubin|vr200)s?\b", re.I)
COUNT_RE = re.compile(r"\b\d[\d,.]*\s*(?:-\s*\d+\s*)?(?:x\s*)?(?:nodes?|gpus?|servers?|racks?|mw)\b", re.I)
PRICE_RE = re.compile(r"\$\s?\d+(?:\.\d+)?\s*(?:/|per)\s*(?:gpu)?[- /]?(?:h|hr|hour)\b|\bper gpu[- ]hour\b|/gpu[- ]?h", re.I)
RFS_RE = re.compile(r"\brfs\b|ready for service", re.I)
INTENT_RE = re.compile(r"looking for|in need of|\bneed(s|ed)?\b|\brequire|requirement|\bavailable\b|availability|"
                       r"\bcapacity\b|\boffer(ing)?\b|\bquote\b|pricing|\bbid\b|\bwtb\b|\bwts\b|for sale|\bsell(ing)?\b|"
                       r"\bbuy(ing)?\b|\blease\b|\brent(al)?\b|reserv|offtake|\bterm\b|\bmonths?\b|deploy|sourcing", re.I)
GPUCTX_RE = re.compile(r"\bgpus?\b|\bcompute\b|\bcluster\b|\bnodes?\b", re.I)
SUPPLY_CUES = re.compile(r"\bwe have\b|\bwe can offer\b|\bavailable (now|from|in)\b|\bfor sale\b|\bselling\b|\bwts\b|"
                         r"\bofftaker\b|\bour (cluster|nodes|capacity)\b|\bcoming online\b|\bready for service\b|\brfs\b", re.I)
DEMAND_CUES = re.compile(r"looking for|in need of|\bneed(s)?\b|\brequire|\bsourcing\b|\bwtb\b|\bwant to (buy|rent)\b|"
                         r"\bour (client|customer)\b|\bend user\b|\bdo you have\b", re.I)


def is_commercial(text):
    t = text or ""
    s, c, p = bool(SKU_RE.search(t)), bool(COUNT_RE.search(t)), bool(PRICE_RE.search(t))
    r, i, g = bool(RFS_RE.search(t)), bool(INTENT_RE.search(t)), bool(GPUCTX_RE.search(t))
    return p or (s and (i or c or r or g)) or (c and i and g) or (r and g)


def strength(text):
    t = text or ""
    return (3 * bool(PRICE_RE.search(t)) + 2 * bool(SKU_RE.search(t)) + 2 * bool(COUNT_RE.search(t))
            + bool(RFS_RE.search(t)) + bool(INTENT_RE.search(t)))


def skus_of(text):
    try:
        from match_core import canon_skus
        out = canon_skus(text)
    except Exception:
        out = sorted({m.group(1).upper().replace(" ", "") for m in SKU_RE.finditer(text or "")})
    if re.search(r"\bcs-?3\b|cerebras", text or "", re.I) and "CS3" not in out:
        out.append("CS3")
    return sorted(out)


def side_of(text, roles=()):
    t = text or ""
    s, d = len(SUPPLY_CUES.findall(t)), len(DEMAND_CUES.findall(t))
    if s != d:
        return "Offer" if s > d else "Bid"
    return "Offer" if "supplier" in roles and "buyer" not in roles else "Bid"


def norm_co(x):
    s = re.sub(r"\(.*?\)", "", str(x or "").lower())
    s = re.sub(r"\.(com|ai|at|io|xyz|net|co|ch|de|space|inc|tech|cloud|org|uk)\b", "", s)
    s = re.sub(r"\b(inc|ltd|gmbh|ag|llc|corp|sa|labs?|group|holdings|the)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def same_co(a, b):
    a, b = norm_co(a), norm_co(b)
    return bool(a and b) and (a == b or (len(a) >= 5 and len(b) >= 5 and (a.startswith(b) or b.startswith(a))))


def via_of(name):
    m = re.search(r"\(via ([^)]+)\)", str(name or ""), re.I)
    return m.group(1).strip() if m else ""


def squash(s):
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def email_of(s):
    m = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", str(s or ""))
    return m.group(0).lower() if m else ""


def domain_of(s):
    e = email_of(s)
    return e.split("@", 1)[1] if e else ""


def org_from_domain(d):
    if not d or d in FREE_MAIL or C.OWN_STEM in d:
        return ""
    parts = d.split(".")
    base = parts[-2] if len(parts) >= 2 else parts[0]
    if base in ("co", "com") and len(parts) >= 3:
        base = parts[-3]
    return base.replace("-", " ").title()


def now():
    return dt.datetime.now()


def ts(d):
    s = str(d or "").replace("T", " ")
    for fmt, n in (("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return dt.datetime.strptime(s[:n], fmt)
        except ValueError:
            pass
    return None


def load_json(p, default):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return default


def read_jsonl(p):
    out = []
    try:
        for ln in Path(p).read_text().splitlines():
            ln = ln.strip()
            if ln:
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return out


def append_jsonl(p, row):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


SCHEMA = """
CREATE TABLE IF NOT EXISTS msg(
  id TEXT PRIMARY KEY, src TEXT, channel TEXT, date TEXT, party TEXT, parties TEXT, author TEXT, title TEXT,
  text TEXT, link TEXT, inbound INTEGER, commercial INTEGER, skus TEXT, first_seen TEXT,
  status TEXT, ref TEXT, how TEXT, u TEXT, checked TEXT);
CREATE INDEX IF NOT EXISTS msg_date ON msg(date);
CREATE INDEX IF NOT EXISTS msg_status ON msg(status);
CREATE TABLE IF NOT EXISTS uitem(
  n TEXT PRIMARY KEY, num INTEGER, party TEXT, skus TEXT, first_date TEXT, last_date TEXT, msgs TEXT,
  status TEXT, ref TEXT, why TEXT, created TEXT, posted TEXT, decided TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


def ledger(path=None):
    p = Path(path or LEDGER)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def meta_get(con, k, default=None):
    r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return json.loads(r["v"]) if r else default


def meta_set(con, k, v):
    con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, json.dumps(v)))


def domain_company_map(activity):
    cnt = {}
    for m in (activity.get("messages") or {}).values():
        co, d = str(m.get("company") or "").strip(), domain_of(m.get("from"))
        if co and d and d not in FREE_MAIL and C.OWN_STEM not in d and not BLOCK.search(co):
            cnt.setdefault(d, Counter())[co] += 1
    return {d: c.most_common(1)[0][0] for d, c in cnt.items()}


def collect(since, corpus=CORPUS, activity_path=ACTIVITY):
    activity = load_json(activity_path, {})
    dmap = domain_company_map(activity)
    names, roles, palias = {}, {}, {}
    rows = []
    if Path(corpus).exists():
        con = sqlite3.connect(f"file:{corpus}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        for p in con.execute("SELECT slug, name, roles, aliases FROM party"):
            names[p["slug"]] = p["name"]
            try:
                palias[p["slug"]] = [a for a in json.loads(p["aliases"] or "[]") if isinstance(a, str)]
            except ValueError:
                palias[p["slug"]] = []
            try:
                roles[p["slug"]] = json.loads(p["roles"] or "[]")
            except ValueError:
                roles[p["slug"]] = []
        rows = [dict(r) for r in con.execute(
            "SELECT id, party, source, date, title, author, text, link, struct FROM evidence "
            "WHERE source IN ('email','slack','meeting','feed:email','feed:slack') AND date >= ? ORDER BY date", (since,))]
        con.close()
    aliases = {k: v for k, v in load_json(ALIASES, {}).items() if not k.startswith("_")}
    for m in (activity.get("messages") or {}).values():
        if str(m.get("date") or "") >= since:
            rows.append({"id": "act:" + m["id"], "party": "", "company": m.get("company") or "",
                         "source": "act:" + str(m.get("channel")), "date": m.get("date"), "title": m.get("title"),
                         "author": m.get("from"), "text": m.get("snippet") or "", "link": m.get("link") or "",
                         "struct": json.dumps({"participants": m.get("participants") or []})})
    out, seen, meetings = [], {}, {}
    for r in rows:
        src = r["source"]
        try:
            st = json.loads(r.get("struct") or "{}") or {}
        except ValueError:
            st = {}
        text, author, title = r.get("text") or "", r.get("author") or "", r.get("title") or ""
        if BLOCK.search(text) or BLOCK.search(title) or BLOCK.search(author) or BLOCK.search(str(r.get("party") or "")):
            continue
        raw_party = r.get("party") or ""
        party = aliases.get(raw_party, raw_party)
        if src == "meeting":
            base = r["id"].rsplit(":", 1)[0] if r["id"].count(":") >= 2 else r["id"]
            if base in meetings:
                if party and party not in meetings[base]["parties"]:
                    meetings[base]["parties"].append(party)
                continue
            msg = {"id": base, "src": "meeting", "channel": "meeting", "date": r["date"], "party": party,
                   "parties": [x for x in dict.fromkeys([party, raw_party]) if x], "author": "granola", "title": title, "text": text[:4000],
                   "link": r.get("link") or "", "inbound": 1}
            meetings[base] = msg
            out.append(msg)
            continue
        chan = "slack" if "slack" in src else "email"
        slack_ch = str(st.get("channel") or "")
        if not slack_ch and chan == "slack" and title.startswith("#"):
            slack_ch = title[1:]
        if chan == "slack" and slack_ch in INTERNAL_CHANNELS:
            continue
        inbound = int(not OWN.search(author.strip()) and not st.get("outbound"))
        dkey = hashlib.sha1((str(r["date"])[:16] + "|" + (email_of(author) or squash(author)[:30]) + "|"
                             + re.sub(r"[^a-z0-9]", "", squash(text))[:80]).encode()).hexdigest()[:20]
        cands = [party, raw_party, r.get("company") or ""]
        cands.append(dmap.get(domain_of(author), ""))
        if slack_ch:
            cands.append(re.sub(re.escape(C.CHANNEL_SUFFIX) + "$", "", slack_ch) if slack_ch.endswith(C.CHANNEL_SUFFIX) else "")
        if not any(cands):
            cands.append(org_from_domain(domain_of(author)))
        if not inbound and not any(cands):
            for e in st.get("participants") or []:
                cands.append(dmap.get(domain_of(e), "") or org_from_domain(domain_of(e)))
                if cands[-1]:
                    break
        cands = [c for c in dict.fromkeys(cands) if c and not BLOCK.search(c)]
        prev = seen.get(dkey)
        if prev:
            for c in cands:
                if c not in prev["parties"]:
                    prev["parties"].append(c)
            if not prev["party"] and cands:
                prev["party"] = cands[0]
            if src in ("email", "slack") and prev["src"] != src:
                prev.update({"id": r["id"], "src": src, "text": text[:4000], "link": r.get("link") or prev["link"]})
            continue
        msg = {"id": r["id"], "src": src, "channel": chan + (f":#{slack_ch}" if slack_ch else ""), "date": r["date"],
               "party": cands[0] if cands else "", "parties": cands, "author": author, "title": title,
               "text": text[:4000], "link": r.get("link") or "", "inbound": inbound}
        seen[dkey] = msg
        out.append(msg)
    for m in out:
        for p in list(m["parties"]):
            m["parties"] += [a for a in [names.get(p, "")] + palias.get(p, []) if a and a not in m["parties"]]
        m["display"] = (names.get(m["party"], "") or m["party"].replace("-", " ").title()) if m["party"] else \
            (("meeting: " + m["title"][:50]) if m["src"] == "meeting" else (org_from_domain(domain_of(m["author"])) or "?"))
        m["roles"] = roles.get(m["party"], [])
    out.sort(key=lambda m: str(m["date"]), reverse=True)
    return out


def entity_index(state, edges=None):
    ents = []

    def last_at(r):
        h = r.get("history") or []
        return max([str(x.get("at") or "")[:16] for x in h if isinstance(x, dict)] +
                   [str(r.get(k) or "")[:16] for k in ("updated_at", "updated", "quoted", "intake_at", "captured_at")])

    for o in state.get("orders") or []:
        ents.append({"coll": "orders", "id": o.get("id"), "names": [o.get("company")], "status": o.get("status"),
                     "skus": skus_of(" ".join(str(o.get(k) or "") for k in ("sku", "sku_code", "comment"))),
                     "last": last_at(o), "label": f"{o.get('side')} {o.get('company')} {o.get('sku') or ''}".strip()})
    for d in state.get("demand_leads") or []:
        ents.append({"coll": "demand_leads", "id": d.get("id"), "names": [d.get("company")], "status": d.get("status"),
                     "skus": skus_of(" ".join(str(d.get(k) or "") for k in ("sku", "comment"))),
                     "last": last_at(d), "label": f"lead {d.get('company')} {d.get('sku') or ''}".strip()})
    for d in state.get("deals") or []:
        ents.append({"coll": "deals", "id": d.get("id"), "names": [d.get("customer"), d.get("supplier"), d.get("cobroker")],
                     "status": d.get("stage"),
                     "skus": skus_of(" ".join(str(d.get(k) or "") for k in ("sku", "dealname", "hard_req"))),
                     "last": last_at(d), "label": d.get("dealname") or f"{d.get('customer')} <> {d.get('supplier')}"})
    for e in ents:
        e["names"] = [n for n in e["names"] if n and str(n).strip()]

    alias_groups = []
    for a in state.get("accounts") or []:
        al = [a.get("name", "")] + [x.strip() for x in str(a.get("aliases") or "").split(",") if x.strip()]
        if len([x for x in al if x]) > 1:
            alias_groups.append([x for x in al if x])

    intro = {}
    for e in ents:
        for n in e["names"]:
            v = via_of(n)
            if v:
                intro.setdefault(norm_co(v), set()).add(re.sub(r"\s*\(.*?\)", "", n).strip())
    for ed in edges if edges is not None else read_jsonl(EDGES):
        if ed.get("rel") in INTRO_RELS and ed.get("status", "current") == "current":
            intro.setdefault(norm_co(str(ed.get("src", "")).replace("-", " ")), set()).add(
                str(ed.get("dst", "")).replace("-", " "))
    return ents, alias_groups, intro


def expand_names(msg, alias_groups, intro, learned):
    names = list(msg.get("parties") or [])
    for g in alias_groups:
        if any(same_co(n, x) for n in names for x in g):
            names += g
    text = squash(msg.get("title", "") + " " + msg.get("text", ""))
    for n in list(names):
        for introduced in intro.get(norm_co(n), ()):
            words = squash(introduced)
            if len(words) >= 4 and re.search(r"(?<![a-z0-9])" + re.escape(words) + r"(?![a-z0-9])", text):
                names.append(introduced)
    for n in list(names):
        names += learned.get(norm_co(n), [])
    return [n for n in dict.fromkeys(names) if n]


def link_one(msg, ents, alias_groups, intro, learned_names, learned_refs):
    names = expand_names(msg, alias_groups, intro, learned_names)
    if not names:
        return None, "no party"
    mskus = set(msg.get("skus") or [])
    mdate = str(msg.get("date") or "")[:16]
    best = None
    for e in ents:
        if not any(same_co(n, en) for n in names for en in e["names"]):
            continue
        if mskus and e["skus"] and not (mskus & set(e["skus"])):
            continue
        dead = str(e.get("status") or "").lower() in DEAD
        if dead and e["last"] and e["last"] < (str(ts(mdate) - dt.timedelta(days=1))[:16] if ts(mdate) else mdate):
            continue
        score = (2 if mskus and set(e["skus"]) & mskus else 1) + (0 if dead else 1)
        if not best or score > best[0]:
            best = (score, e)
    if best:
        return best[1]["id"], f"party+sku ({best[1]['label'][:60]})"
    for n in names:
        for ref in learned_refs.get(norm_co(n), []):
            if not mskus or not ref.get("skus") or mskus & set(ref["skus"]):
                return ref["ref"], "learned link"
    return None, "no order / lead / deal for " + ", ".join(names[:3])


def load_dispositions():
    by_msg, learned_names, learned_refs = {}, {}, {}
    for r in read_jsonl(DECISIONS) + read_jsonl(LINKS):
        ref = r.get("ref") or r.get("order_id") or r.get("lead_id") or r.get("deal_id") or r.get("linked_to") or ""
        disp = str(r.get("disposition") or r.get("action") or ("linked" if ref else "")).lower()
        keys = [r.get(k) for k in ("msg_id", "message_id", "id", "link", "permalink") if r.get(k)]
        keys += list(r.get("msg_ids") or [])
        for k in keys:
            by_msg[str(k)] = {"disposition": disp, "ref": ref, "why": r.get("why") or r.get("reason") or ""}
        if r.get("party") and ref and disp not in ("ignore", "ignored"):
            learned_refs.setdefault(norm_co(r["party"]), []).append({"ref": ref, "skus": r.get("skus") or []})
        if r.get("party") and r.get("alias_of"):
            learned_names.setdefault(norm_co(r["party"]), []).append(r["alias_of"])
    return by_msg, learned_names, learned_refs


IGNORE_DISP = {"ignore", "ignored", "noise", "not_commercial", "spam", "duplicate", "handled", "no_action"}


def reconcile(con, msgs, state, at=None, edges=None):
    at = at or now()
    nows = at.strftime("%Y-%m-%d %H:%M")
    ents, groups, intro = entity_index(state, edges)
    by_msg, lnames, lrefs = load_dispositions()
    title_names = set()
    for e in ents:
        for n in e["names"]:
            n = re.sub(r"\s*\(.*?\)", "", n).strip()
            title_names.add(n)
            short = re.sub(r"(?i)\s+(ai|cloud|compute|labs?|inc\.?|technologies|systems|networks|group)$", "", n).strip()
            if len(short) >= 5:
                title_names.add(short)
    title_names = sorted(title_names, key=len, reverse=True)
    for m in msgs:
        if not m.get("parties") and m.get("title"):
            t = squash(m["title"])
            hits = [n for n in title_names if len(norm_co(n)) >= 4 and not re.match(r"(?i)tbd|tbc|undisclosed", n)
                    and re.search(r"(?<![a-z0-9])" + re.escape(squash(n)) + r"(?![a-z0-9])", t)]
            if hits:
                m["parties"] = hits[:3]
                m["display"] = hits[0] + (" (meeting)" if m["src"] == "meeting" else "")
        m["commercial"] = int(bool(m["inbound"]) and is_commercial(m["title"] + " " + m["text"]))
        m["skus"] = skus_of(m["text"]) if m["commercial"] else []
        row = con.execute("SELECT status FROM msg WHERE id=?", (m["id"],)).fetchone()
        if row is None:
            con.execute("INSERT INTO msg(id,src,channel,date,party,parties,author,title,text,link,inbound,commercial,"
                        "skus,first_seen,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (m["id"], m["src"], m["channel"], m["date"], m["display"], json.dumps(m["parties"]),
                         m["author"], m["title"], m["text"], m["link"], m["inbound"], m["commercial"],
                         json.dumps(m["skus"]), nows, "open" if m["commercial"] else "n/a"))
        if not m["commercial"]:
            continue
        status = row["status"] if row else "open"
        if status in ("ignored", "decided"):
            continue
        d = by_msg.get(m["id"]) or (by_msg.get(m["link"]) if m["link"] and "/p1" in m["link"] else None) \
            or (by_msg.get(m["link"]) if m["link"] and "#all/" in m["link"] and m["src"] in ("email",) else None)
        if d:
            st = "ignored" if d["disposition"] in IGNORE_DISP else "linked"
            con.execute("UPDATE msg SET status=?, ref=?, how=?, checked=? WHERE id=?",
                        (st, d["ref"], "disposition: " + (d["disposition"] or "") + (f" ({d['why']})" if d["why"] else ""),
                         nows, m["id"]))
            continue
        ref, how = link_one(m, ents, groups, intro, lnames, lrefs)
        con.execute("UPDATE msg SET status=?, ref=?, how=?, checked=? WHERE id=?",
                    ("linked" if ref else "unlinked", ref or "", how, nows, m["id"]))

    for u in con.execute("SELECT * FROM uitem WHERE status='pending'").fetchall():
        ids = json.loads(u["msgs"])
        st = [r["status"] for r in con.execute(f"SELECT status FROM msg WHERE id IN ({','.join('?' * len(ids))})", ids)]
        if st and all(s == "linked" for s in st):
            ref = con.execute("SELECT ref FROM msg WHERE id=?", (ids[0],)).fetchone()["ref"]
            con.execute("UPDATE uitem SET status='linked', ref=?, why='linked on its own', decided=? WHERE n=?",
                        (ref, nows, u["n"]))

    cutoff = (at - dt.timedelta(hours=GRACE_H)).strftime("%Y-%m-%d %H:%M")
    new = []
    rows = con.execute("SELECT * FROM msg WHERE status='unlinked' AND (u IS NULL OR u='') AND date<=? ORDER BY date",
                       (cutoff,)).fetchall()
    num = int(meta_get(con, "next", 1))
    for r in rows:
        skus = ",".join(json.loads(r["skus"] or "[]"))
        lo = (ts(r["date"]) - dt.timedelta(days=CLUSTER_DAYS)).strftime("%Y-%m-%d %H:%M") if ts(r["date"]) else r["date"]
        u = con.execute("SELECT * FROM uitem WHERE party=? AND skus=? AND last_date>=? ORDER BY last_date DESC LIMIT 1",
                        (r["party"], skus, lo)).fetchone()
        if u:
            ids = json.loads(u["msgs"]) + [r["id"]]
            con.execute("UPDATE uitem SET msgs=?, last_date=max(last_date, ?) WHERE n=?", (json.dumps(ids), r["date"], u["n"]))
            con.execute("UPDATE msg SET u=?, status=CASE WHEN ?='ignored' THEN 'ignored' ELSE status END WHERE id=?",
                        (u["n"], u["status"], r["id"]))
            continue
        n = f"U{num}"
        num += 1
        con.execute("INSERT INTO uitem(n,num,party,skus,first_date,last_date,msgs,status,created) VALUES(?,?,?,?,?,?,?,?,?)",
                    (n, num - 1, r["party"], skus, r["date"], r["date"], json.dumps([r["id"]]), "pending", nows))
        con.execute("UPDATE msg SET u=? WHERE id=?", (n, r["id"]))
        new.append(n)
    meta_set(con, "next", num)
    con.commit()
    stats = dict(Counter(r["status"] for r in con.execute("SELECT status FROM msg WHERE commercial=1")))
    return new, stats


def u_view(con, n):
    u = con.execute("SELECT * FROM uitem WHERE n=?", (n.upper(),)).fetchone()
    if not u:
        return None, []
    ids = json.loads(u["msgs"])
    ms = [dict(r) for r in con.execute(f"SELECT * FROM msg WHERE id IN ({','.join('?' * len(ids))}) ORDER BY date DESC", ids)]
    return dict(u), ms


def best_msg(ms):
    return max(ms, key=lambda m: (strength(m["text"]), m["date"])) if ms else None


def excerpt(text, n=220):
    t = " ".join(str(text or "").split())
    m = re.search(r".{0,80}(" + SKU_RE.pattern + r"|" + PRICE_RE.pattern + r"|" + COUNT_RE.pattern + r")", t, re.I)
    start = max(0, m.start()) if m and m.start() > 60 else 0
    return ("…" if start else "") + t[start:start + n] + ("…" if len(t) > start + n else "")


def who(m):
    a = re.sub(r"\s*<[^>]*>", "", str(m.get("author") or "")).strip().strip('"')
    return a or "?"


def u_line(con, n, slack=True):
    u, ms = u_view(con, n)
    m = best_msg(ms)
    if not m:
        return f"*{n}* (empty)"
    link = (f" <{m['link']}|open>" if slack else f" {m['link']}") if m["link"] else ""
    more = f" · {len(ms)} msgs" if len(ms) > 1 else ""
    sk = f" · {u['skus']}" if u["skus"] else ""
    return (f"• *{n}* {u['party']} ({m['channel']}, {m['date']}, {who(m)}{sk}{more}):\n"
            f"   _{excerpt(m['text'])}_{link}")


def post_admin(text):
    import desk_sweep
    return desk_sweep.post_admin(text)


def cmd_run(argv):
    dry = "--dry" in argv
    days = int(argv[argv.index("--days") + 1]) if "--days" in argv else 14
    max_post = int(argv[argv.index("--max-post") + 1]) if "--max-post" in argv else 5
    since = (now() - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    msgs = collect(since)
    state = load_json(DESK_STATE, {})
    if dry:
        import shutil
        import tempfile
        tmp = Path(tempfile.mkdtemp(prefix="inbound-dry-")) / "ledger.sqlite"
        if LEDGER.exists():
            shutil.copy(LEDGER, tmp)
        con = ledger(tmp)
    else:
        con = ledger()
    new, stats = reconcile(con, msgs, state)
    order = sorted(new, key=lambda n: -(lambda m: (strength(m["text"]) if m else 0))(best_msg(u_view(con, n)[1])))
    show, rest = order[:max_post], order[max_post:]
    lines = []
    if show:
        lines.append(f":inbox_tray: *Inbound with no order, lead or deal* · {len(new)} new "
                     f"(commercial message unlinked for over {GRACE_H} h)")
        lines += [u_line(con, n) for n in show]
        if rest:
            lines.append(f"+ {len(rest)} more: " + ", ".join(f"{n} {u_view(con, n)[0]['party']}" for n in rest[:25])
                         + (" …" if len(rest) > 25 else "") + " · full list: `inbound pending`")
        lines.append("Reply in a session: `inbound order U<n>` · `inbound lead U<n>` · "
                     "`inbound link U<n> D-…|O-…|DL-…` · `inbound ignore U<n> <reason>`")
    msg = "\n".join(lines)
    if dry:
        print(msg or "(nothing to post)")
    elif msg:
        try:
            ok = post_admin(msg)
            stamp = now().strftime("%Y-%m-%d %H:%M")
            for n in new:
                con.execute("UPDATE uitem SET posted=? WHERE n=?", (stamp if ok else "", n))
            con.commit()
        except Exception as e:
            print(f"inbound_reconcile: #admin post failed: {e}", file=sys.stderr)
    print(f"INBOUND{'[dry]' if dry else ''}: {len(msgs)} messages in {days} d, commercial: "
          + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())) + f"; {len(new)} new U item(s)")
    return 0


def _uid(prefix, k):
    return prefix + "".join(random.choices(string.ascii_uppercase + string.digits, k=k))


def _num(pat, text):
    m = re.search(pat, text or "", re.I)
    return m.group(1).replace(",", "") if m else ""


def draft_row(u, m, side):
    t = m["text"]
    nodes = _num(r"\b(\d[\d,]*(?:\s*-\s*\d+)?)\s*(?:x\s*)?(?:[a-z0-9 ]{0,12})?nodes?\b", t)
    gpus = _num(r"\b(\d[\d,]*)\s*(?:x\s*)?(?:[a-z0-9 ]{0,8})?gpus?\b", t)
    price = _num(r"\$\s?(\d+(?:\.\d+)?)\s*(?:/|per)\s*(?:gpu)?[- /]?(?:h|hr|hour)\b", t)
    term = _num(r"\b(\d+)\s*(?:-\s*\d+\s*)?(?:months?|mo)\b", t)
    try:
        from match_core import canon_regions
        reg = (canon_regions(t) or [""])[0]
    except Exception:
        reg = ""
    return {"side": side, "company": u["party"], "sku": " / ".join(json.loads(m["skus"] or "[]")) or u["skus"],
            "nodes": nodes, "quantity": gpus, "price": price, "currency": "USD", "term_months": term,
            "region": "" if reg == "ANY" else reg, "quoted": str(m["date"])[:10],
            "source": f"{m['channel']}, {who(m)} {m['date']}", "comment": excerpt(t, 400)}


def _src(m):
    return m["link"] or f"{m['channel']} {who(m)} {m['date']}"


def decide(argv):
    import desk_api
    verb, n = argv[0], (argv[1].upper() if len(argv) > 1 else "")
    con = ledger()
    u, ms = u_view(con, n)
    if not u:
        print(f"INBOUND: no such item {n}")
        return 1
    if u["status"] != "pending":
        print(f"INBOUND: {n} is already {u['status']} ({u['ref'] or u['why'] or ''})")
        return 1
    m = best_msg(ms)
    rest = [a for a in argv[2:] if not a.startswith("--")]
    stamp = now().strftime("%Y-%m-%d %H:%M")
    by = "Owner (inbound " + verb + ")"
    why = (f"{who(m)} wrote on {m['date']} ({m['channel']}): \"{excerpt(m['text'], 200)}\". "
           f"Unlinked inbound {n}, {verb} by the owner.")
    if BLOCK.search(why):
        print("INBOUND: refused blocked by block_pattern")
        return 1
    ref = ""
    if verb in ("order", "lead"):
        side = argv[argv.index("--side") + 1].title() if "--side" in argv else side_of(m["text"])
        row = draft_row(u, m, side if verb == "order" else "Bid")
        if verb == "order":
            row.update({"id": _uid("O-", 6), "status": "Indicative", "intake": False,
                        "additional_info": f"[{dt.date.today()} inbound] added from {n}. Why: {why} ({_src(m)})"})
            coll = "orders"
        else:
            row.update({"id": _uid("O-", 6), "status": "Indicative", "intake": False,
                        "additional_info": f"[{dt.date.today()} inbound] added from {n}. Why: {why} ({_src(m)})"})
            coll = "orders"
        row = {k: v for k, v in row.items() if v not in (None, "")} | {"status": row["status"]}
        row["_why"] = {"why": why, "src": _src(m), "by": by}

        def change(state):
            state.setdefault(coll, []).append(dict(row))
            return True
        desk_api.update(change, by=by, reason=f"inbound {n}")
        ref = row["id"]
        print(f"INBOUND: {n} → created {coll[:-1]} {ref} ({row.get('side')} {row['company']} {row.get('sku', '')})")
    elif verb == "link":
        if not rest:
            print("usage: inbound link U<n> D-XXXX|O-XXXX|DL-XXXX")
            return 1
        ref = rest[0].upper()
        state = desk_api.get_state()
        coll = next((c for c in ("orders", "deals", "demand_leads") if desk_api.find(state, c, ref)), None)
        if not coll:
            print(f"INBOUND: {ref} is not an order, deal or demand lead")
            return 1

        def change(st):
            item = desk_api.find(st, coll, ref)
            nf = desk_api.NOTE_FIELD[coll]
            if _src(m) in str(item.get(nf) or ""):
                return False
            item[nf] = f"[{dt.date.today()} inbound] {who(m)}, {m['date']}: {excerpt(m['text'], 200)} ({_src(m)})" + (
                "\n" + str(item[nf]) if item.get(nf) else "")
            item["_why"] = {"why": f"Linked inbound message {n} to this item (the owner).", "src": _src(m), "by": by}
            return True
        desk_api.update(change, by=by, reason=f"inbound {n}")
        print(f"INBOUND: {n} linked to {ref}")
    elif verb == "ignore":
        reason = " ".join(rest)
        append_jsonl(EVALS, {"id": f"inbound-{n.lower()}-{dt.date.today()}", "kind": "not_a_lead", "party": u["party"],
                             "text": m["text"][:1500], "skus": u["skus"], "reason": reason,
                             "source": f"inbound ignore {n} by the owner {dt.date.today()}"})
        print(f"INBOUND: {n} ignored" + (f": {reason}" if reason else ""))
    else:
        print(__doc__)
        return 1
    ids = json.loads(u["msgs"])
    append_jsonl(LINKS, {"at": stamp, "u": n, "msg_ids": ids, "party": u["party"],
                         "skus": [s for s in u["skus"].split(",") if s], "ref": ref,
                         "disposition": "ignored" if verb == "ignore" else verb, "why": " ".join(rest), "by": "owner"})
    st = "ignored" if verb == "ignore" else "linked"
    con.execute("UPDATE uitem SET status=?, ref=?, why=?, decided=? WHERE n=?",
                ("ignored" if verb == "ignore" else verb + "ed" if verb != "link" else "linked", ref, " ".join(rest), stamp, n))
    con.execute(f"UPDATE msg SET status=?, ref=?, how=? WHERE id IN ({','.join('?' * len(ids))})",
                [st, ref, f"the owner: {verb}"] + ids)
    con.commit()
    return 0


def cmd_pending(argv):
    con = ledger()
    rows = con.execute("SELECT n FROM uitem WHERE status='pending' ORDER BY num DESC").fetchall()
    lim = None if "--all" in argv else 40
    for r in rows[:lim]:
        print(u_line(con, r["n"], slack=False))
    if lim and len(rows) > lim:
        print(f"… {len(rows) - lim} more (--all)")
    print(f"INBOUND: {len(rows)} pending")
    return 0


def unlinked_report(con, days=14, top=15):
    since = (now() - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM msg WHERE commercial=1 AND status='unlinked' AND date>=? ORDER BY date DESC", (since,))]

    groups = {}
    for r in rows:
        groups.setdefault((r["party"], r["skus"]), []).append(r)
    ranked = list(groups.values())
    ranked.sort(key=lambda g: (max(strength(x["text"]) for x in g), max(x["date"] for x in g)), reverse=True)
    return rows, ranked[:top]


def cmd_report(argv):
    days = int(argv[argv.index("--days") + 1]) if "--days" in argv else 14
    top = int(argv[argv.index("--top") + 1]) if "--top" in argv else 15
    con = ledger()
    rows, ranked = unlinked_report(con, days, top)
    tot = con.execute("SELECT status, count(*) c FROM msg WHERE commercial=1 AND date>=? GROUP BY status",
                      ((now() - dt.timedelta(days=days)).strftime("%Y-%m-%d"),)).fetchall()
    print(f"INBOUND report {days} d: " + ", ".join(f"{r['status']} {r['c']}" for r in tot)
          + f"; {len(rows)} unlinked commercial messages in {len(set((r['party'], r['skus']) for r in rows))} groups")
    for g in ranked:
        m = max(g, key=lambda x: (strength(x["text"]), x["date"]))
        print(f"- {m['party']} | {m['date'][:16]} | {who(m)} | {m['u'] or '-'} | {len(g)} msg | {excerpt(m['text'], 200)}")
    return 0


def credential_problems():
    h = load_json(JOB_HEALTH, {})
    out = []
    for r in h.get("last") or []:
        if not r.get("ok") and (str(r.get("name", "")).startswith("cred:")
                                or re.search(r"token|credential|oauth|invalid_grant|auth|login|401|403", str(r.get("detail")), re.I)):
            out.append(r.get("detail") or r.get("name"))
    for k, v in (h.get("told") or {}).items():
        if k.startswith("cred:") and v not in out:
            out.append(v)
    return out


def cmd_digest(argv):
    dry = "--dry" in argv
    con = ledger()
    state = load_json(DESK_STATE, {})
    pend = con.execute("SELECT n FROM uitem WHERE status='pending' ORDER BY last_date DESC").fetchall()
    lines = [f"Inbound check {now():%d %b %H:%M}"]
    lines.append(f"\nUnlinked GPU messages: {len(pend)}")
    for r in pend[:10]:
        u, ms = u_view(con, r["n"])
        m = best_msg(ms)
        lines.append(f"• {r['n']} {u['party']} {str(m['date'])[5:16]}: {excerpt(m['text'], 110)}")
    if len(pend) > 10:
        lines.append(f"  + {len(pend) - 10} more (inbound pending)")
    cut48 = (now() - dt.timedelta(hours=48)).strftime("%Y-%m-%d %H:%M")
    old_intake = [o for o in state.get("orders") or [] if o.get("intake")
                  and str(o.get("intake_at") or ((o.get("history") or [{}])[0].get("at")) or "")[:16].replace("T", " ") < cut48]
    lines.append(f"\nIntake orders older than 48 h: {len(old_intake)}")
    lines += [f"• {o['id']} {o.get('side')} {o.get('company')} {o.get('sku') or ''} (in intake since {str(o.get('intake_at'))[:10]})"
              for o in old_intake[:10]]
    cut3 = (dt.date.today() - dt.timedelta(days=3)).isoformat()
    old_leads = [d for d in state.get("demand_leads") or [] if d.get("status") == "open"
                 and str(d.get("captured_at") or d.get("quoted") or "")[:10] < cut3]
    lines.append(f"\nOpen demand leads older than 3 days: {len(old_leads)}")
    lines += [f"• {d['id']} {d.get('company')} {d.get('sku') or ''} (since {str(d.get('captured_at') or d.get('quoted'))[:10]}; "
              f"missing {', '.join(d.get('missing') or []) or '?'})" for d in old_leads[:10]]
    creds = credential_problems()
    lines.append(f"\nDead credentials: {len(creds) or 'none'}")
    lines += [f"• {c[:160]}" for c in creds[:8]]
    text = "\n".join(lines)
    if dry:
        print(text)
        return 0
    import job_health
    ok = job_health.telegram_send(text)
    print(f"INBOUND_DIGEST: {'sent' if ok else 'NOT sent'} ({len(pend)} unlinked, {len(old_intake)} intake, "
          f"{len(old_leads)} leads, {len(creds)} creds)")
    return 0 if ok else 1


def main():
    argv = sys.argv[1:]
    cmd = argv[0] if argv else "pending"
    if cmd == "run":
        return cmd_run(argv[1:])
    if cmd == "pending":
        return cmd_pending(argv[1:])
    if cmd == "report":
        return cmd_report(argv[1:])
    if cmd == "digest":
        return cmd_digest(argv[1:])
    if cmd in ("order", "lead", "link", "ignore"):
        return decide(argv)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())

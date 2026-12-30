#!/usr/bin/env python3
"""match_core.py: Shared parts of matching: chip and region names, party names, the evidence store.
"""
import json
import bos_config as C
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path

HOME = Path.home()
FD = C.DATA / "state"
BASE = C.DATA / "match"
DB = BASE / "corpus.db"
PROFILES = BASE / "profiles"
RUNS = BASE / "runs.jsonl"
OUTCOMES = BASE / "outcomes.jsonl"
WEIGHTS = BASE / "weights.json"
INGEST_STATE = BASE / "ingest_state.json"
DESK_STATE = FD / "state.json"
NEG_DIR = C.NOTES / "negotiations"
MEETINGS_DIR = C.NOTES / "meetings"
WIKI_FACTS = C.NOTES / "wiki" / "facts" / "ledger.jsonl"
WIKI_EDGES = C.NOTES / "wiki" / "graph" / "edges.jsonl"

OWN_DOMAINS = {C.OWN_DOMAIN}
FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "yahoo.de", "outlook.com", "hotmail.com", "icloud.com",
             "me.com", "proton.me", "protonmail.com", "gmx.de", "gmx.net", "web.de", "live.com", "aol.com"}
BLOCK_RE = C.BLOCK
BLOCKED_PARTY = re.compile(r"^(" + "|".join(re.sub(r"[^a-z0-9]+", "-", x.lower()) for x in (C.COMPANY, C.OWNER)) + r"|unknown)$")

NEVER_BUYER = {re.sub(r"[^a-z0-9]+", "-", x) for x in C.NEVER_CUSTOMER}
CANONICAL = {re.sub(r"[^a-z0-9]+", "-", k): re.sub(r"[^a-z0-9]+", "-", v.lower()) for k, v in C.ALIASES.items()}
ALIASES_FILE = BASE / "aliases.json"
try:
    CANONICAL.update({k: v for k, v in json.loads(ALIASES_FILE.read_text()).items() if not k.startswith("_")})
except Exception:
    pass


def slugify(name):
    s = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    s = re.sub(r"-(inc|llc|ltd|gmbh|ag|corp|corporation|co|limited|labs-inc|sa|bv|pte-ltd|pte)$", "", s)
    s = s[:60] or "unknown"
    return CANONICAL.get(s, s)


def now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def today():
    return date.today().isoformat()


def days_ago(d):
    try:
        return (date.today() - date.fromisoformat(str(d)[:10])).days
    except Exception:
        return 9999


def read_jsonl(p):
    p = Path(p)
    if not p.exists():
        return []
    out = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out


def append_jsonl(p, row):
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_json(p, default=None):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return default if default is not None else {}


def save_json(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False))
    tmp.replace(p)


def desk_state():
    return load_json(DESK_STATE, {})


SKU_PATTERNS = [
    ("GB300", r"gb\s?300"), ("GB200", r"gb\s?200"), ("B300", r"\bb\s?300|blackwell ultra|hgx\s?b300"),
    ("B200", r"\bb\s?200|hgx\s?b200"), ("H200", r"\bh\s?200"), ("H100", r"\bh\s?100"), ("H20", r"\bh20\b"),
    ("MI355X", r"mi\s?355"), ("MI325X", r"mi\s?325"), ("MI300X", r"mi\s?300"), ("A100", r"\ba\s?100"),
    ("L40S", r"l40"), ("RTX6000", r"rtx\s?(pro\s?)?6000|rtx pro"), ("VR200", r"vera rubin|\bvr\s?200|\brubin"),
]

SUBST = {
    ("B300", "B200"): .55, ("B200", "B300"): .75, ("B300", "GB300"): .5, ("GB300", "B300"): .6,
    ("B200", "GB200"): .5, ("GB200", "B200"): .6, ("GB300", "GB200"): .4, ("GB200", "GB300"): .7,
    ("H200", "H100"): .55, ("H100", "H200"): .8, ("H200", "B200"): .55, ("H100", "B200"): .45,
    ("B200", "H200"): .35, ("H200", "B300"): .4, ("MI355X", "MI325X"): .5, ("MI325X", "MI355X"): .7,
    ("MI355X", "B200"): .35, ("B200", "MI355X"): .3, ("B300", "MI355X"): .25, ("MI300X", "MI325X"): .7,
    ("VR200", "GB300"): .4, ("A100", "H100"): .6, ("L40S", "RTX6000"): .6, ("RTX6000", "L40S"): .5,
}


def canon_skus(text):
    t = str(text or "").lower()
    out = []
    for name, pat in SKU_PATTERNS:
        if re.search(pat, t) and name not in out:
            out.append(name)

    for g, b in (("GB300", "B300"), ("GB200", "B200")):
        if g in out and b in out and not re.search(r"(?<!g)\bb\s?" + b[1:], t):
            out.remove(b)
    return out


def sku_fit(wanted, offered):
    if not wanted:
        return 0.3
    best = 0.0
    for w, wt in wanted.items():
        s = 1.0 if w == offered else SUBST.get((w, offered), 0.0)
        best = max(best, s * min(1.0, float(wt or 0.5) + 0.3))
    return best


COUNTRY_REGION = {
    "us": "US", "usa": "US", "united states": "US", "north america": "US", "texas": "US", "california": "US",
    "north carolina": "US", "virginia": "US", "chicago": "US", "new york": "US", "ohio": "US", "georgia": "US",
    "oregon": "US", "arizona": "US", "utah": "US", "nevada": "US", "memphis": "US", "dallas": "US",
    "canada": "CA", "toronto": "CA", "quebec": "CA", "montreal": "CA", "alberta": "CA",
    "europe": "EU", "eu": "EU", "germany": "EU", "france": "EU", "netherlands": "EU", "norway": "EU",
    "sweden": "EU", "finland": "EU", "iceland": "EU", "uk": "EU", "united kingdom": "EU", "london": "EU",
    "switzerland": "EU", "luxembourg": "EU", "poland": "EU", "spain": "EU", "italy": "EU", "denmark": "EU",
    "portugal": "EU", "ireland": "EU", "austria": "EU",
    "apac": "APAC", "asia": "APAC", "india": "APAC", "singapore": "APAC", "japan": "APAC", "korea": "APAC",
    "taiwan": "APAC", "australia": "APAC", "malaysia": "APAC", "indonesia": "APAC", "thailand": "APAC",
    "vietnam": "APAC", "hong kong": "APAC", "philippines": "APAC",
    "middle east": "MEA", "uae": "MEA", "saudi": "MEA", "ksa": "MEA", "qatar": "MEA", "africa": "MEA",
    "latam": "LATAM", "brazil": "LATAM", "mexico": "LATAM", "chile": "LATAM",
}
REGION_NEAR = {("US", "CA"): .8, ("CA", "US"): .8, ("EU", "MEA"): .3, ("MEA", "EU"): .3}


def canon_regions(text):
    t = " " + str(text or "").lower() + " "
    out = []
    for k, r in COUNTRY_REGION.items():
        if re.search(r"(?<![a-z])" + re.escape(k) + r"(?![a-z])", t) and r not in out:
            out.append(r)
    if re.search(r"\bany\b|anywhere|global|flexible|agnostic", t):
        out.append("ANY")
    return out


def region_fit(wanted, offered):
    if not wanted:
        return 0.5
    if "ANY" in wanted:
        return 0.85
    return max((1.0 if w == offered else REGION_NEAR.get((w, offered), 0.1)) * min(1, float(wt or .5) + .3)
               for w, wt in wanted.items())


SCHEMA = """
CREATE TABLE IF NOT EXISTS party(
  slug TEXT PRIMARY KEY, name TEXT, roles TEXT, aliases TEXT, domains TEXT, stage TEXT, kind_detail TEXT,
  excluded INTEGER DEFAULT 0, updated TEXT);
CREATE TABLE IF NOT EXISTS evidence(
  id TEXT PRIMARY KEY, party TEXT, source TEXT, date TEXT, title TEXT, author TEXT, text TEXT, link TEXT,
  struct TEXT, added TEXT);
CREATE INDEX IF NOT EXISTS ev_party ON evidence(party, date);
CREATE INDEX IF NOT EXISTS ev_source ON evidence(source);
CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5(id UNINDEXED, party UNINDEXED, title, text);
"""


def db():
    BASE.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB, timeout=60)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def put_evidence(con, ev):
    text = ev.get("text") or ""
    if BLOCK_RE.search(text) or BLOCK_RE.search(ev.get("title") or ""):
        return False
    old = con.execute("SELECT text, party FROM evidence WHERE id=?", (ev["id"],)).fetchone()
    if old and old["text"] == text and old["party"] == ev.get("party"):
        return False
    con.execute("INSERT OR REPLACE INTO evidence(id,party,source,date,title,author,text,link,struct,added) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ev["id"], ev.get("party"), ev["source"], ev.get("date", "")[:16], ev.get("title", ""),
                 ev.get("author", ""), text, ev.get("link", ""),
                 json.dumps(ev.get("struct")) if ev.get("struct") is not None else None, now_iso()))
    con.execute("DELETE FROM evidence_fts WHERE id=?", (ev["id"],))
    con.execute("INSERT INTO evidence_fts(id,party,title,text) VALUES(?,?,?,?)",
                (ev["id"], ev.get("party"), ev.get("title", ""), text))
    return True


class Registry:

    def __init__(self, con=None):
        self.con = con
        self.parties = {}
        self.by_alias = {}
        self.by_domain = {}
        self._build()

    def _add(self, name, role=None, aliases=(), domains=(), stage=None, kind_detail=None):
        slug = slugify(name)
        if not name or BLOCKED_PARTY.match(slug) or BLOCK_RE.search(str(name)):
            return None
        p = self.parties.setdefault(slug, {"name": name, "roles": set(), "aliases": set(), "domains": set(),
                                           "stage": {}, "kinds": set()})
        if role:
            p["roles"].add(role)
        if stage and role:
            p["stage"][role] = stage
        if kind_detail:
            p["kinds"].add(kind_detail)
        for a in [name, *aliases]:
            a = str(a or "").strip()
            if len(a) >= 3:
                p["aliases"].add(a)
                self.by_alias.setdefault(self._norm(a), slug)
        for d in domains:
            d = str(d or "").lower().strip().lstrip("@")
            if d and "." in d and d not in FREE_MAIL and d not in OWN_DOMAINS and not BLOCK_RE.search(d):
                p["domains"].add(d)
                self.by_domain.setdefault(d, slug)
        return slug

    @staticmethod
    def _norm(s):
        s = re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()
        return re.sub(r"\s+(inc|llc|ltd|gmbh|ag|corp|labs|limited|co)$", "", s)

    def _build(self):
        st = desk_state()
        role_of = {"customer": "buyer", "supplier": "supplier", "deskaas": "deskaas"}
        for a in st.get("accounts", []):
            if a.get("removed") or a.get("merged_into"):
                continue
            doms = re.findall(r"@?([\w-]+(?:\.[\w-]+)+)", a.get("emails") or "")
            self._add(a["name"], role_of.get(a.get("kind"), a.get("kind")),
                      re.split(r"[,;/]", a.get("aliases") or ""), doms, a.get("stage"), a.get("kind"))
        for b in st.get("brokers", []):
            self._add(b["name"], "broker", re.split(r"[,;/]", b.get("aliases") or ""),
                      re.findall(r"@([\w-]+(?:\.[\w-]+)+)", b.get("contacts") or ""), b.get("stage"))
        for o in st.get("orders", []):
            self._add(o.get("company"), "buyer" if o.get("side") == "Bid" else "supplier")
        for d in st.get("deals", []):
            self._add(d.get("customer"), "buyer")
            self._add(d.get("supplier"), "supplier")
        for c in st.get("contacts", []):
            em = (c.get("email") or "").lower()
            if c.get("company") and "@" in em:
                slug = slugify(c["company"])
                if slug in self.parties:
                    self._add(c["company"], domains=[em.split("@")[1]])

        for p in NEG_DIR.glob("*.md"):
            if p.name == "index.md":
                continue
            m = re.search(r"^company:\s*(.+)$", p.read_text(errors="ignore")[:800], re.M)
            if m:
                self._add(m.group(1).strip(), None, [p.stem])
        self._learn_domains()
        for slug in NEVER_BUYER:
            if slug in self.parties:
                self.parties[slug]["roles"].discard("buyer")

    def _learn_domains(self):
        votes = {}
        feed = load_json(FD / "conversation_activity.json", {})
        for m in (feed.get("messages") or {}).values():
            slug = self.resolve(m.get("company")) if m.get("company") else None
            if not slug or m.get("channel") != "email":
                continue
            for a in m.get("participants") or []:
                d = str(a).lower().rsplit("@", 1)[-1]
                if "@" in str(a) and d not in FREE_MAIL and d not in OWN_DOMAINS:
                    votes.setdefault(d, {}).setdefault(slug, 0)
                    votes[d][slug] += 1
        for d, v in votes.items():
            slug, n = max(v.items(), key=lambda x: x[1])
            if d not in self.by_domain and n >= 2 and n >= 0.7 * sum(v.values()):
                self.by_domain[d] = slug
                self.parties[slug]["domains"].add(d)
        compact = {re.sub(r"[^a-z0-9]", "", s): s for s in self.parties}
        self._compact = {k: v for k, v in compact.items() if len(k) >= 4}

    def _domain_by_name(self, dom):
        stem = re.sub(r"[^a-z0-9]", "", dom.split(".")[0])
        if len(stem) < 4 or dom in FREE_MAIL:
            return None
        if stem in self._compact:
            return self._compact[stem]
        best = None
        for k, s in self._compact.items():
            if len(k) >= 5 and (stem.startswith(k) or k.startswith(stem) and len(stem) >= 6):
                if not best or len(k) > len(best[0]):
                    best = (k, s)
        return best[1] if best else None

    def resolve(self, name):
        if not name:
            return None
        s = slugify(name)
        if s in self.parties:
            return s
        return self.by_alias.get(self._norm(name))

    def resolve_channel(self, channel):
        c = str(channel or "").lstrip("#").lower()
        c = re.sub(r"-desk$", "", c)
        if c in self.parties:
            return c
        r = self.resolve(c.replace("-", " "))
        if r:
            return r
        for part in c.split("-"):
            if len(part) >= 4 and part in self.parties:
                return part
        return None

    def resolve_email(self, addr):
        addr = str(addr or "").lower()
        if "@" not in addr:
            return None
        dom = addr.rsplit("@", 1)[1].strip(">").strip()
        if dom in self.by_domain:
            return self.by_domain[dom]
        parts = dom.split(".")
        for i in range(1, len(parts) - 1):
            d = ".".join(parts[i:])
            if d in self.by_domain:
                return self.by_domain[d]
        if dom.endswith(("google.com", "docusign.net", "ubs.com")) or "notification" in dom:
            return None
        s = self._domain_by_name(dom)
        if s:
            self.by_domain[dom] = s
        return s

    def excluded(self, slug):
        return bool(BLOCKED_PARTY.match(slug or "")) or BLOCK_RE.search(slug or "") is not None

    def save(self, con):
        for slug, p in self.parties.items():
            con.execute("INSERT OR REPLACE INTO party(slug,name,roles,aliases,domains,stage,kind_detail,excluded,updated)"
                        " VALUES(?,?,?,?,?,?,?,?,?)",
                        (slug, p["name"], json.dumps(sorted(p["roles"])), json.dumps(sorted(p["aliases"])[:40]),
                         json.dumps(sorted(p["domains"])), json.dumps(p["stage"]), json.dumps(sorted(p["kinds"])),
                         int(self.excluded(slug)), now_iso()))

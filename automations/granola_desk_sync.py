#!/usr/bin/env python3
"""granola_desk_sync.py: Reads each meeting note and transcript and updates the accounts that were really discussed.
"""
import argparse
import datetime as dt
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bos_config as C
from llm_common import claude_json as llm_json
from checkin_reader import is_checkin

HOME = Path.home()
MEETINGS_DIR = C.NOTES / "meetings"
STATE_FILE = C.DATA / "state" / "granola_desk_sync.json"
CHANGES_FILE = C.DATA / "state" / "granola_desk_changes.jsonl"
API = C.DESK_URL + "/api/state"
CLAUDE = shutil.which("claude") or str("claude")
MODEL = "sonnet"
NO_TOOLS = "Bash,Edit,Write,Read,Glob,Grep,WebFetch,WebSearch,NotebookEdit,Task,Agent,TodoWrite"
BLOCK_RE = C.BLOCK
MAX_TRANSCRIPT = 30000
FIRST = "Initial conversation"


PIPES = {
    "supplier": ["Initial conversation", "Capacity qualified", "NDA signed", "Dataroom created (MSA, SLA)",
                 "Referral agreement sent", "Referral Agreement signed", "Archive"],
    "customer": ["Initial conversation", "Requirements qualified", "Proposal / quote sent", "LOI signed",
                 "Deal", "Archive"],
    "deskaas": ["Initial conversation", "Terms discussed", "Agreement drafted", "Sent for signature",
                "DeskaaS Agreement signed"],
    "brokers": ["Initial conversation", "Terms discussed", "Agreement drafted", "Sent for signature",
                "Co-brokerage agreement signed"],
}
BROKER_STAGE_MAP = {"Signed": "Co-brokerage agreement signed", "Active deals": "Co-brokerage agreement signed"}
NEVER_SET = {"Archive", "Deal"}
UNKNOWN_RE = re.compile(r"\b(tbd|unknown|unnamed|n/?a)\b|company not|\?", re.I)
KIND_ALIASES = {"demand": "customer", "customers": "customer", "supply": "supplier", "suppliers": "supplier",
                "broker": "brokers"}

CANONICAL = C.ALIASES


def log(*a):
    print(f"[{dt.datetime.now():%F %T}]", *a, flush=True)


def norm_co(x):
    s = str(x or "").lower()
    s = re.sub(r"^\s*\d{1,2}\s*[-–.)]\s*", "", s)
    s = re.sub(r"\(.*?\)", "", s)
    s = re.sub(r"\.(com|ai|at|io|xyz|net|co|ch|de|space|inc)\b", "", s)
    s = re.sub(r"\b(inc|ltd|gmbh|ag|llc|corp|sa)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def same_co(a, b):
    a, b = norm_co(a), norm_co(b)
    if not a or not b:
        return False
    return a == b or (len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a)))


def card_matches(row, name):
    names = [row.get("name", "")] + [x.strip() for x in str(row.get("aliases") or "").split(",") if x.strip()]
    return any(same_co(n, name) for n in names)


def claude_json(prompt, ref=""):
    out = llm_json(prompt, job="granola_desk_sync", ref=ref, model=MODEL, timeout=420)
    return out if isinstance(out, dict) else None


def parse_meeting(path):
    t = path.read_text(errors="replace")
    fm = t.split("---", 2)[1] if t.startswith("---") else ""
    get = lambda k: (re.search(rf"^{k}:\s*\"?(.*?)\"?\s*$", fm, re.M) or [None, ""])[1]
    body = t.split("---", 2)[-1]
    transcript = body.split("## Transcript", 1)[1] if "## Transcript" in body else ""
    notes = body.split("## Transcript", 1)[0]
    strip = lambda s: "\n".join(l for l in s.splitlines() if not BLOCK_RE.search(l))
    return {
        "stem": path.stem, "title": get("title") or path.stem, "date": get("date") or path.stem[:10],
        "link": get("web_url"), "blocked": bool(BLOCK_RE.search(get("title") + " " + get("attendees"))),
        "notes": strip(notes).strip(), "transcript": strip(transcript).strip()[:MAX_TRANSCRIPT],
        "hash": hashlib.sha1(t.encode()).hexdigest()[:16],
    }


def build_prompt(m, state):
    cards = []
    for r in state.get("accounts", []):
        cards.append(f"- {r.get('kind')} | {r.get('name')} | stage: {r.get('stage') or FIRST} | next step: {r.get('next_step') or '-'}")
    for b in state.get("brokers", []):
        st = BROKER_STAGE_MAP.get(b.get("stage"), b.get("stage") or FIRST)
        cards.append(f"- brokers | {b.get('name')} | stage: {st} | next step: {b.get('next_step') or '-'}")
    deals = [f"- {d.get('dealname')} (customer: {d.get('customer')}, supplier: {d.get('supplier')}, stage: {d.get('stage')})"
             for d in state.get("deals", [])]
    stages = "\n".join(f"- {k}: " + " > ".join(s for s in v if s not in NEVER_SET) for k, v in PIPES.items())
    return f"""You maintain the CRM ("DealDesk") of a GPU-compute brokerage.
The desk brokers GPU capacity and hardware between suppliers (neoclouds, data centres, hardware vendors) and
customers, signs referral agreements with suppliers, co-brokerage agreements with other brokers, and offers
"DeskaaS" (desk-as-a-service) to partners.

Below is one meeting recorded by Granola (notes + transcript; "Me" = the owner). Decide which EXTERNAL counterparties
were substantively discussed as a supplier, customer, DeskaaS partner or broker of the desk, and what changed for each.

Return ONE JSON object and nothing else:
{{"skip": false, "reason": "",
  "updates": [{{"company": "<exact name of the existing card if one matches, else the company's name>",
               "kind": "supplier|customer|deskaas|brokers",
               "new_card": false,
               "summary": "<1-2 sentences: what was discussed / agreed with or about this company in this meeting>",
               "next_step": "<the concrete next step for the desk with this company, max 140 chars, or empty>",
               "stage": "<a stage from the list for that kind, ONLY if this meeting clearly shows it was reached, else empty>",
               "stage_evidence": "<short verbatim quote from the meeting proving the stage, else empty>"}}]}}

Rules:
- Set "skip": true (no updates) when the meeting is personal, or internal-only.
- Only companies that were actually discussed in substance. Ignore companies mentioned in passing, tools, investors
  talked about in general, and the desk itself.
- Prefer an existing card (match by name, case-insensitive). "new_card": true only for a company with no card that
  is a real prospective supplier / customer / DeskaaS partner / broker after this meeting, and only under ONE kind
  (its main relationship). Never create a card named after a person or for a company whose name is not stated in
  the meeting; put such a lead into the next step of the related existing card instead.
- A company may appear twice with different kinds only if the meeting covered both relationships.
- Stages only move forward. Leave "stage" empty unless the meeting states the milestone happened (e.g. an NDA was
  signed, a quote was sent, an agreement was signed). Plans and intentions are a next step, not a stage.
- Write in English, factual, no speculation.

Stages per board:
{stages}

Existing pipeline cards:
{chr(10).join(cards) or '(none)'}

Open deals:
{chr(10).join(deals) or '(none)'}

=== MEETING ===
Title: {m['title']}
Date: {m['date']}

{m['notes']}

=== TRANSCRIPT (may be truncated) ===
{m['transcript']}
"""


def get_state():
    with urllib.request.urlopen(API, timeout=30) as r:
        return json.load(r)


def post_state(state):
    body = json.dumps(state, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(API, data=body, method="POST", headers={"Content-Type": "application/json", "X-Desk-Actor": "granola_desk_sync"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return 200, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def forward(kind, cur, new):
    st = PIPES[kind]
    if new not in st or new in NEVER_SET:
        return False
    cur = BROKER_STAGE_MAP.get(cur, cur)
    if cur == "Archive":
        return False
    ci = st.index(cur) if cur in st else 0
    return st.index(new) > ci


def apply(state, m, updates):
    changes, date, created = [], m["date"], set()
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    for u in updates:
        name = " ".join(str(u.get("company") or "").split())
        name = CANONICAL.get(name.lower(), name)
        kind = KIND_ALIASES.get(str(u.get("kind") or "").lower(), str(u.get("kind") or "").lower())
        summary = " ".join(str(u.get("summary") or "").split())
        next_step = " ".join(str(u.get("next_step") or "").split())[:200]
        stage, evidence = str(u.get("stage") or "").strip(), str(u.get("stage_evidence") or "").strip()
        if kind not in PIPES or not norm_co(name) or BLOCK_RE.search(name + " " + summary + " " + next_step):
            continue
        if kind == "customer" and name.lower() in C.NEVER_CUSTOMER:
            kind = "deskaas"
        if u.get("new_card") and (UNKNOWN_RE.search(name) or norm_co(name) in created):
            u = dict(u, new_card=False)
        tag = f"{name} [{kind}]"
        if kind == "brokers":
            rows = state.setdefault("brokers", [])
            row = next((b for b in rows if card_matches(b, name)), None)
            if not row:
                if not u.get("new_card"):
                    continue
                row = {"id": "BR-" + norm_co(name), "name": name, "stage": FIRST, "split": "40/40/20",
                       "agreement_status": "", "last_interaction": date, "next_step": "", "notes": "",
                       "source": "granola"}
                rows.append(row)
                created.add(norm_co(name))
                changes.append(f"{tag}: added to the Broker board → {FIRST}")
                row["_why"] = {"why": f"New card: first named as a counterparty in the {date} meeting \"{m['title']}\". {summary[:300]}",
                               "src": m.get("link") or f"granola: {m['stem']}", "by": "granola_desk_sync"}
            fresh = date >= str(row.get("last_interaction") or "")
            if fresh:
                row["last_interaction"] = date
            if next_step and fresh and next_step != row.get("next_step"):
                row["next_step"] = next_step
                row.setdefault("_why", {"why": f"Next step taken from the {date} meeting \"{m['title']}\".",
                                        "src": m.get("link") or f"granola: {m['stem']}", "by": "granola_desk_sync"})
                changes.append(f"{tag}: next step → {next_step}")
            if stage and evidence and forward(kind, row.get("stage") or FIRST, stage):
                changes.append(f"{tag}: stage {row.get('stage') or FIRST} → {stage} (\"{evidence[:120]}\")")
                row["stage"] = stage
                row["_why"] = {"why": f"Stage moved after the {date} meeting \"{m['title']}\". Said in the meeting: \"{evidence[:300]}\"",
                               "src": m.get("link") or f"granola: {m['stem']}", "by": "granola_desk_sync"}
            if summary and not row.get("notes"):
                row["notes"] = f"[{date} meeting] {summary}"
        else:
            rows = state.setdefault("accounts", [])
            row = next((r for r in rows if r.get("kind") == kind and card_matches(r, name)), None)
            if not row and not u.get("new_card"):
                row = next((r for r in rows if card_matches(r, name)), None)
                if row:
                    kind = row.get("kind")
                    tag = f"{row.get('name')} [{kind}]"
            if not row:
                if not u.get("new_card"):
                    continue
                row = {"id": f"{kind}::{norm_co(name)}", "kind": kind, "name": name, "stage": FIRST,
                       "updated": date, "source": "granola"}
                rows.insert(0, row)
                created.add(norm_co(name))
                changes.append(f"{tag}: added to the board → {FIRST}")
                row["_why"] = {"why": f"New card: first named as a counterparty in the {date} meeting \"{m['title']}\". {summary[:300]}",
                               "src": m.get("link") or f"granola: {m['stem']}", "by": "granola_desk_sync"}
            fresh = date >= str(row.get("updated") or "")
            if fresh:
                row["updated"] = date
            if next_step and fresh and next_step != row.get("next_step"):
                row["next_step"] = next_step
                row.setdefault("_why", {"why": f"Next step taken from the {date} meeting \"{m['title']}\".",
                                        "src": m.get("link") or f"granola: {m['stem']}", "by": "granola_desk_sync"})
                changes.append(f"{tag}: next step → {next_step}")
            if stage and evidence and kind in PIPES and forward(kind, row.get("stage") or FIRST, stage):
                changes.append(f"{tag}: stage {row.get('stage') or FIRST} → {stage} (\"{evidence[:120]}\")")
                row["stage"] = stage
                row["_why"] = {"why": f"Stage moved after the {date} meeting \"{m['title']}\". Said in the meeting: \"{evidence[:300]}\"",
                               "src": m.get("link") or f"granola: {m['stem']}", "by": "granola_desk_sync"}
            if summary and not row.get("note"):
                row["note"] = f"[{date} meeting] {summary}"
        if summary:
            co = row.get("name") or name
            aid = "A-GR" + hashlib.sha1(f"{m['stem']}|{norm_co(co)}|{kind}".encode()).hexdigest()[:8].upper()
            acts = state.setdefault("activity", [])
            rec = {"id": aid, "type": "meeting", "company": co, "contact": "", "date": date,
                   "notes": f"{m['title']}: {summary}" + (f"\n{m['link']}" if m["link"] else ""),
                   "next_action": next_step, "due_date": "", "source": "granola", "updated_at": now}
            old = next((a for a in acts if a.get("id") == aid), None)
            if old:
                if (old.get("notes"), old.get("next_action")) != (rec["notes"], rec["next_action"]):
                    rec["version"] = int(old.get("version") or 1) + 1
                    old.update(rec)
                    changes.append(f"{co}: meeting log entry updated")
            else:
                rec["version"] = 1
                acts.append(rec)
                changes.append(f"{co}: meeting logged in activity")
    return changes


def write_desk(m, updates, dry):
    for _ in range(5):
        state = get_state()
        changes = apply(state, m, updates)
        if not changes or dry:
            return changes
        state["_baseRev"] = state.get("_rev", 0)
        state.pop("_rev", None)
        code, res = post_state(state)
        if code == 200 and res.get("ok"):
            return changes
        if code != 409:
            raise RuntimeError(f"desk write failed ({code}): {res.get('error')}")
        time.sleep(0.5)
    raise RuntimeError("desk write failed: kept conflicting with concurrent saves")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since-days", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", default="")
    a = ap.parse_args()

    st = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else None
    files = sorted(p for p in MEETINGS_DIR.glob("*.md") if p.name != "README.md")
    if st is None:
        st = {"done": {}}
        cutoff = (dt.date.today() - dt.timedelta(days=a.since_days if a.since_days is not None else 2)).isoformat()
        for p in files:
            if p.stem[:10] < cutoff:
                st["done"][p.stem] = "baseline"
    elif a.since_days is not None:
        cutoff = (dt.date.today() - dt.timedelta(days=a.since_days)).isoformat()
        for p in files:
            if p.stem[:10] >= cutoff:
                st["done"].pop(p.stem, None)

    todo = []
    for p in files:
        if a.only and a.only not in p.stem:
            continue
        m = parse_meeting(p)
        prev = st["done"].get(p.stem)
        if prev == m["hash"] or (prev == "baseline" and not a.only):
            continue
        todo.append(m)
    if not todo:
        if not a.dry_run:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(json.dumps(st, indent=1))
        return

    for m in todo:
        if m["blocked"]:
            log(f"{m['stem']}: skipped (BLOCK)")
            st["done"][m["stem"]] = m["hash"]
            continue
        if is_checkin(m["title"]):
            log(f"{m['stem']}: skipped (order book check-in, checkin_reader)")
            st["done"][m["stem"]] = m["hash"]
            continue
        res = claude_json(build_prompt(m, get_state()))
        if res is None:
            log(f"{m['stem']}: no model result, will retry next run")
            continue
        updates = [] if res.get("skip") else (res.get("updates") or [])
        try:
            changes = write_desk(m, updates, a.dry_run)
        except Exception as e:
            log(f"{m['stem']}: {e}")
            continue
        if res.get("skip"):
            log(f"{m['stem']}: skipped ({str(res.get('reason') or '')[:120]})")
        else:
            log(f"{m['stem']}: {len(updates)} companies, {len(changes)} changes" + (" [dry-run]" if a.dry_run else ""))
        for c in changes:
            log("   ", c)
        if not a.dry_run:
            st["done"][m["stem"]] = m["hash"]
            if changes:
                with CHANGES_FILE.open("a") as f:
                    f.write(json.dumps({"at": dt.datetime.now().strftime("%F %T"), "meeting": m["stem"],
                                        "title": m["title"], "changes": changes}, ensure_ascii=False) + "\n")
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(json.dumps(st, indent=1))


if __name__ == "__main__":
    main()

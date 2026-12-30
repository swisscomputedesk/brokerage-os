#!/usr/bin/env python3
"""task_gate.py: Decides whether something said in a meeting, mail or Slack is a task for the owner, something to wait for, or noise.
"""
import argparse
import datetime as dt
import hashlib
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bos_config as C
import conversation_sync as cs

HOME = Path.home()
TASKS_DIR = C.NOTES / "tasks"
MEETINGS_DIR = C.NOTES / "meetings"
STATE_FILE = C.DATA / "state" / "task_gate.json"
DECISIONS = C.DATA / "state" / "task_gate_decisions.jsonl"
API = C.DESK_URL + "/api/state"
TELEGRAM_ENV = C.SECRETS / "telegram.env"
OWNER_DM = C.TELEGRAM_CHAT

LIVE_CONF = 0.75
MAX_LIVE = 6
SHADOW = {"email", "slack"}
MAX_TRANSCRIPT = 30000
PENDING_DAYS = 7
BLOCK_RE = cs.BLOCK_RE
CALENDAR_RE = re.compile(r"^(re:\s*)?(appointment (booked|canceled|cancelled|rescheduled)|accepted|declined|"
                         r"tentative|proposed new time|invitation|updated invitation|canceled event)\b", re.I)
OWNER_RE = re.compile(r"\b(the owner|" + re.escape(C.OWNER) + r"|me)\b", re.I)


def log(*a):
    print(dt.datetime.now().strftime("%F %T"), "[task_gate]", *a, flush=True)


def load_state():
    st = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    st.setdefault("meetings", {})
    st.setdefault("gmail_after", 0)
    st.setdefault("gmail_seen", [])
    st.setdefault("slack", {})
    st.setdefault("pending", [])
    st.setdefault("next_p", 1)
    st.setdefault("created", {})
    st.setdefault("closed", [])
    return st


def save_state(st):
    st["gmail_seen"] = st["gmail_seen"][-3000:]
    st["closed"] = st["closed"][-60:]
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1, ensure_ascii=False))
    tmp.replace(STATE_FILE)


def decision(**kw):
    kw["at"] = dt.datetime.now().strftime("%F %T")
    with DECISIONS.open("a") as f:
        f.write(json.dumps(kw, ensure_ascii=False) + "\n")


def desk_tasks():
    with urllib.request.urlopen(API, timeout=60) as r:
        st = json.load(r)
    archived = {a.get("recordId"): a.get("record", {}) for a in st.get("archive") or []
                if isinstance(a, dict) and a.get("collection") == "tasks"}
    return st.get("tasks") or [], archived


def norm(s):
    return re.sub(r"[^a-z0-9 ]", " ", (s or "").lower().replace("**", ""))


STOP = set("the a an to of for and with on in at by from re is be our his her their".split())


def tokens(s):
    return {w for w in norm(s).split() if w not in STOP and len(w) > 2}


def similar(a, b):
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def brain_files_by_desk_id():
    out = {}
    for p in TASKS_DIR.glob("*.md"):
        m = re.search(r"^desk_id:\s*(\S+)", p.read_text(errors="replace")[:1500], re.M)
        if m:
            out[m.group(1)] = p
    return out


def slugify(s):
    return "-".join(re.findall(r"[a-z0-9]+", s.lower())[:7])[:55].strip("-") or "task"


def clean_title(s):
    s = re.sub(r"\*+", "", s or "").strip().strip('"').strip()
    s = re.sub(r"\s*\((the owner|" + re.escape(C.OWNER) + r")\)\s*$", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s)[:140]


def write_task(it, ref, live=True):
    title = clean_title(it["title"])
    kind = it.get("kind", "owner_task")
    if kind == "waiting":
        who = (it.get("owner") or "them").strip()
        title = title if title.lower().startswith("waiting") else f"Waiting on {who}: {title}"
    date = ref.get("date") or dt.date.today().isoformat()
    key = hashlib.sha1(f"{ref['id']}|{title.lower()}".encode()).hexdigest()[:10]
    path = TASKS_DIR / f"{date}-gate-{slugify(title)}-{key[:4]}.md"
    if path.exists():
        return key
    due = it.get("due") or ""
    if kind == "waiting" and not due:
        due = (dt.date.fromisoformat(date) + dt.timedelta(days=3)).isoformat()
    note = f"From {ref['source']}: {ref['title']} ({date})"
    if it.get("evidence"):
        note += f' — "{it["evidence"].strip()[:220]}"'
    front = [f'title: "{title.replace(chr(34), chr(39))}"', "type: task", "status: open",
             f"captured: {date}", f"source: {ref['source']}",
             f"owner: {'Owner' if kind == 'owner_task' else (it.get('owner') or 'them')}"]
    if due:
        front.append(f"due: {due}")
    if (it.get("priority") or "") in ("high", "urgent"):
        front.append(f"priority: {it['priority']}")
    if kind == "waiting":
        front.append("category: waiting")
    else:
        cat = (it.get("category") or "dealdesk").strip().lower()
        front.append(f"category: {cat if cat in ('dealdesk', 'admin', 'other') else 'dealdesk'}")
    if it.get("company"):
        front.append(f'company: "{it["company"]}"')
    front.append(f'desk_notes: "{note.replace(chr(34), chr(39))}"')
    if ref.get("link"):
        front.append(f"desk_link: {ref['link']}")
    front += [f"gate_key: {key}", f"tags: [task, {ref['source']}, gate]"]
    body = f"\n{note}\n"
    if ref.get("stem"):
        body += f"\nMeeting: [[{ref['stem']}]]\n"
    path.write_text("---\n" + "\n".join(front) + "\n---\n" + body, encoding="utf-8")
    return key


def merge_into(desk_id, it, ref, files):
    p = files.get(desk_id)
    if not p:
        return
    t = p.read_text(errors="replace")
    line = f"\n- Also from {ref['source']} {ref.get('date', '')}: {ref['title']}"
    if it.get("evidence"):
        line += f' — "{it["evidence"].strip()[:200]}"'
    if line.strip() not in t:
        p.write_text(t.rstrip("\n") + "\n" + line + "\n", encoding="utf-8")


def close_task(desk_id, evidence, ref, files):
    p = files.get(desk_id)
    if not p:
        return False
    t = p.read_text(errors="replace")
    if re.search(r"^status:\s*done", t, re.M):
        return False
    t = re.sub(r"^status:.*$", "status: done", t, count=1, flags=re.M)
    t = t.replace("\nstatus: done\n", f"\nstatus: done\ncompleted: {dt.date.today()}\n", 1)
    t = t.rstrip("\n") + f'\n\n- Auto-closed by task_gate from {ref["source"]} "{ref["title"]}": {evidence[:240]}\n'
    p.write_text(t, encoding="utf-8")
    return True


RULES = """You maintain the task list of the owner of a small
GPU-compute brokerage. The Intake must contain ONLY things the owner himself must do. Be strict: a bloated
list is worse than a missed nice-to-have. Most meetings yield 0-4 real tasks.

Classify every candidate action you find in the source:
- "owner_task": the owner personally committed to it, or was directly asked and accepted, and it is concrete
  (a deliverable, a send, an intro, a call to set up, a decision with a deadline). Title starts with a verb.
- "waiting": a named other person committed to deliver something TO the owner (specs, a list, a
  contract, a review). owner = that person (+ company). the owner should chase it if it doesn't arrive.
- "drop": everything else — facts, context, opinions, market info, the other party's own internal
  to-dos that don't come to the owner, vague intentions ("explore", "think about") without a commitment,
  anything whose moment has already passed (a call "today at 20:45" in a past meeting), anything
  personal/private (travel, family, flats).
  Do NOT list dropped items, just omit them.

Merge: if a candidate is the same piece of work as one of the owner's OPEN TASKS below (even worded
differently), set "duplicate_of" to that task id instead of creating a new one. Two candidates in
this source that are the same work → output one.
Close: if the source clearly shows one of the OPEN TASKS is already done (sent, signed, intro made,
call held), add it to "closes" with a short quote as evidence. Only when it is unambiguous.

Due dates: only if stated or clearly implied ("by Friday", "before Monday's redline") — resolve to
YYYY-MM-DD relative to the source date. priority "high" only for money/signature/deadline-critical.
confidence: 0.9+ explicit commitment by the owner; 0.6-0.8 implied; below 0.6 don't bother.

Return ONLY JSON:
{"items":[{"kind":"owner_task|waiting","title":"<=90 chars, verb first, include the company/person",
  "owner":"Owner or the other person's name","company":"","due":"","priority":"normal|high",
  "category":"dealdesk (deals, suppliers, customers, contracts, intros) | admin (company, finance, legal-entity, tools) | other",
  "confidence":0.0,"evidence":"short verbatim quote from the source","duplicate_of":""}],
 "closes":[{"id":"T-...","evidence":"..."}]}"""


def build_prompt(ref, content, open_tasks, rejected):
    ot = "\n".join(f"{t['id']}: {t['title'][:120]}" for t in open_tasks[:200]) or "(none)"
    rj = "\n".join(f"- {r}" for r in rejected[-20:]) or "(none yet)"
    return (f"{RULES}\n\nTasks the owner previously REJECTED from the Intake (don't produce things like these):\n{rj}\n\n"
            f"OWNER'S OPEN TASKS:\n{ot}\n\n"
            f"SOURCE ({ref['source']}, {ref.get('date', '')}): {ref['title']}\n\n{content}")


def meeting_refs(st, since_days, backfill):
    files = sorted(p for p in MEETINGS_DIR.glob("*.md") if p.name != "README.md")
    cutoff = (dt.date.today() - dt.timedelta(days=since_days)).isoformat()
    out = []
    for p in files:
        if p.stem[:10] < cutoff:
            continue
        text = p.read_text(errors="replace")
        h = hashlib.sha1(text.encode()).hexdigest()[:16]
        if st["meetings"].get(p.stem) == h:
            continue
        fm = text.split("---", 2)[1] if text.startswith("---") else ""
        get = lambda k: (re.search(rf"^{k}:\s*\"?(.*?)\"?\s*$", fm, re.M) or [None, ""])[1]
        title = get("title") or p.stem
        body = text.split("---", 2)[-1]
        if BLOCK_RE.search(title + " " + get("attendees")):
            st["meetings"][p.stem] = h
            log(f"{p.stem}: skipped (BLOCK)")
            continue
        notes, _, transcript = body.partition("## Transcript")
        strip = lambda s: "\n".join(l for l in s.splitlines() if not BLOCK_RE.search(l))
        content = f"## Notes\n{strip(notes)[:12000]}\n\n## Transcript\n{strip(transcript)[:MAX_TRANSCRIPT]}"
        out.append(({"id": f"granola:{p.stem}", "source": "granola", "title": title,
                     "date": get("date") or p.stem[:10], "link": get("web_url"), "stem": p.stem,
                     "hash": h, "backfill": backfill}, content))
    return out


def conversation_refs(st, since_days):
    since = time.time() - since_days * 86400
    sub = {"gmail_after": st["gmail_after"] or int(since), "gmail_seen": st["gmail_seen"],
           "slack": st["slack"]}
    items = []
    try:
        items += cs.fetch_gmail(sub, since)
    except Exception as e:
        log("gmail fetch failed:", e)
    try:
        items += cs.fetch_slack(sub, since)
    except Exception as e:
        log("slack fetch failed:", e)
    st["gmail_after"], st["gmail_seen"], st["slack"] = sub["gmail_after"], sub["gmail_seen"], sub["slack"]
    out = []
    for it in items:
        blob = cs.render_item(it, 10 ** 6)
        if BLOCK_RE.search(blob):
            continue
        if CALENDAR_RE.match(it["title"] or ""):
            continue

        if it["source"] == "email" and all(cs.OWN_DOMAIN in p for p in it["participants"]):
            continue
        last = it["messages"][-1]["when"][:10] if it["messages"] else dt.date.today().isoformat()
        out.append(({"id": it["id"], "source": it["source"], "title": it["title"], "date": last,
                     "link": it["link"]}, cs.render_item(it, 12000)))
    return out


def outcomes(st, tasks, archived):
    by_id = {t["id"]: t for t in tasks}
    files = {}
    for p in TASKS_DIR.glob("*-gate-*.md"):
        t = p.read_text(errors="replace")[:2000]
        k = re.search(r"^gate_key:\s*(\S+)", t, re.M)
        d = re.search(r"^desk_id:\s*(\S+)", t, re.M)
        if k and d:
            files[k.group(1)] = d.group(1)
    rejected = []
    for key, c in st["created"].items():
        if key in files:
            c["desk_id"] = files[key]
        did = c.get("desk_id")
        if not did or c.get("outcome"):
            if c.get("outcome") == "rejected":
                rejected.append(c["title"])
            continue
        t = by_id.get(did)
        if t is None:
            rec = archived.get(did)
            c["outcome"] = "kept" if rec and rec.get("status") == "done" else "rejected"
        elif t.get("status") == "done" or (t.get("category") and not t.get("intake")):
            c["outcome"] = "kept"
        if c.get("outcome"):
            decision(event="outcome", key=key, title=c["title"], source=c["source"], outcome=c["outcome"])
            if c["outcome"] == "rejected":
                rejected.append(c["title"])
    return rejected + st.get("rejected_digest", [])


def add_pending(st, it, ref, reason):
    if any(similar(p["title"], it["title"]) > 0.8 for p in st["pending"]):
        return
    st["pending"].append({"n": f"P{st['next_p']}", "title": clean_title(it["title"]), "kind": it.get("kind"),
                          "item": it, "ref": {k: ref.get(k) for k in ("id", "source", "title", "date", "link", "stem")},
                          "reason": reason, "at": dt.date.today().isoformat()})
    st["next_p"] += 1


def process(st, ref, content, open_tasks, rejected, files, dry):
    res = cs.claude_json(build_prompt(ref, content, open_tasks, rejected), job="task_gate", ref=str(ref.get("id") or ""))
    if res is None:
        log(f"{ref['id']}: no model result, retry next run")
        return False
    open_ids = {t["id"] for t in open_tasks}
    shadow = ref["source"] in SHADOW or ref.get("backfill")
    live = 0
    for it in res.get("items") or []:
        if it.get("kind") not in ("owner_task", "waiting") or not it.get("title"):
            continue
        if BLOCK_RE.search(json.dumps(it)):
            decision(event="drop", reason="blocked", title=it["title"], ref=ref["id"])
            continue
        conf = float(it.get("confidence") or 0)
        dup = it.get("duplicate_of") if it.get("duplicate_of") in open_ids else ""
        if not dup:
            best = max(open_tasks, key=lambda t: similar(t["title"], it["title"]), default=None)
            if best and similar(best["title"], it["title"]) >= 0.75:
                dup = best["id"]
        if dup:
            decision(event="merge", title=it["title"], into=dup, ref=ref["id"])
            if not dry:
                merge_into(dup, it, ref, files)
            log(f"  = merge into {dup}: {it['title'][:70]}")
            continue
        if conf < 0.6:
            continue
        to_digest = shadow or (ref["source"] != "granola" and (conf < LIVE_CONF or live >= MAX_LIVE))
        if to_digest:
            why = "shadow" if shadow else ("low confidence" if conf < LIVE_CONF else "over per-source cap")
            add_pending(st, it, ref, why)
            decision(event="pending", reason=why, title=it["title"], kind=it.get("kind"), conf=conf, ref=ref["id"])
            log(f"  ? pending ({why}): {it['title'][:70]}")
            continue
        if dry:
            log(f"  + [dry] {it.get('kind')}: {it['title'][:80]}")
            continue
        key = write_task(it, ref)
        st["created"][key] = {"title": clean_title(it["title"]), "source": ref["source"],
                              "kind": it.get("kind"), "at": dt.date.today().isoformat()}
        open_tasks.append({"id": f"new:{key}", "title": it["title"]})
        decision(event="create", key=key, title=it["title"], kind=it.get("kind"), conf=conf, ref=ref["id"])
        log(f"  + {it.get('kind')}: {it['title'][:80]}")
        live += 1
    for c in res.get("closes") or []:
        if c.get("id") not in open_ids:
            continue
        title = next((t["title"] for t in open_tasks if t["id"] == c["id"]), "")
        if shadow:
            st["closed"].append({"id": c["id"], "title": title, "evidence": c.get("evidence", ""),
                                 "ref": ref["title"], "applied": False, "at": dt.date.today().isoformat()})
            continue
        if not dry and close_task(c["id"], c.get("evidence", ""), ref, files):
            st["closed"].append({"id": c["id"], "title": title, "evidence": c.get("evidence", ""),
                                 "ref": ref["title"], "applied": True, "at": dt.date.today().isoformat()})
            decision(event="close", id=c["id"], title=title, ref=ref["id"])
            log(f"  ✓ closed {c['id']}: {title[:70]}")
    return True


def cmd_run(a):
    st = load_state()
    tasks, archived = desk_tasks()
    rejected = outcomes(st, tasks, archived)
    open_tasks = [{"id": t["id"], "title": t.get("title", "")} for t in tasks
                  if t.get("status") != "done" and not t.get("archived")]
    files = brain_files_by_desk_id()
    refs = meeting_refs(st, a.since_days, a.backfill)
    if not a.no_conversations:
        refs += conversation_refs(st, min(a.since_days, 3))
    log(f"{len(refs)} new source item(s)")
    for ref, content in refs:
        log(f"{ref['source']}: {ref['title'][:80]}")
        ok = process(st, ref, content, open_tasks, rejected, files, a.dry_run)
        if ok and ref["source"] == "granola" and not a.dry_run:
            st["meetings"][ref["stem"]] = ref["hash"]
    cutoff = (dt.date.today() - dt.timedelta(days=PENDING_DAYS)).isoformat()
    st["pending"] = [p for p in st["pending"] if p["at"] >= cutoff]
    if not a.dry_run:
        save_state(st)


def cmd_add(a):
    tasks, _ = desk_tasks()
    open_tasks = [t for t in tasks if t.get("status") != "done" and not t.get("archived")]
    best = max(open_tasks, key=lambda t: similar(t["title"], a.title), default=None)
    if best and similar(best["title"], a.title) >= 0.75 and not a.force:
        files = brain_files_by_desk_id()
        merge_into(best["id"], {"evidence": a.note or a.title},
                   {"source": a.source, "title": "explicit capture", "date": dt.date.today().isoformat()}, files)
        print(f"TASK_DUPLICATE: already open as {best['id']} \"{best['title'][:90]}\" (use --force to add anyway)")
        return
    if BLOCK_RE.search(a.title + " " + (a.note or "")):
        print("TASK_REFUSED: blocked by block_pattern")
        return
    it = {"kind": "owner_task", "title": a.title, "due": a.due or "", "priority": a.priority,
          "evidence": a.note or "", "category": a.category}
    ref = {"id": f"{a.source}:{time.time():.0f}", "source": a.source, "title": a.ref or "explicit capture",
           "date": dt.date.today().isoformat()}
    key = write_task(it, ref)
    st = load_state()
    st["created"][key] = {"title": clean_title(a.title), "source": a.source, "kind": "owner_task",
                          "at": dt.date.today().isoformat()}
    save_state(st)
    decision(event="create", key=key, title=a.title, kind="owner_task", conf=1.0, ref=ref["id"])
    print(f"TASK_ADDED: \"{clean_title(a.title)}\"" + (f" due {a.due}" if a.due else "") + " → DealDesk Intake")


def cmd_approve(a, approve=True):
    st = load_state()
    want = {n.upper().lstrip("#").strip(",") for n in a.ids}
    if "ALL" in want:
        want = {p["n"] for p in st["pending"]}
    want = {n if n.startswith("P") else f"P{n}" for n in want if n}
    keep = []
    for p in st["pending"]:
        if p["n"] not in want:
            keep.append(p)
            continue
        if approve:
            key = write_task(p["item"], p["ref"])
            st["created"][key] = {"title": p["title"], "source": p["ref"]["source"],
                                  "kind": p.get("kind"), "at": dt.date.today().isoformat()}
            print(f"APPROVED {p['n']}: {p['title']}")
        else:
            print(f"REJECTED {p['n']}: {p['title']}")
            st.setdefault("rejected_digest", []).append(p["title"])
            st["rejected_digest"] = st["rejected_digest"][-50:]
        decision(event="approve" if approve else "reject", title=p["title"], ref=p["ref"]["id"])
    missing = want - {p["n"] for p in st["pending"]}
    if missing:
        print("not pending (expired or unknown): " + ", ".join(sorted(missing)))
    st["pending"] = keep
    save_state(st)


def digest_text(st):
    today = dt.date.today().isoformat()
    made = [c for c in st["created"].values() if c["at"] == today]
    closed = [c for c in st["closed"] if c["at"] == today]
    lines = [f"*Task intake — {today}*"]
    if made:
        lines.append(f"\nAdded today ({len(made)}):")
        lines += [f"• {'⏳ ' if c.get('kind') == 'waiting' else ''}{c['title'][:90]} _({c['source']})_" for c in made]
    if closed:
        lines.append("\nClosed from evidence:" if any(c["applied"] for c in closed) else "\nLooks done (not applied):")
        lines += [f"• {'✓' if c['applied'] else '?'} {c['title'][:80]} — _{c['ref'][:40]}_" for c in closed]
    if st["pending"]:
        lines.append(f"\nPossible tasks ({len(st['pending'])}) — reply `approve P1 P3`, `reject P2`, "
                     "or `approve all` / `reject all` (⏳ = waiting on someone):")
        groups = {}
        for p in st["pending"]:
            groups.setdefault((p["ref"]["source"], p["ref"]["title"]), []).append(p)
        for (src, title), ps in groups.items():
            lines.append(f"\n_{src}: {title[:60]}_")
            lines += [f"`{p['n']}` {'⏳ ' if p.get('kind') == 'waiting' else ''}{p['title'][:95]}" for p in ps]
    if dt.date.today().weekday() == 0:
        outs = [c for c in st["created"].values() if c.get("outcome")]
        if outs:
            kept = sum(c["outcome"] == "kept" for c in outs)
            lines.append(f"\nKeep rate so far: {kept}/{len(outs)} gate tasks kept.")
    return "\n".join(lines) if len(lines) > 1 else ""


def send_telegram(text):
    token = next((l.split("=", 1)[1].strip().strip("\"'") for l in TELEGRAM_ENV.read_text().splitlines()
                  if l.startswith("TELEGRAM_BOT_TOKEN=")), "") if TELEGRAM_ENV.exists() else ""
    if not token:
        print(text)
        return
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) > 3800:
            chunks.append(cur)
            cur = ""
        cur += line
    chunks.append(cur)
    for chunk in filter(str.strip, chunks):
        data = urllib.parse.urlencode({"chat_id": OWNER_DM, "text": chunk, "parse_mode": "Markdown",
                                       "disable_web_page_preview": "true"}).encode()
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage", data=data), timeout=20).read()
        except Exception:
            data = urllib.parse.urlencode({"chat_id": OWNER_DM, "text": chunk}).encode()
            urllib.request.urlopen(urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage", data=data), timeout=20).read()


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--since-days", type=int, default=2)
    r.add_argument("--backfill", action="store_true", help="results go to the digest, never live")
    r.add_argument("--no-conversations", action="store_true")
    ad = sub.add_parser("add")
    ad.add_argument("title")
    ad.add_argument("--due", default="")
    ad.add_argument("--priority", default="normal")
    ad.add_argument("--note", default="")
    ad.add_argument("--ref", default="")
    ad.add_argument("--source", default="telegram")
    ad.add_argument("--category", default="dealdesk", choices=("dealdesk", "admin", "other"))
    ad.add_argument("--force", action="store_true")
    for name in ("approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("ids", nargs="+")
    sub.add_parser("pending")
    d = sub.add_parser("digest")
    d.add_argument("--send", action="store_true")
    a = ap.parse_args()
    if a.cmd == "run":
        cmd_run(a)
    elif a.cmd == "add":
        cmd_add(a)
    elif a.cmd in ("approve", "reject"):
        cmd_approve(a, a.cmd == "approve")
    elif a.cmd == "pending":
        for p in load_state()["pending"]:
            print(f"{p['n']}  [{p.get('kind')}] {p['title']}  ({p['ref']['source']}: {p['ref']['title'][:50]}; {p['reason']})")
    elif a.cmd == "digest":
        txt = digest_text(load_state())
        if not txt:
            return
        send_telegram(txt) if a.send else print(txt)


if __name__ == "__main__":
    main()

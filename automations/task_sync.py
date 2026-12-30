#!/usr/bin/env python3
"""task_sync.py: Keeps desk tasks and markdown task files the same in both directions.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bos_config as C
try:
    DESK_URL, GATEWAY_URL = C.DESK_URL, C.PUBLIC_URL
except ImportError:
    DESK_URL, GATEWAY_URL = C.DESK_URL, C.PUBLIC_URL
import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
DESK = os.environ.get("TASK_SYNC_DESK", C.DESK_URL)
BRAIN = Path(os.environ.get("TASK_SYNC_BRAIN", C.NOTES))
TASKS_DIR = BRAIN / "tasks"
SNAPSHOT = Path(os.environ.get("TASK_SYNC_SNAPSHOT",
                               C.DATA / "state" / "task_sync.json"))
INDEX_CMD = C.HERE / "notify.sh"
MAX_DELETES = 15
FIELDS = ("title", "status", "due", "priority", "crucial")

MIRRORS = ("supply", "demand", "_supplySync", "_demandSync", "board_inbound", "newsletters")
BLOCK_BEGIN = "<!-- dealdesk:begin (managed by task_sync.py — edit in DealDesk) -->"
BLOCK_END = "<!-- dealdesk:end -->"

VERBOSE = False


def log(msg):
    print(f"{datetime.now().isoformat(timespec='seconds')} [task_sync] {msg}", flush=True)


def vlog(msg):
    if VERBOSE:
        log(msg)


def today():
    return datetime.now().strftime("%Y-%m-%d")


def clean_title(s):
    s = (s or "").strip().strip("*").strip().strip('"').strip("*").strip()
    return re.sub(r"\s+", " ", s)


def title_key(s):
    return re.sub(r"[^a-z0-9]", "", clean_title(s).lower())[:60]


def norm_status(s):
    s = (s or "open").strip().lower()
    return "done" if s in ("done", "completed", "closed", "resolved") else "open"


def norm_priority(s):
    s = (s or "").strip().lower()
    return s if s in ("low", "high", "urgent") else "normal"


def norm_bool(v):
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("true", "yes", "1")


def desk_view(t):
    return {"title": clean_title(t.get("title")), "status": norm_status(t.get("status")),
            "due": (t.get("due") or "").strip(), "priority": norm_priority(t.get("priority")),
            "crucial": bool(t.get("crucial"))}


FM_RE = re.compile(r"^---\s*\n(.*?)\n---[ \t]*\n?", re.S)


class BrainTask:
    def __init__(self, path, text=None):
        self.path = path
        self.name = path.name
        self.text = text if text is not None else path.read_text(encoding="utf-8", errors="replace")
        self.orig = self.text if text is None else ""
        m = FM_RE.match(self.text)
        self.front_lines = m.group(1).splitlines() if m else []
        self.body = self.text[m.end():] if m else self.text
        self.has_front = bool(m)

    def get(self, key):
        for ln in self.front_lines:
            k, sep, v = ln.partition(":")
            if sep and k.strip() == key and not ln.startswith((" ", "\t")):
                return v.strip().strip("'\"")
        return ""

    def set(self, key, value):
        idx = None
        for i, ln in enumerate(self.front_lines):
            k, sep, _ = ln.partition(":")
            if sep and k.strip() == key and not ln.startswith((" ", "\t")):
                idx = i
                break
        if value is None:
            if idx is not None:
                del self.front_lines[idx]
            return
        line = f"{key}: {value}"
        if idx is not None:
            self.front_lines[idx] = line
        else:

            ti = next((i for i, ln in enumerate(self.front_lines) if ln.startswith("tags:")),
                      len(self.front_lines))
            self.front_lines.insert(ti, line)

    def view(self):
        return {"title": clean_title(self.get("title") or self.name[:-3]),
                "status": norm_status(self.get("status")),
                "due": self.get("due"), "priority": norm_priority(self.get("priority")),
                "crucial": norm_bool(self.get("crucial"))}

    def apply(self, field, value):
        if field == "title":
            self.set("title", '"' + value.replace('"', "'") + '"')
        elif field == "status":
            cur = (self.get("status") or "open").lower()
            if value == "done":
                self.set("status", "done")
                if not self.get("completed"):
                    self.set("completed", today())
            elif norm_status(cur) == "done":
                self.set("status", "open")
                self.set("completed", None)
        elif field == "due":
            self.set("due", value or None)
        elif field == "priority":
            self.set("priority", value if value != "normal" else None)
        elif field == "crucial":
            self.set("crucial", "true" if value else None)

    def set_block(self, content):
        if not content and BLOCK_BEGIN not in self.body:
            return
        body = re.sub(r"\n*" + re.escape(BLOCK_BEGIN) + r".*?" + re.escape(BLOCK_END) + r"\n?",
                      "\n", self.body, flags=re.S)
        body = body.rstrip("\n") + "\n"
        if content:
            body += f"\n{BLOCK_BEGIN}\n{content.rstrip()}\n{BLOCK_END}\n"
        self.body = body

    def render(self):
        front = "\n".join(self.front_lines)
        return f"---\n{front}\n---\n{self.body if self.body.startswith(chr(10)) else chr(10) + self.body}"

    def dirty(self):
        return self.render() != self.orig

    def write(self):
        self.path.write_text(self.render(), encoding="utf-8")


def desk_block(t, body_plain):
    lines = []
    link = (t.get("link") or "").strip()
    if link:
        lines.append(f"**DealDesk link:** {link}")
    notes = (t.get("notes") or "").strip()
    if notes and not re.match(r"^source:\s*\S+$", notes) and \
            re.sub(r"\s+", " ", notes) not in body_plain:
        lines.append(f"**DealDesk notes:** {notes}")
    subs = [s for s in (t.get("subtasks") or []) if isinstance(s, dict) and s.get("title")]
    if subs:
        lines.append("**Subtasks:**")
        lines += [f"- [{'x' if s.get('done') else ' '}] {s['title']}" for s in subs]
    if lines:
        lines.append(f"\n*DealDesk task {t['id']} — {DESK_URL}/tasks*")
    return "\n".join(lines)


def slugify(s):
    words = re.findall(r"[a-z0-9]+", clean_title(s).lower())
    return "-".join(words[:8])[:60].strip("-") or "task"


def new_brain_file(t):
    created = (t.get("created") or today())[:10]
    base = f"{created}-dealdesk-{slugify(t.get('title'))}"
    path = TASKS_DIR / f"{base}.md"
    n = 2
    while path.exists():
        path = TASKS_DIR / f"{base}-{n}.md"
        n += 1
    v = desk_view(t)
    front = ['title: "' + v["title"].replace('"', "'") + '"', "type: task",
             f"status: {v['status']}", f"captured: {created}"]
    if v["status"] == "done":
        front.append(f"completed: {(t.get('done_at') or today())[:10]}")
    if v["due"]:
        front.append(f"due: {v['due']}")
    if v["priority"] != "normal":
        front.append(f"priority: {v['priority']}")
    if v["crucial"]:
        front.append("crucial: true")
    front += ["source: dealdesk", f"desk_id: {t['id']}", "tags: [task, dealdesk]"]
    body = f"\nCreated in DealDesk.\n\n**Action:** {v['title']}\n"
    return BrainTask(path, "---\n" + "\n".join(front) + "\n---\n" + body)


def desk_get():
    with urllib.request.urlopen(DESK + "/api/state", timeout=60) as r:
        return json.load(r)


def desk_post(state):
    body = {k: v for k, v in state.items() if k not in MIRRORS}
    body["_baseRev"] = state.get("_rev", 0)
    req = urllib.request.Request(DESK + "/api/state", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "X-Desk-Actor": "task_sync"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 409:
            return {"ok": False, "conflict": True}
        raise


def new_desk_task(bt, tid=None):
    v = bt.view()
    done = v["status"] == "done"

    extra = {k: bt.get(k) for k in ("category", "owner") if bt.get(k)}
    return {"id": tid or "T-" + secrets.token_hex(4).upper(), "title": v["title"][:300],
            "due": v["due"], "priority": v["priority"], "link": bt.get("desk_link"),
            "status": v["status"], "archived": False, "crucial": v["crucial"],
            "notes": bt.get("desk_notes"),

            "intake": bt.get("intake").lower() != "false",
            "created": (bt.get("captured") or today())[:10],
            "source": bt.get("source") or "brain", **extra,
            **({"done_at": (bt.get("completed") or today())[:10]} if done else {})}


def apply_desk(t, field, value):
    if field == "status":
        if value == "done" and t.get("status") != "done":
            t["status"] = "done"
            t["done_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        elif value == "open" and t.get("status") == "done":
            t["status"] = "open"
            t["done_at"] = ""
            t["archived"] = False
    else:
        t[field] = value


def brain_commit(msg):
    git = ["git", "-C", str(BRAIN)]
    subprocess.run(git + ["add", "-A", "--", "tasks"], capture_output=True, timeout=60)
    r = subprocess.run(git + ["commit", "-m", msg, "--", "tasks"],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0 and "nothing to commit" not in (r.stdout + r.stderr):
        log(f"git commit failed (files are written; next run retries): {r.stderr.strip()[:200]}")
        return
    try:
        subprocess.run([str(INDEX_CMD), "sync", "--repo", str(BRAIN)],
                       capture_output=True, timeout=300)
    except Exception as e:
        log(f"index sync failed: {e}")


def load_snapshot():
    try:
        return json.loads(SNAPSHOT.read_text())
    except (OSError, ValueError):
        return {"pairs": {}}


def run(dry):
    snap = load_snapshot()
    pairs = snap.get("pairs", {})
    bootstrap = not pairs

    files = {p.name: BrainTask(p) for p in sorted(TASKS_DIR.glob("*.md"))}
    files = {n: b for n, b in files.items() if b.has_front and b.get("type") in ("task", "")}

    for attempt in range(5):
        state = desk_get()
        tasks = state.get("tasks") or []
        by_id = {t["id"]: t for t in tasks if isinstance(t, dict) and t.get("id")}


        archived_ids = {a.get("recordId") for a in (state.get("archive") or [])
                        if isinstance(a, dict) and a.get("collection") == "tasks" and a.get("recordId")}
        desk_changed = False
        brain_changed = set()
        stats = {"desk_new": 0, "brain_new": 0, "to_desk": 0, "to_brain": 0,
                 "desk_del": 0, "brain_del": 0, "conflicts": 0}


        desk_present = len(by_id) + len(archived_ids & set(pairs))
        if pairs and (desk_present < len(pairs) * 0.5 or len(files) < len(pairs) * 0.5):
            log(f"ABORT: desk has {len(by_id)} tasks (+{len(archived_ids & set(pairs))} archived), "
                f"brain {len(files)} files, snapshot {len(pairs)} pairs — refusing to sync")
            return 2


        file_to_id = {fn: pid for pid, p in pairs.items() for fn in p.get("files", {})}
        groups = {}
        unpaired = []
        for fn, bt in files.items():
            did = bt.get("desk_id") or file_to_id.get(fn)
            if did:
                if bt.get("desk_id") != did:
                    bt.set("desk_id", did)
                groups.setdefault(did, []).append(bt)
            else:
                unpaired.append(bt)

        if bootstrap:
            keymap = {}
            for t in tasks:
                keymap.setdefault(title_key(t.get("title")), t["id"])
            still = []
            for bt in unpaired:
                did = keymap.get(title_key(bt.get("title") or bt.name[:-3]))
                if did:
                    bt.set("desk_id", did)
                    groups.setdefault(did, []).append(bt)
                else:
                    still.append(bt)
            unpaired = still


        for bt in unpaired:
            t = new_desk_task(bt)
            bt.set("desk_id", t["id"])
            tasks.insert(0, t)
            by_id[t["id"]] = t
            groups[t["id"]] = [bt]
            desk_changed = True
            stats["desk_new"] += 1
            vlog(f"brain→desk new: {t['title'][:60]}")

        new_pairs = {}
        deletes = []
        removed = set()


        for did in list(dict.fromkeys(list(by_id) + list(groups) + list(pairs))):
            t = by_id.get(did)
            bts = groups.get(did, [])
            prev = pairs.get(did)

            if t is None and not bts:
                continue
            if t is None and did in archived_ids:


                for b in bts:
                    if not dry:
                        b.path.unlink(missing_ok=True)
                    removed.add(b.name)
                    brain_changed.add(b.name)
                if bts:
                    stats["brain_del"] += 1
                    log(f"desk task archived → removed brain file(s) {[b.name for b in bts]}")
                continue
            if t is None:
                base_f = (prev or {}).get("files", {})
                brain_same = prev and all(base_f.get(b.name) == b.view() for b in bts)
                if prev and brain_same:
                    deletes.append(("brain", did, bts))
                    continue


                t = new_desk_task(bts[0], tid=did)
                tasks.insert(0, t)
                by_id[did] = t
                desk_changed = True
                stats["desk_new"] += 1
            elif not bts:
                if prev and prev.get("desk") == desk_view(t):
                    deletes.append(("desk", did, t))
                    continue
                bts = [new_brain_file(t)]
                files[bts[0].name] = bts[0]
                brain_changed.add(bts[0].name)
                stats["brain_new"] += 1
                vlog(f"desk→brain new: {t['title'][:60]}")

            dv = desk_view(t)
            base_d = (prev or {}).get("desk", dv)
            base_f = (prev or {}).get("files", {})

            if prev is None:

                if dv["status"] == "done" or any(b.view()["status"] == "done" for b in bts):
                    if dv["status"] != "done":
                        apply_desk(t, "status", "done"); desk_changed = True
                        stats["to_desk"] += 1
                    for b in bts:
                        b.apply("status", "done")
                blank = {"due": "", "priority": "normal", "crucial": False}
                for f, empty in blank.items():
                    for b in bts:
                        bv = b.view()[f]
                        if dv[f] != empty and bv == empty:
                            b.apply(f, dv[f])
                        elif bv != empty and dv[f] == empty:
                            apply_desk(t, f, bv); desk_changed = True
                            dv = desk_view(t)
            else:
                for f in FIELDS:
                    d_now = dv[f]
                    d_chg = d_now != base_d.get(f)
                    changed = [b for b in bts if b.view()[f] != base_f.get(b.name, b.view())[f]]
                    if changed:
                        changed.sort(key=lambda b: b.path.stat().st_mtime, reverse=True)
                        b_now = changed[0].view()[f]
                    if d_chg and changed:
                        if (title_key(d_now) if f == "title" else d_now) == \
                                (title_key(b_now) if f == "title" else b_now):
                            win = d_now
                        else:
                            stats["conflicts"] += 1
                            win = "done" if f == "status" and "done" in (d_now, b_now) else d_now
                            log(f"conflict {did}.{f}: desk={d_now!r} brain={b_now!r} → {win!r}")
                        if win != d_now:
                            apply_desk(t, f, win); desk_changed = True
                        for b in bts:
                            b.apply(f, win)
                    elif d_chg:
                        for b in bts:
                            b.apply(f, d_now)
                        stats["to_brain"] += 1
                        vlog(f"desk→brain {did}.{f} = {d_now!r}")
                    elif changed:
                        apply_desk(t, f, b_now)
                        _ev = re.findall(r"^- Auto-closed by task_gate .*$", changed[0].body or "", flags=re.M)
                        t["_why"] = {"why": (_ev[-1][2:] if f == "status" and b_now == "done" and _ev
                                             else f"{f} changed in the brain task file {changed[0].name}."),
                                     "by": "task_gate" if (_ev and f == "status") else "task_sync (brain file edit)"}
                        for b in bts:
                            if b is not changed[0]:
                                b.apply(f, b_now)
                        desk_changed = True
                        stats["to_desk"] += 1
                        vlog(f"brain→desk {did}.{f} = {b_now!r}")


            for b in bts:
                own = re.sub(re.escape(BLOCK_BEGIN) + r".*?" + re.escape(BLOCK_END), "",
                             b.body, flags=re.S)
                plain = re.sub(r"\[\[([^\]]+)\]\]", r"\1", re.sub(r"\s+", " ", own))
                b.set_block(desk_block(t, plain))
                if b.dirty():
                    brain_changed.add(b.name)

            new_pairs[did] = {"desk": desk_view(t),
                              "files": {b.name: b.view() for b in bts}}


        held = set()
        if len(deletes) > MAX_DELETES:


            held = {d[1] for d in deletes}
            for did in held:
                new_pairs[did] = pairs[did]
            held_msg = (f"HELD: {len(deletes)} deletions exceed MAX_DELETES={MAX_DELETES}, not applied "
                        f"(everything else synced). After a deliberate bulk delete run: task_sync.py "
                        f"--max-deletes {len(deletes) + 5}. First ids: " + ", ".join(d[1] for d in deletes[:10]))
            deletes = []
        for side, did, obj in deletes:
            if side == "desk":
                tasks.remove(obj)
                desk_changed = True
                stats["desk_del"] += 1
                log(f"brain file deleted → removing desk task {did}: {obj.get('title', '')[:60]}")
            else:
                for b in obj:
                    if not dry:
                        b.path.unlink()
                    removed.add(b.name)
                    brain_changed.add(b.name)
                stats["brain_del"] += 1
                log(f"desk task deleted → removing brain file(s) {[b.name for b in obj]}")

        if dry:
            dirty = [n for n, b in files.items() if b.dirty()]
            log(f"DRY RUN: {stats} | brain files to write: {len(dirty)} | desk save: {desk_changed}"
                + (f" | {len(held)} deletions HELD" if held else ""))
            for n in dirty[:15]:
                vlog(f"  would write {n}")
            return 0


        wrote = 0
        for n, b in files.items():
            if n not in removed and b.dirty():
                b.write()
                b.orig = b.render()
                wrote += 1
        if wrote or brain_changed:
            brain_commit(f"tasks: DealDesk sync ({wrote} files; {stats})")


        if desk_changed:
            state["tasks"] = tasks
            res = desk_post(state)
            if res.get("conflict"):
                log(f"desk rev moved (409), retrying ({attempt + 1}/5)")
                time.sleep(1 + attempt)
                files = {p.name: BrainTask(p) for p in sorted(TASKS_DIR.glob("*.md"))}
                files = {n: b for n, b in files.items()
                         if b.has_front and b.get("type") in ("task", "")}
                continue
            if not res.get("ok"):
                log(f"desk save failed: {res}")
                return 1


        for did in list(new_pairs):
            if did in held:
                continue
            fl = {n: v for n, v in new_pairs[did]["files"].items() if (TASKS_DIR / n).exists()}
            if fl:
                new_pairs[did]["files"] = fl
            else:
                del new_pairs[did]
        SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        tmp = SNAPSHOT.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pairs": new_pairs,
                                   "synced_at": datetime.now(timezone.utc).isoformat()},
                                  ensure_ascii=False, indent=0))
        tmp.replace(SNAPSHOT)
        if any(stats.values()) or wrote:
            log(f"synced: {stats} | brain files written: {wrote} | pairs: {len(new_pairs)}")
        else:
            vlog(f"no changes ({len(new_pairs)} pairs)")
        if held:
            log(held_msg)
            return 3
        return 0
    log("gave up after 5 desk conflicts")
    return 1


def main():
    global VERBOSE, MAX_DELETES
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--max-deletes", type=int, default=None,
                    help="one-off override of MAX_DELETES after a deliberate bulk delete")
    a = ap.parse_args()
    VERBOSE = a.verbose
    if a.max_deletes is not None:
        MAX_DELETES = a.max_deletes
    if not TASKS_DIR.is_dir():
        log(f"ABORT: {TASKS_DIR} missing")
        return 2
    return run(a.dry_run)


if __name__ == "__main__":
    sys.exit(main())

"""felix_page.py: the server side of the Felix page.

The page shows every message Felix wants to send, next to the order and the last Slack messages.
A click runs the same command you would type (felix.py approve | edit | reject), so every check runs too:
Felix re-reads the channel first, and an edited text is checked like his own.

  GET  /api/felix          the snapshot automations/felix_inbox.py wrote
  POST /api/felix/decide   {ref: "F12", action: approve|edit|reject, text, why}
  POST /api/felix/job      {ref: "J3.1", action: approve|edit|reject|done|retry, text}
  POST /api/felix/mute     {channel, unmute}
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

AUTO = Path(__file__).resolve().parent.parent / "automations"
DATA = Path(os.environ.get("BOS_DATA", Path.home() / "brokerage-os-data"))
DIR = DATA / "felix"
INBOX = DIR / "inbox.json"
LOCK = "/tmp/bos-felix.lock"


def on() -> bool:
    return INBOX.exists()


def _jobs():
    if not (DIR / "jobs.json").exists():
        return []
    try:
        sys.path.insert(0, str(AUTO))
        import felix_jobs
        return felix_jobs.snapshot()
    except Exception as e:
        return [{"ref": "", "open": True, "late": True, "status": "error", "summary": f"jobs could not be read: {e}"[:300]}]


def inbox():
    try:
        d = json.loads(INBOX.read_text())
    except (OSError, ValueError):
        return {"ok": False, "error": "no Felix snapshot yet", "items": [], "needs": [], "running": [], "jobs": []}
    try:                                    # answered since the snapshot: leave it out
        live = {f"F{p['n']}" for p in json.loads((DIR / "state.json").read_text()).get("pending") or []}
        d["items"] = [i for i in d.get("items") or [] if i.get("ref") in live]
    except (OSError, ValueError, KeyError):
        pass
    out = {}
    try:
        for ln in (DIR / "log.jsonl").read_text().splitlines()[-2000:]:
            if '"queued_decision"' in ln:
                r = json.loads(ln)
                out[r["ref"]] = {"action": r.get("action"), "out": r.get("out") or "", "ts": r.get("ts")}
    except (OSError, ValueError, KeyError):
        pass
    d.update(queued_outcomes=out, jobs=d.get("jobs") or _jobs(), ok=True)
    return d


def _run(script, args, wait=None, timeout=150):
    cmd = [sys.executable, str(AUTO / script)] + args
    if wait:
        cmd = ["flock", "-w", str(wait), "-E", "75", LOCK] + cmd
    try:
        p = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, f"no answer in time ({type(e).__name__})"
    lines = [re.sub(r"^FELIX(_JOB)?: ", "", x) for x in (p.stdout or "").splitlines() if x.startswith("FELIX")]
    return p.returncode, lines[-1] if lines else (p.stderr or "").strip()[-300:]


def decide(b):
    ref, action = str(b.get("ref") or "").upper(), str(b.get("action") or "")
    text, why = str(b.get("text") or "").strip(), str(b.get("why") or "").strip()
    if not re.fullmatch(r"F\d{1,6}", ref) or action not in ("approve", "edit", "reject") or (action == "edit" and not text):
        return 400, {"ok": False, "error": "need ref F<n>, an action and, for edit, the new text"}
    args = [action, ref] + ([text] if action == "edit" else []) + (["--why", why] if action == "reject" and why else [])
    code, msg = _run("felix.py", args, wait=20)
    if code == 75:                          # Felix is in the middle of a run: leave the answer for him
        DIR.mkdir(parents=True, exist_ok=True)
        with open(DIR / "decisions.jsonl", "a") as f:
            f.write(json.dumps({"ref": ref, "action": action, "text": text, "why": why,
                                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")
        return 200, {"ok": True, "done": False, "queued": True, "message": f"{ref}: queued, it goes out within a few minutes"}
    if code or not msg:
        return 500, {"ok": False, "error": msg or "felix failed"}
    done = not (msg.startswith("no such") or "not sent" in msg or "keep trying" in msg)
    return 200, {"ok": True, "done": done, "message": msg}


def job(b):
    ref, action, text = str(b.get("ref") or ""), str(b.get("action") or ""), str(b.get("text") or "").strip()
    if not re.fullmatch(r"J\d{1,6}(\.\d{1,2})?", ref) or action not in ("approve", "edit", "reject", "done", "retry") \
            or (action == "edit" and not text):
        return 400, {"ok": False, "error": "need ref J<n>.<k> and an action"}
    code, msg = _run("felix_jobs.py", [action, "--", ref] + ([text] if action == "edit" else []), timeout=100)
    return 200, {"ok": code == 0, "message": msg, "jobs": _jobs()}


def mute(b):
    ch, undo = str(b.get("channel") or "").strip(), bool(b.get("unmute"))
    if not re.fullmatch(r"#?[\w.-]{1,80}", ch):
        return 400, {"ok": False, "error": "need a channel name"}
    code, msg = _run("felix.py", ["unmute", ch] if undo else ["mute", ch, "--why", "from the Felix page"], wait=75)
    if code == 0:
        _run("felix_inbox.py", ["build"])
    return (200 if code == 0 else 500), {"ok": code == 0, "message": msg, "error": "" if code == 0 else msg}


POST = {"/api/felix/decide": decide, "/api/felix/job": job, "/api/felix/mute": mute}

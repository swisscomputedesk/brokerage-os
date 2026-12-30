#!/usr/bin/env python3
"""job_health.py: Alerts when a job stops succeeding. Judges by the last success, never by a running process or a fresh log.
"""
import imaplib
import bos_config as C
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path.home()
STATE_DIR = C.DATA / "state"
JOBS = STATE_DIR / "jobs"
HEALTH = STATE_DIR / "job_health.json"
FALLBACK_LOG = C.DATA / "logs" / "cred_fallback.log"
UNIT_DIR = HOME / ".config" / "systemd" / "user"
TG_ENV, TG_CHAT = C.SECRETS / "telegram.env", C.TELEGRAM_CHAT
SLACK_TOKENS, SLACK_CHANNEL = C.SECRETS / "slack_tokens.json", C.channel("admin")
CANARY_EVERY = 1800
REALERT_EVERY = 24 * 3600
IGNORE_UNITS = set()


def check(name, ok, detail=""):
    return {"name": name, "ok": bool(ok), "detail": detail}


def when(ts):
    return time.strftime("%d %b %H:%M", time.localtime(ts))


def ago(sec):
    return f"{int(sec // 60)} min" if sec < 7200 else f"{sec / 3600:.0f} h" if sec < 172800 else f"{sec / 86400:.0f} d"


def last_error(log):
    try:
        with open(log, errors="replace") as f:
            f.seek(max(0, os.path.getsize(log) - 30000))
            lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
    except (OSError, TypeError):
        return ""
    for ln in reversed(lines):
        if re.match(r"^[\w.]+(Error|Exception|Exit)\b", ln) or re.search(r"\b(ERROR|FATAL|Traceback)\b", ln):
            return ln[:180]

    lines = [ln for ln in lines if not re.search(r"\b\w*Warning\b|warnings\.warn\(", ln)]
    return lines[-1][:180] if lines else ""


def cron_jobs():
    out = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    return set(re.findall(r"jobrun(?:\.py)? ([\w.-]+)", "\n".join(
        ln for ln in out.splitlines() if not ln.lstrip().startswith("#"))))


def judge(name, st, now):
    runs = st.get("runs", [])
    if not runs:
        return None
    starts = [r[0] for r in runs]
    gaps = [b - a for a, b in zip(starts, starts[1:]) if b - a > 30]
    cadence = statistics.median(gaps[-10:]) if len(gaps) >= 2 else None
    last_ok, fails = st.get("last_ok"), st.get("fails", 0)
    err = last_error(st.get("log"))
    why = lambda: (f" — {err}" if err else "") + (
        f" (exit {st.get('last_rc')})" if st.get("last_rc") is not None else "")
    if cadence and now - starts[-1] > cadence * 1.5 + 1800:
        return f"{name}: has not run for {ago(now - starts[-1])} (normally every {ago(cadence)}; last run {when(starts[-1])})"
    since = f"no success for {ago(now - last_ok)} (last OK {when(last_ok)})" if last_ok else "never succeeded"
    recent = [r[2] for r in runs if r[0] > (last_ok or 0)]
    n_fail, n_skip = sum(1 for rc in recent if rc not in (0, 75)), recent.count(75)
    capped = "+" if len(runs) >= 40 and starts[0] > (last_ok or 0) else ""
    count = f"{n_fail}{capped if n_fail else ''} failed, {n_skip}{capped if n_skip else ''} skipped (lock busy) of the last {len(runs)} runs"
    first_bad = st.get("fail_since") or next((r[0] for r in runs if r[0] > (last_ok or 0) and r[2] not in (0, 75)), None)
    fsince = f"failing since {'before ' if capped and not st.get('fail_since') else ''}{when(first_bad)}, " \
        if first_bad and fails else ""

    if fails and runs[-1][2] == 78:
        return f"{name}: CREDENTIALS/CONFIG BROKEN (exit 78), {fsince}{since}, {count}" + (f" — {err}" if err else "")

    if cadence and now - (last_ok or starts[0]) > max(3 * cadence, 1800) and recent:
        return f"{name}: {fsince}{since} ({count}){why()}"
    if fails and (cadence is None or cadence >= 6 * 3600):
        return f"{name}: last run failed, {fsince}{since} ({count}){why()}"
    if fails >= 2 and cadence and cadence >= 3600:
        return f"{name}: last {fails} runs failed, {fsince}{since}{why()}"


    ran = [r[2] for r in runs if r[2] != 75]
    n_bad = sum(1 for rc in ran if rc != 0)
    if len(ran) >= 20 and n_bad > len(ran) / 2:
        return f"{name}: unstable, {n_bad} of the last {len(ran)} runs failed (last OK {when(last_ok)}){why()}"
    return None


def jobs():
    now, live, bad, n = time.time(), cron_jobs(), [], 0
    for name in sorted(live):
        try:
            st = json.loads((JOBS / f"{name}.json").read_text())
        except (OSError, ValueError):
            continue
        n += 1
        msg = judge(name, st, now)
        if msg:
            bad.append(msg)
    return [check(f"job:{m.split(':')[0]}", False, m) for m in bad] + [
        check("jobs", True, f"{n}/{len(live)} cron jobs reporting, {len(bad)} failing")]


def units():
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus")
    out = subprocess.run(["systemctl", "--user", "list-units", "--all", "--no-legend", "--plain", "--type=service"],
                         capture_output=True, text=True, env=env).stdout
    ours = {p.name for p in UNIT_DIR.glob("*.service")}
    res = []
    for ln in out.splitlines():
        f = ln.split()
        if len(f) < 4:
            continue
        unit, active, sub = f[0], f[2], f[3]
        base = re.sub(r"@.+\.service$", "@.service", unit)
        if (unit in ours or base in ours) and unit not in IGNORE_UNITS and (active == "failed" or sub == "auto-restart"):
            tail = subprocess.run(["journalctl", "--user", "-u", unit, "-n", "15", "--no-pager", "-o", "cat"],
                                  capture_output=True, text=True, env=env).stdout.splitlines()

            own = [t for t in tail if t.strip() and not t.startswith((unit + ":", "Failed to start", "Starting ",
                                                                       "Finished ", "Stopped ", "Started "))]
            err = own[-1] if own else (tail[-1] if tail else "")
            res.append(check(f"unit:{unit}", False, f"{unit} {active}/{sub} — {err.strip()[:160]}"))
    return res + [check("units", True, f"{len(ours)} custom units, {len(res)} failed")]


def _http(url, data=None, headers=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _envfile(p, key):
    for ln in Path(p).read_text().splitlines():
        if ln.startswith(key + "="):
            return ln.split("=", 1)[1].strip().strip("'\"")
    raise KeyError(f"{key} not in {p}")


def _kv(p):
    return dict(ln.strip().split("=", 1) for ln in open(p) if "=" in ln)


def canary():
    """Ask each account for something harmless, so an expired sign-in is noticed before a job needs it."""
    def google():
        import google_client as gc
        gc.gmail().users().getProfile(userId="me").execute()
        gc.drive().about().get(fields="user").execute()

    def slack():
        t = json.loads(SLACK_TOKENS.read_text())["bot"]
        r = _http("https://slack.com/api/auth.test", data=b"", headers={"Authorization": f"Bearer {t}"})
        if not r.get("ok"):
            raise RuntimeError(f"bot token: {r.get('error')}")

    res = []
    for label, fn in (("google", google), ("slack", slack)):
        try:
            fn()
            res.append(check(f"cred:{label}", True, f"{label} OK"))
        except Exception as e:
            res.append(check(f"cred:{label}", False, f"{label}: {type(e).__name__}: {str(e)[:160]}"))
    return res


def fallbacks(mem):
    if not FALLBACK_LOG.exists():
        return []
    size, off = FALLBACK_LOG.stat().st_size, mem.get("fallback_off", 0)
    if size < off:
        off = 0
    with FALLBACK_LOG.open(errors="replace") as f:
        f.seek(off)
        new = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
    mem["fallback_off"] = size
    if not new:
        return []
    return [{"event": True, "text": f":warning: Google credential fallback used {len(new)}x (jobs still up, "
                                    f"but one credential is dead — fix it):\n" + "\n".join(new[-5:])}]


def telegram_send(text):
    tok = _envfile(TG_ENV, "TELEGRAM_BOT_TOKEN")
    data = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": text[:4000], "disable_web_page_preview": "true"})
    return bool(_http(f"https://api.telegram.org/bot{tok}/sendMessage", data=data.encode()).get("ok"))


def slack_send(text):
    toks = json.loads(SLACK_TOKENS.read_text())
    t = toks["bot"]
    r = _http("https://slack.com/api/chat.postMessage",
              data=json.dumps({"channel": SLACK_CHANNEL, "text": text, "unfurl_links": False}).encode(),
              headers={"Authorization": f"Bearer {t}", "Content-Type": "application/json; charset=utf-8"})
    return bool(r.get("ok"))


def send(text):
    ok = False
    for fn in (telegram_send, slack_send):
        try:
            ok = fn(text) or ok
        except Exception as e:
            print(f"{fn.__name__} failed: {e}", file=sys.stderr)
    return ok


def gather(mem, with_canary):
    res = []
    for fn in (jobs, units):
        try:
            res += fn()
        except Exception as e:
            res.append(check(fn.__name__, False, f"check crashed: {type(e).__name__}: {e}"))
    if with_canary:
        try:
            res += canary()
        except Exception as e:
            res.append(check("creds", False, f"canary crashed: {type(e).__name__}: {e}"))
    return res


def run():
    mem = json.loads(HEALTH.read_text()) if HEALTH.exists() else {}
    told, now = mem.setdefault("told", {}), time.time()
    due = now - mem.get("canary_at", 0) >= CANARY_EVERY
    res = gather(mem, due)
    if due:
        mem["canary_at"] = now
    names = {r["name"] for r in res}
    for k, v in list(told.items()):
        if isinstance(v, str):
            told[k] = {"norm": v, "at": 0, "since": now}
    for r in res:
        key, norm = r["name"], re.sub(r"\d+", "#", r["detail"])
        prev = told.get(key)
        if not r["ok"] and (prev is None or prev["norm"] != norm):
            since = prev["since"] if prev else now
            if send(f"🚨 Box health — {r['detail']}"):
                told[key] = {"norm": norm, "at": now, "since": since}
        elif not r["ok"] and now - prev["at"] >= REALERT_EVERY:
            if send(f"🚨 Box health — STILL FAILING (first alerted {when(prev['since'])}; repeats every 24 h "
                    f"until fixed): {r['detail']}"):
                prev["at"] = now
        elif r["ok"] and key in told:
            if send(f"✅ Box health — OK again: {r['detail']}"):
                told.pop(key)

    for key in [k for k in told if k not in names and (k.startswith(("job:", "unit:")) or due)]:
        if send(f"✅ Box health — OK again: {key.split(':', 1)[1]}"):
            told.pop(key)
    pend = mem.setdefault("pending_events", []) + [e["text"] for e in fallbacks(mem)]
    mem["pending_events"] = [t for t in pend if not send(t)]
    mem["last_run"], mem["last"] = now, res
    tmp = HEALTH.with_suffix(".tmp")
    tmp.write_text(json.dumps(mem))
    tmp.replace(HEALTH)
    board(res)


def board(res):
    for r in sorted(res, key=lambda r: r["ok"]):
        print(f"{'OK  ' if r['ok'] else 'FAIL'}  {r['detail']}")


if __name__ == "__main__":
    cmd = (sys.argv[1:] or ["doctor"])[0]
    if cmd == "run":
        run()
    elif cmd == "creds":
        board(canary())
    elif cmd == "doctor":
        board(gather({}, True))
    else:
        raise SystemExit(__doc__)

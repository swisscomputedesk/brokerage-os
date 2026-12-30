#!/usr/bin/env python3
"""dealdesk_replies.py: Reads `approve S3`, `reject S5 because ...` in the Slack channel and acts on it.
"""
import datetime as dt
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path.home()
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bos_config as C
CHANNEL = C.channel("dealdesk")
OWNER = C.OWNER_SLACK
STATE = C.DATA / "state" / "dealdesk_replies.json"
LOG = C.DATA / "logs" / "dealdesk_replies.log"
CMD_RE = re.compile(r"^(approve|reject)\b(.*)$", re.I | re.S)


def log(msg):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(f"[dealdesk_replies] {dt.datetime.now():%Y-%m-%d %H:%M} {msg}\n")


def slack(method, **params):
    tok = json.loads((C.SECRETS / "slack_tokens.json").read_text())["bot"]
    req = urllib.request.Request(f"https://slack.com/api/{method}", data=urllib.parse.urlencode(params).encode(),
                                 headers={"Authorization": f"Bearer {tok}"})
    from slack_http import urlopen as slack_urlopen
    r = json.loads(slack_urlopen(req, timeout=30).read())
    if not r.get("ok"):
        raise RuntimeError(f"Slack {method}: {r.get('error')}")
    return r


def sweep(*args):
    r = subprocess.run([sys.executable, str(HERE / "desk_sweep.py"), *args], capture_output=True, text=True, timeout=300)
    return (r.stdout.strip() or r.stderr.strip()[-400:] or "no output")


def answer(text):
    t = re.sub(r"[*_`]", "", text).strip()
    if re.fullmatch(r"pending\W*", t, re.I):
        return sweep("pending")[:3500] or "Nothing pending."
    m = CMD_RE.match(t)
    if not m:
        return None
    cmd, rest = m.group(1).lower(), m.group(2)
    ids = [x.upper() for x in re.findall(r"\b[sS]\d+\b", rest)]
    if not ids:
        return "Which item? Use `approve S3 S4` or `reject S5 because <reason>`."
    tail = re.sub(r"\b[sS]\d+\b", "", rest).strip(" ,.:;")
    if cmd == "approve":
        side = re.search(r"\b(bid|offer)\b", tail, re.I)
        return sweep("approve", *ids, *(["--side", side.group(1).lower()] if side else []))
    why = re.sub(r"^(because|as|since|:)\s*", "", tail, flags=re.I).strip()
    return sweep("reject", *ids, *(["--why", why] if why else []))


def watch():
    try:
        st = json.loads(STATE.read_text())
    except Exception:
        st = {"seen": f"{dt.datetime.now().timestamp():.6f}"}
    seen = float(st["seen"])
    newest = seen
    top = slack("conversations.history", channel=CHANNEL, oldest=str(int(seen) - 4 * 86400), limit=200).get("messages", [])
    msgs = []
    for m in top:
        if float(m["ts"]) > seen:
            msgs.append((m, m["ts"]))
        if m.get("reply_count") and float(m.get("latest_reply") or 0) > seen:
            for r in slack("conversations.replies", channel=CHANNEL, ts=m["ts"], oldest=f"{seen:.6f}", limit=200).get("messages", [])[1:]:
                if float(r["ts"]) > seen:
                    msgs.append((r, m["ts"]))
    for m, thread in sorted(msgs, key=lambda x: float(x[0]["ts"])):
        newest = max(newest, float(m["ts"]))
        if m.get("user") != OWNER or m.get("bot_id"):
            continue
        out = answer(m.get("text", ""))
        st["seen"] = f"{newest:.6f}"
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(st))
        if out is None:
            continue
        slack("chat.postMessage", channel=CHANNEL, thread_ts=thread, text=out[:3800], unfurl_links="false")
        log(f"{m.get('text', '')[:80]!r} -> {out.splitlines()[0][:140]}")
    st["seen"] = f"{newest:.6f}"
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st))
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["watch"]:
        sys.exit(watch())
    sys.exit(__doc__)

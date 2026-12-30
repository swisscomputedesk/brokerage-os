#!/usr/bin/env python3
"""felix_live.py: Slack Socket Mode listener that wakes felix_jobs.py the moment somebody mentions Felix.
"""
import fcntl
import bos_config as C
import getpass
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

HOME = Path.home()
DIR = C.DATA / "felix"
EVENTS, EVENTS_LOCK = DIR / "events.jsonl", DIR / "events.lock"
HINTS, HEALTH = DIR / "edit_hints.jsonl", DIR / "live.json"
TOKENS, SOCKET = C.SECRETS / "slack_tokens.json", C.SECRETS / "socket_token.json"
JOBS = Path(__file__).resolve().parent / "felix_jobs.py"
OWNER = C.OWNER_SLACK
CALLBACK = "send_to_felix"
_wake = threading.Event()


def token():
    try:
        return json.loads(SOCKET.read_text())["app"]
    except (OSError, ValueError, KeyError):
        return ""


def health(**kw):
    DIR.mkdir(parents=True, exist_ok=True)
    HEALTH.write_text(json.dumps({"at": time.time(), **kw}))


def put(**e):
    with open(EVENTS_LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        with EVENTS.open("a") as f:
            f.write(json.dumps({"at": time.time(), **e}, ensure_ascii=False) + "\n")
    _wake.set()


def worker():
    while True:
        _wake.wait()
        _wake.clear()
        for _ in range(40):
            r = subprocess.run(["/usr/bin/python3", str(JOBS), "tick"], text=True, capture_output=True)
            if r.stdout.strip() or r.stderr.strip():
                print((r.stdout + r.stderr).strip(), flush=True)
            if r.returncode != 75:
                break
            time.sleep(5)


def modal(p):
    m = p["message"]
    return {"type": "modal", "callback_id": CALLBACK, "title": {"type": "plain_text", "text": "Send to Felix"},
            "submit": {"type": "plain_text", "text": "Send"}, "close": {"type": "plain_text", "text": "Cancel"},
            "private_metadata": json.dumps({"cid": p["channel"]["id"], "channel": p["channel"].get("name", ""), "ts": m["ts"],
                                            "thread": m.get("thread_ts", ""), "target_text": (m.get("text") or "")[:1800]}),
            "blocks": [{"type": "input", "block_id": "what", "optional": True,
                        "label": {"type": "plain_text", "text": "What should Felix do?"},
                        "hint": {"type": "plain_text", "text": "Leave empty and he works it out. Only you see this."},
                        "element": {"type": "plain_text_input", "action_id": "text", "multiline": True}}]}


def handle(kind, p, web, me):
    if kind == "interactive":
        if (p.get("user") or {}).get("id") != OWNER or p.get("callback_id", (p.get("view") or {}).get("callback_id")) != CALLBACK:
            return
        if p["type"] == "message_action":
            web.views_open(trigger_id=p["trigger_id"], view=modal(p))
        elif p["type"] == "view_submission":
            v = p["view"]
            put(type="shortcut", id=v["id"], user=OWNER, text=(v["state"]["values"]["what"]["text"].get("value") or "").strip(),
                **json.loads(v["private_metadata"]))
        return
    e = p.get("event") or {}
    t = e.get("type")
    if t == "app_mention" and e.get("user") and not e.get("bot_id") and not e.get("edited"):
        put(type="mention", cid=e["channel"], ts=e["ts"], thread=e.get("thread_ts") or "", user=e["user"], text=e.get("text") or "")
    elif t == "member_joined_channel" and e.get("user") == me:
        put(type="member", cid=e.get("channel"))
    elif t == "message" and e.get("subtype") == "message_changed":
        m, old = e.get("message") or {}, e.get("previous_message") or {}
        if m.get("text") != old.get("text") and not m.get("bot_id") and m.get("thread_ts") and m["thread_ts"] != m["ts"]:
            with HINTS.open("a") as f:
                f.write(json.dumps({"at": time.time(), "key": f"{e['channel']}:{m['thread_ts']}"}) + "\n")


def run():
    from slack_sdk import WebClient
    from slack_sdk.socket_mode import SocketModeClient
    from slack_sdk.socket_mode.response import SocketModeResponse
    DIR.mkdir(parents=True, exist_ok=True)
    said = False
    while not token():
        if not said:
            print("[felix live] no app-level token yet (felix-live set). The one-minute search does the work.", flush=True)
            said = True
        health(connected=False, why="no token")
        time.sleep(30)
    web = WebClient(token=json.loads(TOKENS.read_text())["bot"])
    me = web.auth_test()["user_id"]
    threading.Thread(target=worker, daemon=True).start()
    client = SocketModeClient(app_token=token(), web_client=web)

    def on(c, req):
        c.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        try:
            handle(req.type, req.payload, web, me)
        except Exception as e:
            print(f"[felix live] {req.type}: {type(e).__name__} {str(e)[:200]}", flush=True)
    client.socket_mode_request_listeners.append(on)
    client.connect()
    print("[felix live] connected", flush=True)
    down = 0
    while True:
        up = client.is_connected()
        down = 0 if up else down + 1
        health(connected=up)
        if down > 10:
            print("[felix live] connection lost, restarting", flush=True)
            return 1
        time.sleep(30)


def set_token():
    from slack_sdk import WebClient
    t = (getpass.getpass("Paste the app-level token (xapp-…): ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if not t.startswith("xapp-"):
        print("FELIX_LIVE: that is not an app-level token (it starts with xapp-)")
        return 1
    try:
        WebClient().apps_connections_open(app_token=t)
    except Exception as e:
        print(f"FELIX_LIVE: Slack refused it: {getattr(e, 'response', {}).get('error') or type(e).__name__}. Is Socket Mode on?")
        return 1
    SOCKET.touch(mode=0o600)
    SOCKET.chmod(0o600)
    SOCKET.write_text(json.dumps({"app": t}))
    print("FELIX_LIVE: stored and working. Felix connects within 30 seconds")
    return 0


def status():
    try:
        h = json.loads(HEALTH.read_text())
    except (OSError, ValueError):
        h = {}
    fresh = time.time() - h.get("at", 0) < 90
    print("FELIX_LIVE: " + ("connected" if fresh and h.get("connected") else f"not connected ({h.get('why') or 'service not running or reconnecting'}), "
                                                                         "the one-minute search does the work"))
    return 0


if __name__ == "__main__":
    sys.exit({"run": run, "set": set_token, "status": status}.get((sys.argv[1:] or ["status"])[0], status)())

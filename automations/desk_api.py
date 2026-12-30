#!/usr/bin/env python3
"""desk_api.py: The one way a script writes to the desk: read, change, write with a revision check, always with a reason.
"""
import json
import bos_config as C
import re
import time
import urllib.error
import urllib.request

BASE = C.DESK_URL
BLOCK = C.BLOCK
NOTE_FIELD = {"orders": "additional_info", "deals": "additional_info", "accounts": "note",
              "brokers": "notes", "tasks": "notes", "demand_leads": "comment"}
MIRRORS = ("supply", "demand")


def get_state():
    with urllib.request.urlopen(BASE + "/api/state", timeout=60) as r:
        return json.load(r)


def post_state(state, by, reason=""):
    body = {k: v for k, v in state.items() if k not in MIRRORS and k != "_rev"}
    body["_baseRev"] = state.get("_rev", 0)
    body["_why"] = {"by": by, "reason": reason}
    req = urllib.request.Request(BASE + "/api/state", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 method="POST", headers={"Content-Type": "application/json", "X-Desk-Actor": by})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return 200, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}


def update(mutate, by, reason="", tries=6):
    for i in range(tries):
        state = get_state()
        if not mutate(state):
            return False, state.get("_rev")
        code, out = post_state(state, by, reason)
        if code == 200 and out.get("ok"):
            return True, out.get("rev") or out.get("_rev")
        if code != 409:
            raise RuntimeError(f"desk write failed ({code}): {str(out)[:200]}")
        time.sleep(0.4 * (i + 1))
    raise RuntimeError("desk write gave up after rev conflicts")


def find(state, coll, rid):
    return next((r for r in state.get(coll) or [] if isinstance(r, dict) and r.get("id") == rid), None)


def coll_of(state, item):
    for c in NOTE_FIELD:
        if any(r is item for r in state.get(c) or []):
            return c
    return None


def set_fields(item, fields, why, src="", by="", note_field=None, tag="auto", stamp=True):
    changed = {k: (item.get(k), v) for k, v in fields.items() if (item.get(k) or "") != (v or "")}
    if not changed:
        return {}
    if BLOCK.search(json.dumps(fields)) or BLOCK.search(why or ""):
        raise ValueError("refused: blocked by block_pattern")
    for k, (_, v) in changed.items():
        item[k] = v
    today = time.strftime("%Y-%m-%d")
    now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    if "updated_at" in item or note_field in ("additional_info", "notes", "comment"):
        item["updated_at"] = now
    if "updated" in item:
        item["updated"] = today
    if "version" in item:
        item["version"] = int(item.get("version") or 0) + 1
    w = {"why": why}
    if src:
        w["src"] = src
    if by:
        w["by"] = by
    item["_why"] = w
    if stamp and note_field:
        what = "; ".join(f"{k} {old or '—'} → {new or '—'}" for k, (old, new) in changed.items())
        line = f"[{today} {tag}] {what}. Why: {why}" + (f" ({src})" if src else "")
        item[note_field] = line + ("\n" + str(item.get(note_field)) if item.get(note_field) else "")
    return changed

#!/usr/bin/env python3
"""journal.py: Who changed what, when and why, kept on the item itself.
"""
import json
import re
from datetime import datetime, timezone


COLLECTIONS = {
    "orders": ("additional_info", "comment"),
    "deals": ("additional_info",),
    "accounts": ("note",),
    "brokers": ("notes",),
    "tasks": ("notes",),
    "demand_leads": ("comment",),
}

NOISE = {"history", "updated_at", "updated", "version", "sku_code", "_why", "hot_src",
         "intake_done", "captured_at", "last_seen", "missing"}

KEY_FIELDS = {"stage", "status", "price", "gpu_hr_price", "demand_price", "supply_price", "nodes",
              "quantity", "term_months", "side", "supplier", "customer", "availability", "intake",
              "archived", "hidden"}
MAX_HISTORY = 60
MAX_VAL = 160
MAX_WHY = 600
_TAG = re.compile(r"^\s*\[(\d{4}-\d{2}-\d{2})\s*([^\]]{0,40})\]\s*")


def _short(v):
    if v is None:
        return ""
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= MAX_VAL else s[:MAX_VAL - 1] + "…"


def _added_text(old, new):
    old, new = str(old or ""), str(new or "")
    if not new or new == old:
        return ""
    if old and new.endswith(old):
        return new[:len(new) - len(old)].strip()
    if old and new.startswith(old):
        return new[len(old):].strip()
    if old and old in new:
        return new.replace(old, " ", 1).strip()
    return new.strip()


def _first_para(text):
    for line in str(text).split("\n"):
        if line.strip():
            return line.strip()
    return ""


def _norm_why(w):
    if isinstance(w, str):
        return {"why": w}
    if isinstance(w, dict):
        return {k: str(w.get(k) or "") for k in ("why", "src", "by") if w.get(k)}
    return {}


def _entry_for(coll, old, new, save_why, actor, now, rev):
    notes = COLLECTIONS[coll]
    ch, added = {}, ""
    if old is None:
        ch["created"] = ["", _short(new.get("stage") or new.get("status") or "new")]
        for f in notes:
            added = added or _first_para(new.get(f))
    else:
        for k in sorted(set(old) | set(new)):
            if k in NOISE:
                continue
            a, b = old.get(k), new.get(k)
            if a == b or (a in (None, "") and b in (None, "")):
                continue
            if k in notes:
                t = _added_text(a, b)
                added = added or _first_para(t)
                ch[k] = ["", "note added" if t and str(b or "").find(str(a or "")) >= 0 else "note edited"]
            else:
                ch[k] = [_short(a), _short(b)]
    if not ch:
        return None
    item = _norm_why(new.get("_why"))
    per = _norm_why(((save_why or {}).get("items") or {}).get(str(new.get("id"))))
    why = item.get("why") or per.get("why") or str((save_why or {}).get("reason") or "")
    src = item.get("src") or per.get("src") or str((save_why or {}).get("src") or "")
    by = item.get("by") or per.get("by") or str((save_why or {}).get("by") or "")
    tag = _TAG.match(added or "")
    if not why and added:
        why = added
    if not by:
        if actor:
            by = actor
        elif tag and tag.group(2).strip():
            by = tag.group(2).strip()
        elif old is None and new.get("source"):
            by = "intake: " + str(new.get("source"))[:60]
        else:
            by = "automation (unnamed)"
    e = {"at": now, "rev": rev, "by": by[:80], "ch": ch, "why": why[:MAX_WHY]}
    if src:
        e["src"] = src[:400]
    return e


def apply(current, incoming, save_why=None, actor="", changes_path=None):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rev = int(current.get("_rev", 0) or 0) + 1
    rows = []
    for coll in COLLECTIONS:
        new_list = incoming.get(coll)
        if not isinstance(new_list, list):
            continue
        old_by_id = {r.get("id"): r for r in (current.get(coll) or []) if isinstance(r, dict) and r.get("id")}
        seen = set()
        for item in new_list:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            rid = item["id"]
            seen.add(rid)
            old = old_by_id.get(rid)
            hist = list((old or {}).get("history") or []) if old is not None else []
            e = _entry_for(coll, old, item, save_why, actor, now, rev)
            item.pop("_why", None)
            if e:
                hist.append(e)
                rows.append(dict(e, coll=coll, id=rid,
                                 name=_short(item.get("dealname") or item.get("name") or item.get("title")
                                             or item.get("company") or "")))
            if hist:
                item["history"] = hist[-MAX_HISTORY:]
            else:
                item.pop("history", None)
        for rid, old in old_by_id.items():
            if rid not in seen:
                w = _norm_why(((save_why or {}).get("items") or {}).get(str(rid)))
                rows.append({"at": now, "rev": rev, "coll": coll, "id": rid,
                             "by": (save_why or {}).get("by") or actor or "automation (unnamed)",
                             "ch": {"deleted": [_short(old.get("stage") or old.get("status") or ""), ""]},
                             "why": w.get("why") or str((save_why or {}).get("reason") or ""),
                             "name": _short(old.get("dealname") or old.get("name") or old.get("title")
                                            or old.get("company") or "")})
    if rows and changes_path is not None:
        try:
            changes_path.parent.mkdir(parents=True, exist_ok=True)
            with open(changes_path, "a", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        except Exception as ex:
            print(f"journal: could not append to {changes_path}: {ex}", flush=True)
    return rows


def unexplained(entry):
    ch = entry.get("ch") or {}
    return not (entry.get("why") or "").strip() and bool(set(ch) & (KEY_FIELDS | {"deleted"}))

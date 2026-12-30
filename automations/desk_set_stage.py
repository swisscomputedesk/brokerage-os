#!/usr/bin/env python3
"""desk_set_stage.py: Move a deal, an account or a broker to another stage from the command line, with --why and --src.
"""
import argparse
import bos_config as C
import json
import re
import sys
import time
import urllib.error
import urllib.request

API = C.DESK_URL + "/api/state"
BLOCK = C.BLOCK


def norm_co(x):
    s = str(x or "").lower()
    s = re.sub(r"\(.*?\)", "", s)
    s = re.sub(r"\.(com|ai|at|io|xyz|net|co|ch|de|space|inc)\b", "", s)
    s = re.sub(r"\b(inc|ltd|gmbh|ag|llc|corp|sa)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def same_co(a, b):
    a, b = norm_co(a), norm_co(b)
    if not a or not b:
        return False
    return a == b or (len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a)))


def get_state():
    with urllib.request.urlopen(API, timeout=30) as r:
        return json.load(r)


def post_state(state):
    body = json.dumps(state, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(API, data=body, method="POST",
                                 headers={"Content-Type": "application/json", "X-Desk-Actor": "desk_set_stage"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return 200, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def find_and_set(state, target, match, stage, kind, why=None):
    today = time.strftime("%Y-%m-%d")
    if target == "account":
        rows = state.get("accounts", [])
        cands = [r for r in rows if same_co(r.get("name"), match)
                 and (not kind or r.get("kind") == kind)]
        if not cands:
            return None, f"no account matching '{match}'" + (f" (kind {kind})" if kind else "")
        if len(cands) > 1:
            return None, (f"ambiguous: {len(cands)} accounts match '{match}' "
                          f"({', '.join(set(c.get('kind','') for c in cands))}); pass --kind")
        row = cands[0]
        old = row.get("stage", "")
        row["stage"] = stage
        if why:
            row["_why"] = why
        row["updated"] = today
        return (row.get("name"), old), None
    if target == "deal":
        rows = state.get("deals", [])
        cands = [d for d in rows if d.get("id") == match
                 or match.lower() in (d.get("dealname", "").lower())
                 or same_co(d.get("customer"), match) or same_co(d.get("supplier"), match)]
        if not cands:
            return None, f"no deal matching '{match}'"
        if len(cands) > 1:
            names = "; ".join(d.get("dealname", d.get("id", "?"))[:40] for d in cands)
            return None, f"ambiguous: {len(cands)} deals match '{match}' ({names})"
        d = cands[0]
        old = d.get("stage", "")
        d["stage"] = stage
        if why:
            d["_why"] = why
        d["updated_at"] = today
        return (d.get("dealname", d.get("id")), old), None
    if target == "broker":
        rows = state.get("brokers", [])
        cands = [b for b in rows if same_co(b.get("name"), match)]
        if not cands:
            return None, f"no broker matching '{match}'"
        b = cands[0]
        old = b.get("stage", "")
        b["stage"] = stage
        if why:
            b["_why"] = why
        b["updated_at"] = today
        return (b.get("name"), old), None
    return None, f"unknown target {target}"


def main():
    ap = argparse.ArgumentParser(prog="desk-set-stage")
    ap.add_argument("target", choices=["account", "deal", "broker"])
    ap.add_argument("match")
    ap.add_argument("stage")
    ap.add_argument("--kind", choices=["supplier", "customer", "deskaas"])
    ap.add_argument("--why", default="", help="the reason for the move, in a sentence (stored on the card's history)")
    ap.add_argument("--src", default="", help="evidence: link, meeting, message reference")
    ap.add_argument("--by", default="", help="who decided (default: desk-set-stage)")
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    if BLOCK.search(a.match) or BLOCK.search(a.stage):
        sys.exit("refused: blocked by block_pattern")
    for _ in range(5):
        state = get_state()
        why = {"why": a.why, "src": a.src, "by": a.by or "desk-set-stage"} if a.why else None
        res, err = find_and_set(state, a.target, a.match, a.stage, a.kind, why)
        if err:
            sys.exit(err)
        name, old = res
        if a.dry:
            print(f"[dry] would set {a.target} '{name}': {old!r} → {a.stage!r}")
            return
        state["_baseRev"] = state.get("_rev", 0)
        state.pop("_rev", None)
        code, out = post_state(state)
        if code == 200 and out.get("ok"):
            print(f"DealDesk: {a.target} '{name}' stage {old!r} → {a.stage!r}")
            return
        if code != 409:
            sys.exit(f"desk write failed ({code}): {out.get('error')}")
        time.sleep(0.5)
    sys.exit("desk write failed: kept conflicting with concurrent saves")


if __name__ == "__main__":
    main()

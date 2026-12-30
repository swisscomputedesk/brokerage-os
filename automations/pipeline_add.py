#!/usr/bin/env python3
"""pipeline_add.py: Put a company on the first stage of a pipeline: pipeline_add.py customer "Acme" --next-step "..."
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
FIRST = "Initial conversation"
KINDS = {"demand": "customer", "customer": "customer", "customers": "customer",
         "supplier": "supplier", "supply": "supplier", "suppliers": "supplier",
         "deskaas": "deskaas", "broker": "brokers", "brokers": "brokers"}
LABEL = {"customer": "Customer", "supplier": "Supplier", "deskaas": "DeskaaS", "brokers": "Broker"}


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
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return 200, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def apply(state, kind, name, next_step, note):
    today = time.strftime("%Y-%m-%d")
    if kind == "brokers":
        rows = state.setdefault("brokers", [])
        hit = next((b for b in rows if same_co(b.get("name"), name)), None)
        if hit:
            return False, f"{hit['name']} is already on the Broker board (stage: {hit.get('stage') or FIRST})"
        row = {"id": "BR-" + norm_co(name), "name": name, "stage": FIRST, "split": "40/40/20",
               "agreement_status": "", "last_interaction": today, "next_step": next_step or "",
               "notes": note or ""}
        rows.append(row)
        return True, f"{name} added to the Broker board → {FIRST}"
    rows = state.setdefault("accounts", [])
    hit = next((r for r in rows if r.get("kind") == kind and same_co(r.get("name"), name)), None)
    if hit:
        return False, f"{hit['name']} is already on the {LABEL[kind]} board (stage: {hit.get('stage') or FIRST})"
    row = {"id": f"{kind}::{norm_co(name)}", "kind": kind, "name": name, "stage": FIRST,
           "updated": today, "source": "telegram"}
    if next_step:
        row["next_step"] = next_step
    if note:
        row["note"] = note
    rows.insert(0, row)
    return True, f"{name} added to the {LABEL[kind]} board → {FIRST}"


def main():
    ap = argparse.ArgumentParser(prog="pipeline_add.py")
    ap.add_argument("kind", type=str.lower, choices=sorted(KINDS))
    ap.add_argument("name")
    ap.add_argument("--next-step", default="")
    ap.add_argument("--note", default="")
    a = ap.parse_args()
    kind, name = KINDS[a.kind], " ".join(a.name.split())
    if not norm_co(name):
        sys.exit("empty company name")
    for _ in range(5):
        state = get_state()
        changed, msg = apply(state, kind, name, a.next_step, a.note)
        if not changed:
            print(msg)
            return
        state["_baseRev"] = state.get("_rev", 0)
        state.pop("_rev", None)
        code, res = post_state(state)
        if code == 200 and res.get("ok"):
            print(msg)
            return
        if code != 409:
            sys.exit(f"desk write failed ({code}): {res.get('error')}")
        time.sleep(0.5)
    sys.exit("desk write failed: kept conflicting with concurrent saves")


if __name__ == "__main__":
    main()

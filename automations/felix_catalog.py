#!/usr/bin/env python3
"""felix_catalog.py: The questions: which facts an order needs, how to ask for each one, and what counts as an answer.

Tier 1 is necessary (the order is not in the book without it), tiers 2 and 3 are asked later.
"""
BLANK = {"", "?", "tbd", "tba", "n/a", "na", "xx", "unknown", "none", "-", "—"}


def blank(v):
    if v is None:
        return True
    if isinstance(v, (list, dict)):
        return not v
    s = str(v).strip().lower()
    return s in BLANK or s == "[]"


def F(key, tier, label, ask, have=None, store=None):
    return {"key": key, "tier": tier, "label": label, "ask": ask,
            "have": tuple(have or (store or key,)), "store": store or key}


DEMAND = [
    F("sku", 1, "GPU class", "Which GPU class do you need (H100, H200, B200, B300, GB300, other)?"),
    F("size", 1, "Size", "How many nodes or GPUs?", have=("nodes", "quantity"), store="nodes"),
    F("term", 1, "Term", "What contract length are you looking at (months)?",
      have=("term_months", "contract_length"), store="term_months"),
    F("rfs", 1, "RFS / start", "When do you need it ready for service?",
      have=("availability", "start_date", "rfs"), store="availability"),
    F("price", 1, "Price range", "What price range per GPU-hour works for you?",
      have=("price", "price_range", "pricing_options"), store="price"),
    F("region", 1, "Region", "Which region or country does it have to be in, and is anything excluded?",
      have=("region", "location_pref"), store="region"),
    F("interconnect", 1, "Interconnect", "InfiniBand or is RoCE / Ethernet fine?"),
    F("payment_terms", 1, "Payment", "How would you pay: monthly in advance, and how much deposit or prepayment can you do?",
      have=("payment_terms", "down_payment")),
    F("end_user", 1, "End user", "Is this for your own use, or are you placing it for an end customer (and what kind)?"),
    F("alt_sku", 2, "Alternative chip", "Would another chip work if the price or timing is better, and which?"),
    F("deployment", 2, "Bare metal / VM", "Bare metal, VMs or a managed cluster (Kubernetes / Slurm)?",
      have=("deployment", "tenancy")),
    F("dc_tier", 2, "Data center tier", "Any data center requirement (Tier III, certifications, operator)?"),
    F("uptime_sla", 2, "Uptime / SLA", "What uptime or SLA do you need in the contract?"),
    F("use_case", 2, "Workload", "Training, inference or both?"),
    F("decision_by", 2, "Decision", "When do you want to sign, and who else has to approve?"),
    F("storage", 3, "Storage", "Storage needed next to the GPUs (type, TB)?"),
    F("network", 3, "Network", "Uplink, public IPs or private connectivity needs?"),
    F("compliance", 3, "Compliance", "Data residency or compliance constraints?"),
    F("growth", 3, "Expansion", "Is this a first block with more to follow?"),
    F("budget_status", 3, "Budget", "Is the budget approved?"),
]


SUPPLY = [
    F("sku", 1, "GPU class", "Which GPU class and server type is it?"),
    F("size", 1, "Size", "How many nodes or GPUs are available?", have=("nodes", "quantity"), store="nodes"),
    F("region", 1, "Region", "Which country and data center is it in?", have=("region", "location_pref"), store="region"),
    F("rfs", 1, "RFS / availability", "Is it live today, and if not what is the ready-for-service date?",
      have=("availability", "start_date", "rfs"), store="availability"),
    F("term", 1, "Term", "Which terms do you offer and what is the minimum?",
      have=("term_months", "contract_length", "pricing_options"), store="term_months"),
    F("price", 1, "Ask price", "What is the price per GPU-hour for each term?",
      have=("price", "price_range", "pricing_options"), store="price"),
    F("interconnect", 1, "Interconnect", "Which interconnect (InfiniBand, RoCE, Ethernet)?"),
    F("payment_terms", 1, "Payment", "What payment terms and down payment do you need?",
      have=("payment_terms", "down_payment")),
    F("ownership", 1, "Ownership", "Do you own the hardware, or how many parties sit between you and the owner?"),
    F("hw_status", 1, "Hardware status", "Is the hardware delivered and racked, or on order (binding PO, delivery date)?"),
    F("node_spec", 2, "Node spec", "What is the node spec (CPU, RAM, local storage, server make)?",
      have=("node_spec", "form_factor")),
    F("min_order", 2, "Smallest block", "Can it be split, and what is the smallest block?"),
    F("dc_tier", 2, "Data center tier", "Which tier is the data center and who operates it?"),
    F("uptime_sla", 2, "Uptime / SLA", "Which uptime SLA is in your contract?"),
    F("valid_until", 2, "Offer validity", "How long does this offer hold, and is it offered elsewhere?"),
    F("contract_paper", 2, "Contract paper", "Whose MSA would the customer sign, and is it ready to share?"),
    F("deployment", 3, "Bare metal / VM", "Bare metal or virtualised?", have=("deployment", "tenancy")),
    F("power_cooling", 3, "Power / cooling", "Power per rack and cooling (air, liquid)?"),
    F("network", 3, "Network", "Uplink and public IPs included?"),
    F("storage", 3, "Storage", "Shared storage available?"),
    F("support", 3, "Support", "Who runs support and at what response time?"),
    F("compliance", 3, "Compliance", "Certifications (ISO 27001, SOC 2)?"),
]

CATALOG = {"Bid": DEMAND, "Offer": SUPPLY}
LEGACY_GAPS = ("rfs", "region", "term", "price")


NEVER_ASK = {"Bid": {"payment_terms"}, "Offer": {"payment_terms"}}


def never_ask(side):
    return NEVER_ASK["Offer" if str(side).lower().startswith(("o", "a", "s")) else "Bid"]


def catalog(side):
    return CATALOG["Offer" if str(side).lower().startswith(("o", "a", "s")) else "Bid"]


def entry(side, key):
    return next((e for e in catalog(side) if e["key"] == key), None)


def waived(order):
    return {k.strip() for k in str(order.get("fu_waived") or "").split(",") if k.strip()}


def answered(order, e):
    return e["key"] in waived(order) or any(not blank(order.get(f)) for f in e["have"])


def missing(order, tier=1):
    return [e["key"] for e in catalog(order.get("side")) if e["tier"] == tier and not answered(order, e)]


def bookable(order):
    return not blank(order.get("company")) and not missing(order, 1)


def legacy_gaps(order):
    return missing(order, 1)


def form(order):
    w = waived(order)
    out = []
    for e in catalog(order.get("side")):
        val = next((str(order.get(f)) + (" nodes" if f == "nodes" else " GPUs" if f == "quantity" else "")
                    for f in e["have"] if not blank(order.get(f))), "")
        state = "ok" if val else "waived" if e["key"] in w else "open"
        out.append((e["tier"], e["label"], val, state))
    return out


def summary(order):
    size = (f"{order['nodes']} nodes" if not blank(order.get("nodes"))
            else f"{order['quantity']} GPUs" if not blank(order.get("quantity")) else "")
    parts = [" ".join(x for x in (size, str(order.get("sku") or "")) if x).strip()]
    if not blank(order.get("term_months")):
        parts.append(f"{order['term_months']} months")
    if not blank(order.get("availability")):
        parts.append(str(order["availability"]))
    return ", ".join(p for p in parts if p) or "request"


def markdown(side):
    rows = ["| Tier | Field | Felix asks | Stored in |", "|---|---|---|---|"]
    for e in catalog(side):
        rows.append(f"| {e['tier']} | {e['label']} | {e['ask']} | `{e['store']}` |")
    return "\n".join(rows)

#!/usr/bin/env python3
"""intake.py: Turns free text into structured orders. The model may only use what the text says.
"""
import json, re, subprocess, sys, argparse, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from llm_common import claude_json

CLAUDE = "claude"
TIMEOUT = 150


class IntakeError(RuntimeError):
    pass


ORDER_HINT = re.compile(
    r"\b("
    r"h100|h200|h20|b100|b200|b300|gb200|gb300|a100|mi300x?|mi325x?|mi355x?|rtx|l40s?|gpu|gpus|"
    r"hgx|dgx|nvl72|nvl36|sxm|rubin|"
    r"node|nodes|server|servers|cluster|clusters|rack|racks|"
    r"looking for|want to buy|want to sell|wtb|wts|for sale|available|availability|"
    r"capacity|reserve|reserved|committed|rent|lease|offtake|offtaker|rfs|"
    r"interest|interested|block|prepay|prepayment|deposit|down ?payment|term sheet|deal sheet|"
    r"per gpu|gpu[- ]?h(ou)?r|/hr|/gpu"
    r")\b"
    r"|\$\s?\d+(?:[.,]\d+)?\s*(?:/|per|k\b|m\b|/gpu|/hr)?"
    r"|\b\d+(?:\.\d+)?\s*(?:usd|eur)\b|\d\s?%\s*down\b",
    re.I,
)


def order_like(text):
    return bool(text and ORDER_HINT.search(text))


FIELDS = ["side", "status", "company", "contact", "sku", "quantity", "nodes", "price",
          "currency", "fee", "region", "availability", "tenancy", "interconnect",
          "form_factor", "term_months", "payment_terms", "non_circ", "quoted",
          "comment", "source"]
TERM_BUCKETS = [1, 3, 6, 12, 24, 36, 48, 60]

PROMPT = """You are the intake parser for a GPU/compute brokerage order book.
Extract EVERY distinct order, bid, or offer described in the material below and
return them as a STRICT JSON array. No prose, no explanation, no markdown outside
the JSON.

Each array item is an object with any of these keys you can determine (omit keys
you cannot infer — never guess a value):
- side: "Bid" if the party WANTS/needs/is buying/renting capacity (demand, WTB,
  "looking for"), "Offer" if the party HAS/is selling/renting out capacity
  (supply, WTS, "available", "for sale").
- company: the counterparty / firm name.
- contact: a person's name if given.
- sku: the GPU / hardware class, e.g. H100, H200, B200, B300, GB300 NVL72,
  RTX PRO 6000. Keep form-factor words (SXM, NVL, PCIe) in the sku if present.
- quantity: number of GPUs, integer. Only set this if the material states a GPU
  count directly. If the capacity is expressed in NODES/servers, leave quantity
  out and use the nodes field instead.
- nodes: number of nodes / servers / HGX / DGX boxes, integer, if the capacity is
  expressed that way. One node = 8 GPUs (this conversion is applied downstream —
  do NOT multiply it yourself, just report the node count).
- price: the $/GPU-hour figure as a number (the bid or ask). If a monthly or
  total price is given, convert to $/GPU-hr only if quantity and term make it
  unambiguous; otherwise leave price out and put the raw figure in comment.
- currency: "USD" or "EUR".
- fee: an agreed broker fee $/GPU-hr, only if explicitly stated.
- region: location / geography (city, country, or region).
- availability: for an Offer, time-to-deployment / when it is ready ("ready
  now", "2 weeks", "Q3", a date). For a Bid, the buyer's RFS (ready-for-service)
  / required start date ("ASAP", "EOY", "Jan 2027", "Q1"). Keep the phrase as
  written. Leave it out if no date or timing is stated.
- tenancy: "reserved" or "committed" if stated.
- interconnect: e.g. InfiniBand, IB, RoCE, Ethernet.
- form_factor: SXM / NVL / PCIe if not already folded into sku.
- term_months: commitment length in MONTHS as an integer (month-to-month = 1).
- payment_terms: e.g. "net 30", "prepaid", "monthly".
- comment: anything material that does not fit a field (conditions, notes).

Rules:
- If nothing resembling an order is present, return [].
- If the material has a CONTEXT block and a NEW MESSAGE block: extract only what the
  NEW MESSAGE states, confirms or updates. Use the CONTEXT to fill what the new
  message leaves implicit when it clearly continues that discussion (GPU class,
  region, size, side, counterparty): "need 12 nodes min" after a B300 discussion is
  a B300 bid; "4 nodes, $6.60" after an H200 offer is an H200 offer. Never extract
  an order that only appears in the CONTEXT. Lines marked [DESK] are written by
  the broker itself (outbound); the counterparty is the author of the NEW MESSAGE
  unless it names another firm.
- Output ONLY the JSON array. First character must be [ and last must be ].
"""


def _strip_to_json(out: str):
    s = out.strip()

    m = re.search(r"```(?:json)?\s*(.+?)```", s, re.S)
    if m:
        s = m.group(1).strip()

    if not s.startswith("["):
        i, j = s.find("["), s.rfind("]")
        if i != -1 and j != -1 and j > i:
            s = s[i:j + 1]
    try:
        data = json.loads(s)
    except Exception:
        return []
    return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])


def _snap_term(v):
    try:
        n = int(round(float(v)))
    except Exception:
        return None
    if n <= 0:
        return None
    return min(TERM_BUCKETS, key=lambda b: abs(b - n))


def _normalize(rows, source):
    today = datetime.date.today().isoformat()
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        row = {}
        for k in FIELDS:
            if k in r and r[k] not in (None, ""):
                row[k] = r[k]


        nodes = r.get("nodes")
        if nodes not in (None, "") and not str(row.get("quantity", "")).strip():
            try:
                n = int(round(float(nodes)))
                if n > 0:
                    row["quantity"] = n * 8
                    note = f"{n} node{'s' if n != 1 else ''} x 8 GPUs = {n*8}"
                    row["comment"] = (str(row["comment"]) + " · " + note) if row.get("comment") else note
            except (TypeError, ValueError):
                pass
        if not row:
            continue
        if "nodes" in row:
            try:
                row["nodes"] = str(int(round(float(row["nodes"]))))
            except (TypeError, ValueError):
                row.pop("nodes")

        for k in ("quantity", "price", "fee"):
            if k in row:
                row[k] = str(row[k])
        if "term_months" in row:
            snapped = _snap_term(row["term_months"])
            if snapped is None:
                row.pop("term_months", None)
            else:
                row["term_months"] = str(snapped)
        side = str(row.get("side", "")).lower()
        row["side"] = "Bid" if side.startswith("b") else "Offer" if side.startswith("o") else "Bid"
        cur = str(row.get("currency", "")).upper()
        row["currency"] = "EUR" if cur.startswith("E") else "USD"
        row.setdefault("status", "Indicative")
        row["quoted"] = today
        row["source"] = source
        out.append(row)
    return out


def parse_intake(text=None, image_path=None, source="intake", context=None, strict=False):
    if not text and not image_path:
        return []
    prompt = PROMPT
    if image_path:
        prompt += (f"\n\nThe material is an image. Read the image at this exact "
                   f"path and extract from it: {image_path}\n")
    if text and context and context.strip():
        prompt += ("\n\nMATERIAL:\nCONTEXT (earlier messages, reference only):\n" + context.strip() +
                   "\n\nNEW MESSAGE (extract from this):\n" + text.strip() + "\n")
    elif text:
        prompt += "\n\nMATERIAL (text):\n" + text.strip() + "\n"


    rows = claude_json(prompt, job=f"intake:{source}", ref=(text or image_path or "")[:60], model="opus",
                       timeout=TIMEOUT, read=bool(image_path))
    if rows is None:
        sys.stderr.write(f"[intake] no model answer for {source}; nothing parsed (see llm_decisions.jsonl)\n")
        if strict:
            raise IntakeError(f"no model answer for {source}")
        return []
    return _normalize(rows if isinstance(rows, list) else [rows] if isinstance(rows, dict) else [], source)


def main():
    ap = argparse.ArgumentParser(description="Parse a GPU order from text or a screenshot.")
    ap.add_argument("--text", help="raw text message")
    ap.add_argument("--image", help="path to a screenshot")
    ap.add_argument("--source", default="cli", help="source tag for the rows")
    a = ap.parse_args()
    if not a.text and not a.image:
        ap.error("give --text and/or --image")
    rows = parse_intake(text=a.text, image_path=a.image, source=a.source)
    print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()

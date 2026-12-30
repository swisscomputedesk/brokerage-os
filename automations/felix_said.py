#!/usr/bin/env python3
"""felix_said.py: What did they already say? Finds answers already given in the conversation so nobody is asked twice.
"""
import re

CHIP = re.compile(r"\b(gb ?300|gb ?200|b ?300|b ?200|h ?200|h ?100|h ?20|a ?100|l ?40s?|mi ?3\d\dx?|"
                  r"rtx ?pro ?6000|pro ?6000|rtx ?6000|rtx ?5090|5090|vr ?200|vera ?rubin|\bvr\b|cs-?3)\b", re.I)
STATED = {
    "size": r"\b\d[\d,.]*\s*\+?\s*k?\s*(nodes?|gpus?|cards?|servers?|racks?|systems?|units?)\b|\bat least \d+|\b\d+\s*x\s*\d+\b",
    "term": r"\b\d+\s*(-|to)?\s*\d*\s*(months?|mos?|yrs?|years?)\b|\b(one|two|three|1|2|3)[- ]years?\b|\b\d+\s*m\b(?! ?\$)",
    "region": r"\b(us|usa|u\.s\.|united states|canada|north america|eu|europe|uk|germany|france|nordics?|apac|asia|india|"
              r"japan|singapore|korea|middle east|uae|texas|california)\b",
    "interconnect": r"\b(ib|infiniband|roce|ethernet)\b",
    "rfs": r"\b(asap|immediately|right away|next week|this month|by (end of )?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*|"
           r"(in|by|from|start(ing)?( in)?) (q[1-4]|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*|go live|ready by)\b",
    "price": r"\$\s?\d|\bbest (rate|price)\b|\bbudget\b|\bper (gpu[- ]?)?h(ou)?r\b|\btarget (price|rate)\b",
}
_STATED = {k: re.compile(p, re.I) for k, p in STATED.items()}

ASKED = {
    "size": r"\bhow many\b(?! parties)|\bnodes or gpus\b|\bwhat size\b|\bhow (big|large)\b|\bquantity\b",
    "term": r"\bcontract length\b|\bhow many months\b|\bwhich terms?\b|\bwhat term\b|\bhow long\b(?! does (this|the|your) offer)|\bminimum term\b|\bmonths\b.*\?",
    "region": r"\bwhich region\b|\bwhich country\b|\bwhere\b|\bregion or country\b|\bwhich data ?cent",
    "interconnect": r"\binterconnect\b|\binfiniband\b|\broce\b",
    "rfs": r"\bready for service\b|\bready-for-service\b|\bwhen do (you|they) need\b|\bwhen (can|should) it start\b|\bstart date\b|\bis it live\b|\brfs\b",
    "price": r"\bwhat price\b|\bprice (range|per)\b|\bper gpu-hour\b|\bbudget\b(?! approved)|\bwhat rate\b|\bbest rate\b|\bwhat is the price\b",
    "sku": r"\bwhich gpu class\b|\bwhich chip\b|\bgpu class\b",
}
_ASKED = {k: re.compile(p, re.I) for k, p in ASKED.items()}
LABEL = {"size": "size", "term": "term", "region": "region", "interconnect": "interconnect", "rfs": "RFS", "price": "price",
         "sku": "GPU class"}


def norm_chip(s):
    s = re.sub(r"[\s-]", "", str(s or "").lower())
    return {"rtxpro6000": "pro6000", "rtx6000": "pro6000", "verarubin": "vr", "vr200": "vr"}.get(s, s)


def chips(text):
    return {norm_chip(m.group(0)) for m in CHIP.finditer(text or "")}


def stated(text):
    t = text or ""
    keys = {k for k, rx in _STATED.items() if rx.search(t)}
    if chips(t):
        keys.add("sku")
    return keys


def said_for(order, lines):
    mine = chips(order.get("sku") or "")
    out, topic = {}, set()
    for text in lines:
        c = chips(text) or topic
        topic = c
        if c and mine and not (c & mine):
            continue
        for k in stated(text):
            out[k] = " ".join(str(text).split())[:160]
    return out


def asked(text):
    keys = set()
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not (s.startswith("•") or "?" in s):
            continue
        for part in re.split(r"(?<=\?)", s):
            if "?" not in part and not s.startswith("•"):
                continue
            keys |= {k for k, rx in _ASKED.items() if rx.search(part)}
    return keys


def repeats(text, said):
    again = [k for k in asked(text) if k in (said or {})]
    if not again:
        return ""
    k = again[0]
    return f"asks again for what they already said ({', '.join(LABEL.get(x, x) for x in again)}: \"{said[k][:80]}\")"


THANKS = re.compile(r"\bthanks? (you )?for (confirming|the confirmation|that)\b|\bthanks for confirming\b", re.I)


def thanks_for_a_question(text, last_party):
    lp = (last_party or "").strip()
    if not lp or "?" not in lp:
        return ""
    return "thanks them for confirming, but their last message was a question (it is the owner's to answer)" if THANKS.search(text or "") else ""

#!/usr/bin/env python3
"""felix_side.py: Is this party buying or selling? Stops a buyer from getting a seller's question and the other way round.
"""
import re

BID, OFFER = "Bid", "Offer"
NAME = {BID: "buy side (demand)", OFFER: "sell side (supply)"}
ROLE = {BID: "buyer", OFFER: "seller"}


def norm_side(v):
    s = str(v or "").strip().lower()
    if not s:
        return ""
    return OFFER if s.startswith(("o", "a", "s")) else BID if s.startswith(("b", "d", "r")) else ""


def other(side):
    return OFFER if side == BID else BID if side == OFFER else ""


SUPPLY_ONLY = [
    (r"\bown (the|this|that) hardware\b|\bparties sit between\b|\bbetween (you|your client) and the owner\b|\bwho owns the (hardware|nodes|gpus)\b", "ownership"),
    (r"\bprice\b[^?\n]{0,50}\bcan (you|they|your client) do\b|\bcan (you|they|your client) do\b[^?\n]{0,40}\bprice\b|\byour (ask|asking) price\b|"
     r"\bwhat do (you|they) charge\b|\bprice per gpu-hour for each term\b|\bwhat is the price per gpu-hour\b", "their ask price"),
    (r"\bdelivered and racked\b|\bbinding po\b|\bstill on order\b|\bon order\b|\b(hardware|servers|nodes) (already )?(delivered|bought|purchased|racked)\b|"
     r"\bis the hardware\b|\bpurchase order\b", "hardware status"),
    (r"\bwhich terms? do (you|they) offer\b|\bterms? (do|can) (you|they) offer\b|\bwhat is the minimum( term)?\b", "terms they offer"),
    (r"\bhow many\b[^?\n]{0,40}\bavailable\b|\bis it live today\b|\bready-for-service date\b", "what they have available"),
    (r"\bhow long does (this|the|your) offer hold\b|\boffered elsewhere\b|\bwhose msa\b|\bsmallest block\b|\bcan it be split\b|\bnode spec\b", "offer details"),
    (r"\bwhich (country and )?data ?cent(er|re) is it in\b|\bwhere is it (located|hosted|racked)\b|\bwhich tier is the data ?cent(er|re)\b", "where their capacity sits"),
    (r"\bdown payment do (you|they) (need|require)\b|\bpayment terms and down payment do\b", "payment they require"),
]
DEMAND_ONLY = [
    (r"\bprice range\b|\b(would|does|do|will) (that |this |it )?work for (you|them|your client)\b|\bworks? (on your side|for you|for them|for your client)\b|"
     r"\bbudget\b|\btarget price\b|\bwilling to pay\b", "their budget"),
    (r"\b(your|their) own use\b|\bend (customer|user|client)\b|\bplacing it for\b", "end user"),
    (r"\bhow would (you|they) pay\b|\b(could|can) (you|they|your client) pay\b|\bprepayment can (you|they) do\b|\bdeposit or prepayment\b", "how they pay"),
    (r"(?<!payment )\bdo (you|they) need\b|\b(does|do) (your|the) (client|customer|buyer) need\b|\bare (you|they) after\b|\b(you|they)('re| are) looking (for|at|to)\b|"
     r"\bwhen do (you|they) need\b|\bcontract length are (you|they)\b|\bmonths (are|is) (you|they|your client) looking\b|\b(your|the) (client|customer)'?s? (need|requirement)\b", "what they need"),
    (r"\bwould (you|they|your client) take\b|\bwould another chip work\b|\bdifferent chip\b", "alternatives they accept"),
    (r"\bis (it|anything) excluded\b|\bdoes it have to be in\b|\bhas to be in\b|\bdata ?cent(er|re) requirements?\b", "their requirements"),
    (r"\bwho else has to approve\b|\bwhen do (you|they) want to sign\b|\bbudget approved\b", "their decision"),
]
_SUPPLY = [(re.compile(p, re.I), w) for p, w in SUPPLY_ONLY]
_DEMAND = [(re.compile(p, re.I), w) for p, w in DEMAND_ONLY]


def question_sides(text):
    t = text or ""
    return {OFFER: [w for rx, w in _SUPPLY if rx.search(t)], BID: [w for rx, w in _DEMAND if rx.search(t)]}


def clash(text, side):
    side = norm_side(side)
    if not side:
        return ""
    wrong = question_sides(text)[other(side)]
    if not wrong:
        return ""
    return (f"asks {'supply' if side == BID else 'demand'} questions ({', '.join(dict.fromkeys(wrong))}) "
            f"of a party on the {NAME[side]}")


THEM_SELL = re.compile(

    r"\b(have|got|know|is there) (any ?one|anybody|someone|somebody)( who('s| is)?)? (looking|wanting|interested|needing|keen) (to (rent|buy|lease)|for|in)\b|"
    r"\banyone (looking|wanting|interested|who (wants|needs))\b|\bwho (wants|needs|would want|might want)\b|"
    r"\bdo you have (a |any )?(buyers?|clients?|customers?|demand|takers?|anyone)\b|\bbuyers? for (this|it|them|these|our)\b|"
    r"\b(of )?any interest\b|\binterested in (taking|buying|renting) (it|this|them)\?|"
    r"\byour (target(ed)?|client'?s?|customer'?s?|buyer'?s?|end user'?s?) (pric\w*|budget|rate|timeline|rfs|need|requirement)|"
    r"\b(price|rate|pricing) (are |is )?(you|they|your client) (are )?looking for\b|"
    r"\bi (have|got|'ve got|own)\b(?! (a|the|an|one|two|some) (client|customer|buyer|request|requirement|question))|"
    r"\bwe (have|got|can (offer|provide|deliver|supply)|own)\b(?! (a|the|our|my) (client|customer|buyer|request|requirement|need))|"
    r"\b(have|has) (this|that|it|them|capacity|supply|stock|\d+\s*(nodes?|gpus?|racks?|servers?)) (available|ready|free)\b|"
    r"\b(available|ready) (now|today|from|in (jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|q\d|week))\b|"
    r"\bour (capacity|nodes|cluster|supply|gpus|hardware|servers|racks|inventory)\b|"
    r"\bmy (supplier|provider|partner|client) (has|have|can offer|owns)\b|\b(we|they) can do \$?\d|\bour (ask|price|rate) is\b|"
    r"\bwe (are|'re) (selling|offering)\b", re.I)
THEM_BUY = re.compile(
    r"\b(i|we) (have|got|'ve got) (a|an|one|some) (client|customer|buyer|end[- ]?user)s?( who('s| is)?| that('s| is)?)? (looking|needs?|wants?|after|searching)\b|"
    r"\b(my|our|the) (client|customer|end[- ]?user|buyer)s? (needs?|wants?|is looking|are looking|requires?|would like|asked for|is after)\b|"
    r"\b(we|they|i)( are|'re| am|'m)? (still )?(looking|searching|shopping) (for|to) (rent|buy|lease|get|find|source)?\s*\S*\s*(gpus?|nodes?|racks?|capacity|compute|clusters?|servers?|h100|h200|b200|b300|gb200|gb300|rtx|pro ?6000|vr|vera)\b|"
    r"\bwe need\b[^.?!\n]{0,40}\b(gpus?|nodes?|racks?|capacity|compute|clusters?|servers?|h100|h200|b200|b300|gb200|gb300|rtx|pro ?6000|cards)\b|\bneed(s|ing)? \d+|"
    r"\b(our|my|their|the client'?s?) (requirement|request|budget|target price)\b|"
    r"\b(is|incl\.?|including) (the )?(fee|commission)\b|\bincluding (your|the) fee\b|"
    r"\bwhat('s| is) (your|the) (best )?price\b|\b(could|can) (we|they) (get|go lower|do better)\b|"
    r"\binterested in (it|this|that|them|the \d+)\b|\bwe('d| would) take (it|them)\b", re.I)
QUESTION_LEAD = re.compile(r"^\s*(oh\s+)?(and\s+)?(what|how|when|where|which|who|is|are|does|do|any|can|could|for what|for which|us based|eu based)\b", re.I)
CAPACITY_Q = re.compile(
    r"\bhow many\b|\bpric(e|ing)\b|\brate\b|\bcost\b|\$|\bduration\b|\bterm\b|\bhow long\b|\bmonths?\b|\brfs\b|\bready\b|\blive\b|"
    r"\bwhen\b|\blead ?time\b|\bwhere\b|\blocation\b|\bbased\b|\bregion\b|\bdata ?cent|\bfee\b|\bspecs?\b|\binterconnect\b|"
    r"\bavailab|\bnodes?\b|\bracks?\b|\bgpus?\b|\bunder \d+|\bsplit\b|\bdeposit\b|\bpayment\b|\bincluding\b", re.I)
DESK_SELL = re.compile(
    r"\b(selling|for sale)\b|\b(i|we) (have|got|can offer|'ve got)\b(?! (a|the|an|one|two|some) (client|customer|buyer|request|requirement))|"
    r"\banyone (who )?(might be |would be )?interested\b|\bwho might be interested\b|\bare you (still )?(looking|interested)\b|"
    r"\bdo you (still )?need\b|\bavailable (in|from|now|today|q\d)\b|\bdeals? (below|under|above)\b", re.I)
DESK_QUOTE = re.compile(r"\b\d+\s*(racks?|nodes?|systems?|servers?)\b|\$\s?\d|\b\d+\s*w(ee)?k?s?\b|\bfrom signing\b|\blead ?time\b", re.I)
DESK_BUY = re.compile(
    r"\b(client|customer|buyer|end[- ]?user)s? (is |are )?(needs?|looking|wants?|requires?|after|searching)\b|"
    r"\b(we|i) (are|am|'m|'re) (looking|searching|sourcing)\b|\bdo you have\b|\banyone (have|has|with)\b|\bwho has\b|"
    r"\bis the hardware (already )?(bought|purchased|delivered|racked)\b|\b(own|bought|purchased) the hardware\b|"
    r"\byour (ask|asking price|price|rate)\b|\bwhat('s| is) your price\b|\brequests? we receive\b", re.I)
DESK_ASKS_IF_LOOKING = re.compile(r"\bare you (still )?(looking|interested|in the market)\b|\bdo you (still )?need\b|\bstill (looking|interested)\b", re.I)
DESK_ASKS_THEIR_HW = re.compile(r"\bis the hardware\b|\b(own|bought|purchased) the hardware\b|\byour (ask|asking price|price)\b|\bwhat('s| is) your price\b", re.I)
CONTEXT_LINES = 8


def _is_question(text):
    t = (text or "").strip()
    return "?" in t or bool(QUESTION_LEAD.search(t))


def desk_stance(text):
    t = text or ""
    s, b = bool(DESK_SELL.search(t)), bool(DESK_BUY.search(t))
    if s != b:
        return OFFER if s else BID
    if not s and DESK_QUOTE.search(t):
        return OFFER
    return ""


def role_from_lines(lines):
    cues = []
    desk_last, desk_at = "", -99
    for i, ln in enumerate(lines):
        text = (ln.get("text") or "").strip()
        if not text:
            continue
        role = ln.get("role")
        if role == "desk":
            st = desk_stance(text)
            if st:
                desk_last, desk_at = st, i
            if DESK_ASKS_IF_LOOKING.search(text):
                cues.append(dict(ln, side=BID, strength="weak", why="the desk asked whether they are looking for capacity"))
            elif DESK_ASKS_THEIR_HW.search(text):
                cues.append(dict(ln, side=OFFER, strength="weak", why="the desk asked about their hardware or their price"))
            continue
        if role != "them":
            continue
        sell, buy = bool(THEM_SELL.search(text)), bool(THEM_BUY.search(text))
        if sell and not buy:
            cues.append(dict(ln, side=OFFER, strength="strong", why="they say they have the capacity"))
            continue
        if buy and not sell:
            cues.append(dict(ln, side=BID, strength="strong", why="they ask for capacity or speak for a buyer"))
            continue
        if _is_question(text) and CAPACITY_Q.search(text) and desk_last and i - desk_at <= CONTEXT_LINES:
            side = BID if desk_last == OFFER else OFFER
            cues.append(dict(ln, side=side, strength="strong",
                             why=("they ask about capacity the desk offered" if side == BID else
                                  "they ask about the desk's buyer, to place their capacity")))
    pick = next((c for c in reversed(cues) if c["strength"] == "strong"), None) or (cues[-1] if cues else None)
    if not pick:
        return {"side": "", "strength": "", "cue": {}, "cues": []}
    return {"side": pick["side"], "strength": pick["strength"], "cue": _slim(pick), "cues": [_slim(c) for c in cues]}


def _slim(c):
    return {k: c.get(k) for k in ("tag", "side", "strength", "why", "text", "who", "date", "link") if c.get(k) is not None}


LLM_ROLE = {"seller": OFFER, "buyer": BID}


def verdict(order_sides, words, llm_role="", llm_quote=""):
    sides = {norm_side(s) for s in order_sides} - {""}
    llm = LLM_ROLE.get(str(llm_role or "").lower(), "")
    w = words.get("side") or ""
    cue = words.get("cue") or {}
    if not sides:
        return {"state": "unclear", "side": "", "why": "the order has no side on file", "cue": cue}
    if len(sides) > 1:
        return {"state": "unclear", "side": "", "why": "the conversation carries both a request and an offer", "cue": cue}
    side = next(iter(sides))


    if llm == side:
        return {"state": "ok", "side": side, "why": "", "cue": cue}
    if llm:
        by = f"the reading of the whole page: \"{llm_quote[:160]}\"" if llm_quote else "the reading of the whole page"
        if w == llm:
            by += f", and {cue.get('who') or 'their'} own words ({cue.get('why')})"
        return {"state": "conflict", "side": llm, "cue": cue,
                "why": f"Booked as {NAME[side]}, but in the latest messages they are on the {NAME[llm]} ({by})"}

    if not w or w == side:
        return {"state": "ok", "side": side, "why": "", "cue": cue}
    seen = w
    by = f"{cue.get('who') or 'they'}{', ' + cue['date'] if cue.get('date') else ''}: {cue.get('why')}"
    state = "conflict" if words.get("strength") == "strong" else "unclear"
    return {"state": state, "side": seen, "cue": cue,
            "why": f"Booked as {NAME[side]}, but in the latest messages they are on the {NAME[seen]} ({by})"}

"""counter_mcp.py: the Counter as an MCP server, for members.

A member adds it to their own assistant with their company's Counter key:

    claude mcp add --transport http counter https://<counter host>/mcp \\
        --header "Authorization: Bearer bos_..."

and can then ask "what offers match my bids", "post a bid for 256 B300 in Europe", "withdraw O-12".

It sees exactly what the member sees on /b/account and through /api/floor: the shared book as
`view(slug)` returns it (host rows sanitised by is_public / sanitised, members as aliases, only the
member's own matches) and writes through the same code path as /api/floor/order, so offers still wait
for the operator's check and the operator still gets every notice. Mounted by the portal at POST /mcp.
"""
from __future__ import annotations

import floor as X
from mcp_rpc import MCPServer, ToolRefused

KEEP = ("id", "label", "side", "status", "firm", "missing", "sku", "chip", "form_factor", "interconnect", "nodes",
        "gpus", "region", "term_months", "start", "rfs_from", "rfs_to", "price", "price_min", "price_max",
        "currency", "commitment", "specs", "review", "review_note", "updated_at", "mine", "hot")


def _row(o: dict) -> dict:
    return {k: o.get(k) for k in KEEP if o.get(k) not in (None, "", [], False) or (k in ("mine", "firm") and k in o)}


def _filter(rows, a):
    side = str(a.get("side") or "").title().replace("Ask", "Offer")
    chip = str(a.get("chip") or "").upper().strip()
    region = str(a.get("region") or "").strip().lower()
    out = []
    for o in rows:
        if side in ("Bid", "Offer") and o.get("side") != side:
            continue
        if chip and chip not in str(o.get("sku") or "").upper() and chip != str(o.get("chip") or "").upper():
            continue
        if region and region not in str(o.get("region") or "").lower():
            continue
        out.append(o)
    return out


ORDER_PROPS = {
    "side": {"type": "string", "enum": ["Bid", "Offer"]},
    "sku": {"type": "string", "description": "chip, e.g. B300, GB300 NVL72, H200"},
    "nodes": {"type": "number"}, "gpus": {"type": "number"},
    "region": {"type": "string", "description": "region level only: Europe, US, APAC, Middle East…"},
    "term_months": {"type": "number"},
    "rfs_from": {"type": "string", "description": "ready for service from (YYYY-MM or date)"},
    "rfs_to": {"type": "string"},
    "price_min": {"type": "number", "description": "$/GPU-hr"}, "price_max": {"type": "number", "description": "$/GPU-hr"},
    "currency": {"type": "string"}, "interconnect": {"type": "string"}, "form_factor": {"type": "string"},
    "specs": {"type": "string"},
    "commitment": {"type": "string", "enum": X.COMMITMENTS[1:]},
    "principal": {"type": "string", "description": "the end party; never sent as a name, only a salted fingerprint is kept"},
}


def build(host_label: str = "Host") -> MCPServer:
    srv = MCPServer("counter", "1.0.0", title=f"The Counter ({host_label})", instructions=(
        "The Counter: the shared order book of a Brokerage OS network. You act for one member company "
        "(their Counter key). Read the book, the member's own orders and their matches; post, edit and withdraw "
        "the member's orders. Members appear as aliases and the host as its label; the end party is never shown. "
        "Prices are $/GPU-hour. Before you post, edit or withdraw, show the user exactly what will change and get "
        "their OK. Offers wait for the operator's check before others see them."))

    def view(ctx):
        return X.view(ctx["slug"])

    @srv.tool("counter_book", "The shared order book as this member sees it: bids and offers with chip, size, "
              "region, term, RFS, price, firm or indicative. Filter by side, chip, region.",
              {"side": {"type": "string", "enum": ["Bid", "Offer"]}, "chip": {"type": "string"},
               "region": {"type": "string"}})
    def counter_book(a, ctx):
        rows = _filter(view(ctx)["orders"], a)
        return {"count": len(rows), "orders": [_row(o) for o in rows]}

    @srv.tool("my_orders", "This member's own orders on the Counter, with what each still needs to be firm and "
              "whether an offer waits for the operator's check.")
    def my_orders(a, ctx):
        rows = [o for o in view(ctx)["orders"] if o.get("mine")]
        crit = dict(X.CRITERIA)
        for o in rows:
            o["missing"] = [crit.get(m, m) for m in o.get("missing") or []]
        return {"count": len(rows), "orders": [_row(o) for o in rows]}

    @srv.tool("my_matches", "Matches that involve this member's orders: cross (prices meet), near (within 12%) "
              "or open (one side has no price), firm against firm first.")
    def my_matches(a, ctx):
        v = view(ctx)
        by = {o["id"]: o for o in v["orders"]}
        out = []
        for m in v["matches"]:
            out.append(dict(m, bid_order=_row(by.get(m["bid"], {})), offer_order=_row(by.get(m["offer"], {}))))
        return {"count": len(out), "matches": out}

    @srv.tool("reference_prices", "Public reference prices per chip ($/GPU-hr on-demand, 1-year reserved, rental "
              "index, implied forwards) and the term-discount ladder brokers price from.")
    def reference_prices(a, ctx):
        return X.pricing_reference()

    @srv.tool("post_order", "Post a new bid or offer for this member. Region level only. Show the user the order "
              "and get their OK first.", ORDER_PROPS, required=["side", "sku"], read_only=False)
    def post_order(a, ctx):
        return _write(ctx, {k: v for k, v in a.items() if k in ORDER_PROPS})

    @srv.tool("update_order", "Change one of this member's orders (by id). A material change to an offer waits for "
              "the operator's check again. Show the user the change and get their OK first.",
              dict(ORDER_PROPS, id={"type": "string"}), required=["id"], read_only=False)
    def update_order(a, ctx):
        mine = {o["id"]: o for o in view(ctx)["orders"] if o.get("mine")}
        if a.get("id") not in mine:
            raise ToolRefused("not one of your orders; see my_orders")
        cur = dict(mine[a["id"]])
        cur.update({k: v for k, v in a.items() if k in ORDER_PROPS or k == "id"})
        return _write(ctx, cur)

    @srv.tool("withdraw_order", "Withdraw one of this member's orders (by id). Confirm with the user first.",
              {"id": {"type": "string"}}, required=["id"], read_only=False)
    def withdraw_order(a, ctx):
        mine = {o["id"] for o in view(ctx)["orders"] if o.get("mine")}
        if a.get("id") not in mine:
            raise ToolRefused("not one of your orders; see my_orders")
        return _write(ctx, {"id": a["id"], "delete": True})

    def _write(ctx, body):
        code, out = ctx["write"](body)
        if code != 200 or not out.get("ok"):
            raise ToolRefused(out.get("error") or f"refused ({code})")
        o = out.get("order")
        return {"ok": True, "order": _row(o) if o else None,
                "note": "Offers wait for the operator's check before others see them." if o and o.get("review") == "pending" else ""}

    @srv.prompt("work_my_book", "Go through this member's orders and matches and suggest next steps.")
    def work_my_book(a):
        return ("Use the Counter tools. List my orders, say what each still needs to be firm, show my matches "
                "(cross first), and suggest what to do next. Change nothing without asking me.")

    return srv

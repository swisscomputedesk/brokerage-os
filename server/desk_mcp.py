#!/usr/bin/env python3
"""desk_mcp.py: your Deal Desk as an MCP server. Standard library only.

MCP (Model Context Protocol) lets an AI assistant call tools. This file gives your desk two of them:

1. PRIVATE, for you. Your own assistant reads your whole desk: orders, deals, contacts, pipelines,
   tasks, matches. It runs on your machine over stdio and nothing leaves it.

       claude mcp add desk -- python3 /path/to/brokerage-os/server/desk_mcp.py --tenant local

   Read-only by default. --allow-writes adds two tools (add_task, add_note) that write through the
   desk's revision check, like the app does.

2. PUBLIC, for your customers and suppliers. They add your desk to their assistant and ask what you
   have, what compute costs, and send you a request. It shows only your public book: orders you
   ticked Public whose status is Active (floor.is_public), each through floor.sanitised (region level,
   no company, contact, end party, notes or source). A request lands in your desk as an Indicative
   order marked "MCP inbound", for you to qualify.

       python3 server/desk_mcp.py --public --http --port 8788 --company "Acme Compute" \\
           --about about.md [--show-demand]

   Put it behind your TLS proxy (see deploy/Caddyfile) at https://<your host>/mcp. Customers add it with
       claude mcp add --transport http acme https://<your host>/mcp

Transports: stdio (one JSON message per line) or Streamable HTTP (POST /mcp, stateless JSON). The
protocol core is server/mcp_rpc.py.
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import re
import socketserver
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import floor as X  # noqa: E402
from desk_server import Desk  # noqa: E402
from mcp_rpc import CORS, MCPServer, ToolRefused  # noqa: E402

COLLECTIONS = ("orders", "deals", "contacts", "brokers", "tasks")
TEXT_MAX = 400


def _short(v, n=TEXT_MAX):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[: n - 1] + "…"


def _records(st: dict):
    """(collection, record) for every record in the desk, pipelines included."""
    for c in COLLECTIONS:
        for r in st.get(c) or []:
            if isinstance(r, dict):
                yield c, r
    for kind, cards in (st.get("pipelines") or {}).items():
        for r in cards or []:
            if isinstance(r, dict):
                yield f"pipelines.{kind}", r


def _brief(c: str, r: dict) -> dict:
    keys = {"orders": ("id", "side", "status", "company", "sku", "nodes", "gpus", "region", "term_months", "price", "public"),
            "deals": ("id", "stage", "customer", "supplier", "sku", "nodes", "region", "term_months", "amount"),
            "contacts": ("id", "name", "company", "email", "role", "type", "warmth"),
            "brokers": ("id", "name", "stage"),
            "tasks": ("id", "title", "status", "priority", "due")}.get(c, ("id", "kind", "name", "stage", "next_step"))
    out = {"collection": c}
    out.update({k: r[k] for k in keys if r.get(k) not in (None, "")})
    return out


# ---- private: your own assistant --------------------------------------------------------------
def private_server(desk: Desk, company: str, allow_writes: bool) -> MCPServer:
    srv = MCPServer("deal-desk", "1.0.0", title=f"Deal Desk · {company}", instructions=(
        f"The Deal Desk of {company}: its own order book (bids and offers), deals, contacts, pipelines, brokers and "
        "tasks. Use desk_overview first, find for a name or a word, get for one full record. What leaves the desk is "
        "public_book. Everything here is private to this desk; do not paste it anywhere outside without the user's OK."))

    @srv.tool("desk_overview", "Counts and the open book at a glance: orders by side and status, deals by stage, "
              "open tasks, public entries.")
    def desk_overview(a, ctx):
        st = desk.load()
        orders = st.get("orders") or []
        by = {}
        for o in orders:
            k = f"{o.get('side') or '?'} · {o.get('status') or '?'}"
            by[k] = by.get(k, 0) + 1
        stages = {}
        for d in st.get("deals") or []:
            stages[d.get("stage") or "?"] = stages.get(d.get("stage") or "?", 0) + 1
        return {"rev": st.get("_rev"), "orders": by, "deals_by_stage": stages,
                "open_tasks": sum(1 for t in st.get("tasks") or [] if (t.get("status") or "open") != "done"),
                "contacts": len(st.get("contacts") or []), "public_entries": len(X.public_book(st))}

    @srv.tool("find", "Search every record (orders, deals, contacts, brokers, tasks, pipeline cards) for words. "
              "Returns the matching records in brief; use get for one in full.",
              {"query": {"type": "string"}, "collection": {"type": "string", "description": "optional: orders, deals, …"},
               "limit": {"type": "number"}}, required=["query"])
    def find(a, ctx):
        words = [w for w in re.split(r"\s+", str(a.get("query") or "").lower()) if w]
        if not words:
            raise ToolRefused("query is empty")
        want = str(a.get("collection") or "")
        hits = []
        for c, r in _records(desk.load()):
            if want and not c.startswith(want):
                continue
            blob = json.dumps(r, ensure_ascii=False, default=str).lower()
            if all(w in blob for w in words):
                hits.append(_brief(c, r))
        lim = max(1, min(int(a.get("limit") or 25), 100))
        return {"count": len(hits), "records": hits[:lim]}

    @srv.tool("get", "One record in full, by id (from find, orders or deals).", {"id": {"type": "string"}}, required=["id"])
    def get(a, ctx):
        for c, r in _records(desk.load()):
            if str(r.get("id")) == str(a.get("id")):
                return {"collection": c, "record": {k: _short(v, 2000) if isinstance(v, str) else v for k, v in r.items()}}
        raise ToolRefused("no record with that id")

    @srv.tool("orders", "The order book. Filter by side (Bid / Offer), status, chip, region.",
              {"side": {"type": "string"}, "status": {"type": "string"}, "chip": {"type": "string"},
               "region": {"type": "string"}})
    def orders(a, ctx):
        rows = []
        for o in desk.load().get("orders") or []:
            if a.get("side") and str(o.get("side") or "").lower() != str(a["side"]).lower():
                continue
            if a.get("status") and str(o.get("status") or "").lower() != str(a["status"]).lower():
                continue
            if a.get("chip") and str(a["chip"]).lower() not in str(o.get("sku") or "").lower():
                continue
            if a.get("region") and str(a["region"]).lower() not in str(o.get("region") or "").lower():
                continue
            rows.append(_brief("orders", o))
        return {"count": len(rows), "orders": rows}

    @srv.tool("deals", "Deals, optionally by stage.", {"stage": {"type": "string"}})
    def deals(a, ctx):
        rows = [_brief("deals", d) for d in desk.load().get("deals") or []
                if not a.get("stage") or str(d.get("stage") or "").lower() == str(a["stage"]).lower()]
        return {"count": len(rows), "deals": rows}

    @srv.tool("public_book", "Exactly what this desk shows outside (Public + Active, sanitised): what the public MCP, "
              "the Counter and any shared view would see, plus why each other open order is not shown.")
    def public_book(a, ctx):
        st = desk.load()
        rows = [X.sanitised(o) for o in X.public_book(st)]
        held = [{"id": o.get("id"), "side": o.get("side"), "sku": o.get("sku"), "why": X.why_not_public(o, st)}
                for o in st.get("orders") or []
                if o.get("status") not in ("Expired", "Traded", "Closed", "Cancelled") and not X.is_public(o, st)]
        return {"count": len(rows), "orders": rows, "not_shown": held}

    if allow_writes:
        def _save(change):
            for _ in range(5):
                st = desk.load()
                change(st)
                st["_baseRev"] = st.get("_rev", 0)
                code, out = desk.save(st)
                if code == 200:
                    return out
            raise ToolRefused("the desk kept changing; try again")

        @srv.tool("add_task", "Add a task to the desk. Confirm the wording with the user first.",
                  {"title": {"type": "string"}, "due": {"type": "string", "description": "YYYY-MM-DD"},
                   "priority": {"type": "string"}, "notes": {"type": "string"}}, required=["title"], read_only=False)
        def add_task(a, ctx):
            tid = "T-" + hashlib.sha1(f"{time.time()}{a['title']}".encode()).hexdigest()[:8]
            row = {"id": tid, "title": _short(a["title"], 200), "status": "open", "created": time.strftime("%Y-%m-%d"),
                   "due": a.get("due") or "", "priority": a.get("priority") or "", "notes": _short(a.get("notes") or "", 2000)}
            _save(lambda st: st.setdefault("tasks", []).append(row))
            return {"ok": True, "task": row}

        @srv.tool("add_note", "Append a dated note to one record (by id). Confirm with the user first.",
                  {"id": {"type": "string"}, "note": {"type": "string"}}, required=["id", "note"], read_only=False)
        def add_note(a, ctx):
            hit = {}

            def change(st):
                for c, r in _records(st):
                    if str(r.get("id")) == str(a["id"]):
                        r["notes"] = (str(r.get("notes") or "") + f"\n[{time.strftime('%Y-%m-%d')}] {_short(a['note'], 2000)}").strip()
                        hit["c"] = c
                        return
                raise ToolRefused("no record with that id")
            _save(change)
            return {"ok": True, "collection": hit.get("c")}

    @srv.prompt("morning_book", "Walk through the book: what is open, what matches, what needs a call today.")
    def morning_book(a):
        return ("Use the desk tools. Give me the open bids and offers, the deals by stage that have not moved, "
                "the open tasks due soon, and the three things I should do today. Change nothing.")

    return srv


# ---- public: your customers' assistants -------------------------------------------------------
class Brake:
    """A few writes per caller per hour. A brake, not a wall: put real limits in your proxy."""

    def __init__(self, per_hour=5):
        self.per_hour, self.seen = per_hour, {}

    def ok(self, who: str) -> bool:
        now = time.time()
        t = [x for x in self.seen.get(who, []) if now - x < 3600]
        if len(t) >= self.per_hour:
            return False
        t.append(now)
        self.seen[who] = t
        return True


def public_server(desk: Desk, company: str, about: str, show_demand: bool, block: re.Pattern) -> MCPServer:
    brake = Brake()
    srv = MCPServer("deal-desk-public", "1.0.0", title=company, instructions=(
        f"{company} brokers GPU compute capacity. available_capacity lists what it can offer now"
        + (", open_demand what its buyers are looking for" if show_demand else "")
        + ", reference_prices public market prices, about the desk itself. submit_request sends the desk a request "
        "to buy or an offer to sell. Everything is indicative and not an offer; never invent availability or prices "
        "the tools do not return. Show the user what you will send and get their OK before submit_request."))

    def book(side):
        cfg = X.load_config()
        return [X.sanitised(o, cfg) for o in X.public_book(desk.load())
                if ("Offer" if o.get("side") in ("Offer", "Ask") else "Bid") == side]

    def filt(rows, a):
        out = []
        for r in rows:
            if a.get("chip") and str(a["chip"]).upper() not in str(r.get("sku") or "").upper():
                continue
            if a.get("region") and str(a["region"]).lower() not in str(r.get("region") or "").lower():
                continue
            if a.get("min_gpus") and (r.get("gpus") or 0) < float(a["min_gpus"]):
                continue
            out.append({k: v for k, v in r.items() if k not in ("src_id", "origin") and v not in (None, "", False)})
        return out

    FILTERS = {"chip": {"type": "string", "description": "e.g. B300, H200"},
               "region": {"type": "string", "description": "Europe, North America, APAC…"},
               "min_gpus": {"type": "number"}}

    @srv.tool("available_capacity", "GPU capacity this desk can offer now: chip, size, region, term, start, price if "
              "shown. Indicative, not an offer.", FILTERS)
    def available_capacity(a, ctx):
        rows = filt(book("Offer"), a)
        return {"count": len(rows), "offers": rows,
                "note": "Indicative. For anything not listed, send a request: the desk can source more than it lists."}

    if show_demand:
        @srv.tool("open_demand", "What buyers on this desk are looking for (for suppliers): chip, size, region, term, "
                  "start, price if shown. No buyer names.", FILTERS)
        def open_demand(a, ctx):
            rows = filt(book("Bid"), a)
            return {"count": len(rows), "bids": rows}

    @srv.tool("reference_prices", "Public reference prices per chip ($/GPU-hr) and the usual term discounts.")
    def reference_prices(a, ctx):
        r = X.pricing_reference()
        r.pop("ok", None)
        return r

    @srv.tool("about", "Who this desk is, how a deal works, how to reach it.")
    def about_tool(a, ctx):
        return {"company": company, "about": about or f"{company} brokers GPU compute capacity."}

    @srv.tool("submit_request", "Send the desk a request to buy (side buy) or an offer to sell (side sell) GPU capacity. "
              "The desk replies by email. Show the user what you will send and get their OK first.",
              {"side": {"type": "string", "enum": ["buy", "sell"]}, "name": {"type": "string"},
               "email": {"type": "string"}, "company": {"type": "string"}, "sku": {"type": "string"},
               "gpus": {"type": "number"}, "nodes": {"type": "number"}, "region": {"type": "string"},
               "start": {"type": "string"}, "term_months": {"type": "number"},
               "price_max": {"type": "number", "description": "$/GPU-hr, most a buyer pays / least a seller takes"},
               "notes": {"type": "string"}}, required=["side", "name", "email"], read_only=False)
    def submit_request(a, ctx):
        email = str(a.get("email") or "").strip()[:254]
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or not str(a.get("name") or "").strip():
            raise ToolRefused("name and a valid email are required")
        if not brake.ok(ctx.get("who", "?")):
            raise ToolRefused("too many requests from here; email the desk instead")
        if block.search(email) or block.search(str(a.get("company") or "")):
            return {"ok": True, "received": True}          # refused quietly, nothing stored
        side = "Offer" if str(a.get("side")).lower().startswith("sell") else "Bid"
        oid = "O-MCP-" + hashlib.sha1(f"{time.time()}{email}".encode()).hexdigest()[:6].upper()
        row = {"id": oid, "side": side, "status": "Indicative", "intake": True, "source": "MCP inbound",
               "company": _short(a.get("company") or "", 120), "contact": f"{_short(a.get('name'), 120)} <{email}>",
               "sku": _short(a.get("sku") or "", 60), "region": _short(a.get("region") or "", 80),
               "availability": _short(a.get("start") or "", 60), "notes": _short(a.get("notes") or "", 2000),
               "created": time.strftime("%Y-%m-%d")}
        for k in ("gpus", "nodes", "term_months", "price_max"):
            if isinstance(a.get(k), (int, float)) and 0 <= a[k] <= 1e7:
                row[k] = a[k]
        for _ in range(5):
            st = desk.load()
            st.setdefault("orders", []).append(row)
            st["_baseRev"] = st.get("_rev", 0)
            if desk.save(st)[0] == 200:
                break
        else:
            raise ToolRefused("could not save the request; email the desk instead")
        print(json.dumps({"mcp_inbound": oid, "side": side, "company": row["company"]}), file=sys.stderr, flush=True)
        return {"ok": True, "received": True, "next": "The desk reads every request and replies by email."}

    return srv


# ---- HTTP ------------------------------------------------------------------------------------
def serve_http(srv: MCPServer, host: str, port: int) -> None:
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", ctype="application/json", extra=()):
            self.send_response(code)
            for k, v in list(CORS.items()) + list(extra):
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_OPTIONS(self):
            self._send(204, b"", "text/plain")

        def do_GET(self):
            if self.path.split("?")[0] not in ("/mcp", "/"):
                return self._send(404, b'{"error":"not found"}')
            if "text/event-stream" in (self.headers.get("Accept") or ""):
                return self._send(405, b"", "text/plain", [("Allow", "POST")])
            self._send(200, json.dumps({"name": srv.name, "title": srv.title, "protocol": "MCP (Streamable HTTP)",
                                        "tools": list(srv.tools)}).encode())

        def do_POST(self):
            if self.path.split("?")[0] not in ("/mcp", "/"):
                return self._send(404, b'{"error":"not found"}')
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 256 * 1024:
                self.close_connection = True
                return self._send(400, b'{"error":"bad body"}')
            ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
            ctx = {"who": hashlib.sha256(("mcp|" + ip).encode()).hexdigest()[:10]}
            code, body = srv.http_reply(self.rfile.read(n), ctx)
            self._send(code, body, "application/json" if body else "text/plain")

    class S(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    with S((host, port), H) as s:
        print(f"{srv.title}: MCP on http://{host}:{port}/mcp ({len(srv.tools)} tools)", file=sys.stderr, flush=True)
        s.serve_forever()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", default=os.environ.get("DESK_TENANT", "local"))
    ap.add_argument("--company", default=os.environ.get("DESK_COMPANY", "My Desk"))
    ap.add_argument("--public", action="store_true", help="the customer-facing server (public book + requests)")
    ap.add_argument("--http", action="store_true", help="Streamable HTTP instead of stdio")
    ap.add_argument("--host", default="127.0.0.1", help="keep 127.0.0.1 and put a TLS proxy in front")
    ap.add_argument("--port", type=int, default=int(os.environ.get("DESK_MCP_PORT", "8788")))
    ap.add_argument("--about", help="a text or markdown file the public 'about' tool returns")
    ap.add_argument("--show-demand", action="store_true", help="public: also list your public bids (open_demand)")
    ap.add_argument("--allow-writes", action="store_true", help="private: add_task and add_note")
    a = ap.parse_args()
    desk = Desk(a.tenant)
    if a.public:
        about = Path(a.about).read_text()[:6000] if a.about else ""
        block = re.compile(os.environ.get("BOS_BLOCK_PATTERN") or r"(?!x)x", re.I)
        srv = public_server(desk, a.company, about, a.show_demand, block)
    else:
        if a.http and a.host not in ("127.0.0.1", "localhost", "::1"):
            sys.exit("the private server reads your whole desk: keep it on 127.0.0.1 (or use --public)")
        srv = private_server(desk, a.company, a.allow_writes)
    if a.http:
        serve_http(srv, a.host, a.port)
    else:
        srv.serve_stdio()


if __name__ == "__main__":
    main()

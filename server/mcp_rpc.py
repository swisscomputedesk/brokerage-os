"""mcp_rpc.py: a small Model Context Protocol server core, standard library only.

MCP lets an AI assistant (Claude Code, Claude, Cursor, any MCP client) call your tools. This module
speaks the protocol (JSON-RPC 2.0) over the two standard transports:

  * stdio            one JSON message per line on stdin / stdout (a local tool for your own assistant)
  * Streamable HTTP  POST one message or a batch, get application/json back. Stateless: no session
                     id and no event stream, which the spec allows. Mount `http_reply()` in any server.

Register tools with a decorator and an input schema:

    srv = MCPServer("my-desk", "1.0.0", instructions="What this server is for.")

    @srv.tool("open_orders", "Open bids and offers.", {"side": {"type": "string"}}, read_only=True)
    def open_orders(args, ctx):
        return {...}                      # any JSON value; becomes text + structuredContent

    srv.serve_stdio()                     # or: code, body = srv.http_reply(raw_bytes, ctx)

A tool raises ToolRefused("message") to say no to the caller (shown to the model as an error result);
any other exception becomes a generic error, and the detail stays in the server log.
"""
from __future__ import annotations

import json
import sys
import time
import traceback

VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
DEFAULT_VERSION = "2025-06-18"


class ToolRefused(Exception):
    """Raised by a tool to refuse a call with a message the caller may see."""


class MCPServer:
    def __init__(self, name: str, version: str, instructions: str = "", title: str = "", log=None):
        self.name, self.version, self.instructions, self.title = name, version, instructions, title or name
        self.tools: dict = {}
        self.prompts: dict = {}
        self.log = log or (lambda rec: print(json.dumps(rec), file=sys.stderr, flush=True))

    # ---- registration ------------------------------------------------------------------------
    def tool(self, name: str, description: str, properties: dict | None = None, required=None,
             read_only: bool = True, title: str = ""):
        def deco(fn):
            schema = {"type": "object", "properties": properties or {}}
            if required:
                schema["required"] = list(required)
            self.tools[name] = {
                "spec": {"name": name, "title": title or name.replace("_", " ").capitalize(),
                         "description": description, "inputSchema": schema,
                         "annotations": {"readOnlyHint": read_only, "destructiveHint": False,
                                         "idempotentHint": read_only, "openWorldHint": False}},
                "fn": fn}
            return fn
        return deco

    def prompt(self, name: str, description: str, arguments: list | None = None):
        def deco(fn):
            self.prompts[name] = {"spec": {"name": name, "description": description, "arguments": arguments or []},
                                  "fn": fn}
            return fn
        return deco

    # ---- protocol ----------------------------------------------------------------------------
    def handle(self, msg, ctx: dict | None = None):
        """One JSON-RPC message in, one response out (None for a notification)."""
        ctx = ctx if ctx is not None else {}
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
        mid, method, p = msg.get("id"), msg["method"], msg.get("params") or {}
        note = "id" not in msg
        if method == "initialize":
            v = p.get("protocolVersion")
            ctx["client"] = (p.get("clientInfo") or {}).get("name", "")
            return _ok(mid, {"protocolVersion": v if v in VERSIONS else DEFAULT_VERSION,
                             "capabilities": {"tools": {"listChanged": False}, "prompts": {"listChanged": False}},
                             "serverInfo": {"name": self.name, "title": self.title, "version": self.version},
                             "instructions": self.instructions})
        if method == "ping":
            return None if note else _ok(mid, {})
        if method == "tools/list":
            return _ok(mid, {"tools": [t["spec"] for t in self.tools.values()]})
        if method == "tools/call":
            t = self.tools.get(p.get("name"))
            if not t:
                return _err(mid, -32602, f"unknown tool: {p.get('name')}")
            t0 = time.time()
            try:
                out = t["fn"](p.get("arguments") or {}, ctx)
                self._log(ctx, p["name"], "ok", t0)
                return _ok(mid, {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, default=str, indent=1)}],
                                 "structuredContent": out if isinstance(out, dict) else {"result": out},
                                 "isError": False})
            except ToolRefused as e:
                self._log(ctx, p["name"], "refused", t0, str(e))
                return _ok(mid, {"content": [{"type": "text", "text": str(e)}], "isError": True})
            except Exception as e:  # noqa: BLE001
                self._log(ctx, p["name"], "error", t0, f"{type(e).__name__}: {e}")
                traceback.print_exc(file=sys.stderr)
                return _ok(mid, {"content": [{"type": "text", "text": "internal error"}], "isError": True})
        if method == "prompts/list":
            return _ok(mid, {"prompts": [x["spec"] for x in self.prompts.values()]})
        if method == "prompts/get":
            pr = self.prompts.get(p.get("name"))
            if not pr:
                return _err(mid, -32602, "unknown prompt")
            return _ok(mid, {"description": pr["spec"]["description"],
                             "messages": [{"role": "user", "content": {"type": "text",
                                                                       "text": pr["fn"](p.get("arguments") or {})}}]})
        if method in ("resources/list", "resources/templates/list"):
            return _ok(mid, {"resources": []} if method == "resources/list" else {"resourceTemplates": []})
        if note or method.startswith("notifications/"):
            return None
        return _err(mid, -32601, f"method not found: {method}")

    def _log(self, ctx, tool, outcome, t0, detail=""):
        rec = {"mcp": tool, "outcome": outcome, "ms": int((time.time() - t0) * 1000),
               "who": ctx.get("who", ""), "client": ctx.get("client", "")}
        if detail:
            rec["detail"] = detail[:200]
        try:
            self.log(rec)
        except Exception:  # noqa: BLE001
            pass

    # ---- transports --------------------------------------------------------------------------
    def http_reply(self, raw: bytes, ctx: dict | None = None) -> tuple[int, bytes]:
        """Streamable HTTP, stateless: the body of one POST in, (status, JSON body) out.
        202 with an empty body when the POST held only notifications."""
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            return 400, json.dumps(_err(None, -32700, "parse error")).encode()
        ctx = ctx if ctx is not None else {}
        msgs = body[:20] if isinstance(body, list) else [body]
        out = [r for r in (self.handle(m, ctx) for m in msgs) if r is not None]
        if not out:
            return 202, b""
        return 200, json.dumps(out if isinstance(body, list) else out[0], ensure_ascii=False, default=str).encode()

    def serve_stdio(self, ctx: dict | None = None) -> None:
        ctx = ctx if ctx is not None else {"who": "stdio"}
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                _write(_err(None, -32700, "parse error"))
                continue
            if isinstance(msg, list):
                out = [r for r in (self.handle(m, ctx) for m in msg) if r is not None]
                if out:
                    _write(out)
            else:
                r = self.handle(msg, ctx)
                if r is not None:
                    _write(r)


CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Accept, Authorization, Mcp-Session-Id, Mcp-Protocol-Version"}


def _write(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}

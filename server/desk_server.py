#!/usr/bin/env python3
"""desk_server.py: your Deal Desk, on your own machine.

Serves the desk app and keeps the desk on this machine, with revision checks and backups.
Standard library only. Put it next to your own systems (mail, chat, notes, agents): it is yours.

  Your Deal Desk, connected to a Counter (the shared OTC desk of your network):
      python3 server/desk_server.py --company "Acme Compute" \\
          --counter https://counter.example.com --key bos_xxxxxxxx

  Your Deal Desk with a Counter of its own on this machine (to try it, or to run one for others):
      python3 server/desk_server.py --company "Acme Compute" [--example-data]

What leaves this machine: only with --counter, and only the bids and offers you sync. The app
strips the end party (it sends a salted fingerprint), your notes and the exact location before an
order is sent, and this server drops every field not in SHARED. Contacts, deals, CRM imports and
everything else stay in $BOS_DATA.

Data lives in $BOS_DATA (default ~/brokerage-os-data): desks/<tenant>/state.json plus backups,
and floor/ when the Counter runs on this machine.
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import felix_page as FX  # noqa: E402
import floor as X  # noqa: E402

REPO = HERE.parent
APP = REPO / "app"
DATA = Path(os.environ.get("BOS_DATA", Path.home() / "brokerage-os-data"))
MAX_BODY = 32 * 1024 * 1024
KEEP_BACKUPS = 50
APP_ROUTES = {"tasks", "supplier", "customer", "crm", "book", "deals", "contacts", "crmoverview", "brokers",
              "market", "archive", "economics", "counter", "exchange", "floor", "pricing", "supply", "demand", "felix"}
FLOOR_READ = {"/api/floor", "/api/counter", "/api/exchange"}
FLOOR_WRITE = {"/api/floor/order", "/api/counter/order", "/api/exchange/order"}
FEED = {"/api/pricing", "/assets/market_metrics.json", "/assets/market_history.jsonl"}
# the only fields an order may carry to a remote Counter
SHARED = {"id", "delete", "side", "sku", "chip", "nodes", "gpus", "region", "term_months", "start", "price",
          "price_min", "price_max", "currency", "rfs_from", "rfs_to", "form_factor", "interconnect", "specs",
          "commitment", "principal_fp", "status"}
LOCK = threading.Lock()


class Desk:
    def __init__(self, tenant: str):
        self.dir = DATA / "desks" / tenant
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "backups").mkdir(exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.file = self.dir / "state.json"

    def load(self) -> dict:
        try:
            return json.loads(self.file.read_text())
        except FileNotFoundError:
            return {"_rev": 0}

    def save(self, body: dict) -> tuple[int, dict]:
        with LOCK:
            cur = self.load()
            rev = int(cur.get("_rev") or 0)
            base = body.pop("_baseRev", None)
            if base is not None and int(base) < rev:
                return 409, {"ok": False, "error": "stale", "rev": rev, "state": cur}
            if self.file.exists():
                bk = self.dir / "backups" / f"state-{time.strftime('%Y%m%d-%H%M%S')}-r{rev}.json"
                bk.write_bytes(self.file.read_bytes())
                for old in sorted((self.dir / "backups").glob("state-*.json"))[:-KEEP_BACKUPS]:
                    old.unlink()
            body["_rev"] = rev + 1
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps(body))
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.file)
            return 200, {"ok": True, "rev": rev + 1}


class RemoteFloor:
    """Talks to a remote Counter with this company's Counter key."""

    def __init__(self, url: str, key: str):
        self.url, self.key = url.rstrip("/"), key

    def call(self, path: str, body: dict | None = None) -> tuple[int, bytes]:
        data = None
        if body is not None:
            data = json.dumps({k: v for k, v in body.items() if k in SHARED}).encode()
        req = urllib.request.Request(self.url + path, data=data, method="POST" if data is not None else "GET")
        req.add_header("Authorization", "Bearer " + self.key)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except Exception as e:
            return 502, json.dumps({"ok": False, "error": f"Counter not reachable: {type(e).__name__}"}).encode()


def make_handler(desk: Desk, info: dict, remote: RemoteFloor | None):
    class H(http.server.BaseHTTPRequestHandler):
        server_version = "BrokerageOS"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json", extra=()):
            b = body if isinstance(body, bytes) else body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b)

        def _json(self, code, obj):
            return self._send(code, json.dumps(obj))

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ValueError("too large")
            return json.loads(self.rfile.read(n) or b"{}")

        def _same_origin(self) -> bool:
            # refuse cross-site writes: browsers send Sec-Fetch-Site and Origin on POST
            if (self.headers.get("Sec-Fetch-Site") or "") == "cross-site":
                return False
            o = self.headers.get("Origin")
            return not o or o.split("://", 1)[-1] == (self.headers.get("Host") or "")

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            p = self.path.split("?", 1)[0]
            if p == "/api/health":
                return self._json(200, {"ok": True, "rev": desk.load().get("_rev", 0)})
            if p == "/api/state":
                return self._json(200, desk.load())
            if p == "/seed.json":
                return self._json(200, {})
            if p in FLOOR_READ:
                if remote:
                    code, b = remote.call("/api/floor")
                    return self._send(code, b)
                return self._json(200, X.view(info["tenant"]))
            if p in FEED and remote:
                code, b = remote.call(p)
                return self._send(code, b)
            if p == "/api/pricing":
                return self._json(200, X.pricing_reference())
            if p in ("/assets/market_metrics.json", "/assets/market_history.jsonl"):
                m, h = X.market_files()
                return self._send(200, m if p.endswith(".json") else h)
            if p == "/api/felix":
                return self._json(200, FX.inbox())
            if p.startswith("/api/"):
                return self._json(404, {"ok": False, "error": "not here"})
            if p in ("/", "/index.html") or p.strip("/") in APP_ROUTES:
                html = (APP / "index.html").read_bytes()
                tag = "<script>window.BROKER=" + json.dumps(info).replace("<", "\\u003c") + ";</script>"
                html = html.replace(b"<head>", b"<head>" + tag.encode(), 1)
                return self._send(200, html, "text/html; charset=utf-8", [("Cache-Control", "no-store")])
            f = (APP / p.lstrip("/")).resolve()
            if not str(f).startswith(str(APP.resolve()) + "/") or not f.is_file() or "/parts/" in str(f):
                return self._send(404, "not found", "text/plain")
            ctype = {".js": "application/javascript", ".json": "application/json", ".svg": "image/svg+xml",
                     ".png": "image/png", ".ico": "image/x-icon", ".css": "text/css"}.get(f.suffix, "application/octet-stream")
            return self._send(200, f.read_bytes(), ctype)

        def do_POST(self):
            p = self.path.split("?", 1)[0]
            if not self._same_origin():
                return self._json(403, {"ok": False, "error": "same-site requests only"})
            try:
                body = self._body()
            except Exception:
                return self._json(400, {"ok": False, "error": "bad request"})
            if p == "/api/state":
                code, out = desk.save(body)
                return self._json(code, out)
            if p in FX.POST:
                return self._json(*FX.POST[p](body))
            if p in FLOOR_WRITE:
                if remote:
                    code, b = remote.call("/api/floor/order", body)
                    return self._send(code, b)
                try:
                    if body.get("delete") and body.get("id"):
                        X.delete_order(info["tenant"], str(body["id"]))
                        return self._json(200, {"ok": True})
                    if body.get("id"):
                        return self._json(200, {"ok": True, "order": X.update_order(info["tenant"], str(body["id"]), body)})
                    return self._json(200, {"ok": True, "order": X.add_order(info["tenant"], info["company"], info["email"], body, info.get("kind", "broker"))})
                except PermissionError as e:
                    return self._json(403, {"ok": False, "error": str(e)})
                except (ValueError, KeyError) as e:
                    return self._json(400, {"ok": False, "error": str(e)})
            return self._json(404, {"ok": False, "error": "not here"})

    return H


def seed_examples() -> None:
    """Made-up orders from made-up members so a Counter on this machine is not empty. All marked Example."""
    path = REPO / "examples" / "floor-orders.json"
    cur = X.view(None, admin=True)
    if any(str(o.get("company", "")).startswith("Example:") for o in cur.get("orders", [])):
        return
    for row in json.loads(path.read_text()):
        X.add_order(row["tenant"], row["company"], "example@example.com", row["order"], row.get("kind", "broker"))
    print("example orders loaded on the local Counter (all made up, marked Example)")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=int(os.environ.get("DESK_PORT", "8787")))
    ap.add_argument("--host", default="127.0.0.1", help="keep 127.0.0.1 unless a TLS proxy with auth sits in front")
    ap.add_argument("--tenant", default=os.environ.get("DESK_TENANT", "local"))
    ap.add_argument("--company", default=os.environ.get("DESK_COMPANY", "My Desk"))
    ap.add_argument("--counter", "--floor", dest="counter",
                    default=os.environ.get("BOS_COUNTER_URL") or os.environ.get("BOS_FLOOR_URL", ""),
                    help="URL of your network's Counter")
    ap.add_argument("--key", default=os.environ.get("BOS_COUNTER_KEY") or os.environ.get("BOS_FLOOR_KEY", ""),
                    help="your Counter key (a company admin issues it on the Counter account page)")
    ap.add_argument("--example-data", action="store_true", help="put made-up orders on a Counter on this machine")
    a = ap.parse_args()
    if not (APP / "index.html").exists():
        sys.exit("app/index.html is missing: run  python3 scripts/build_app.py  first")
    if a.counter and not a.key:
        sys.exit("--counter needs --key (a company admin issues one on the Counter account page)")
    remote = RemoteFloor(a.counter, a.key) if a.counter else None
    info = {"tenant": a.tenant, "company": a.company, "email": "local", "role": "admin", "kind": "broker",
            "host_label": os.environ.get("HOST_LABEL", "Host"), "storage": "server", "felix": FX.on()}
    if remote:
        info["counter_url"] = remote.url
        code, b = remote.call("/api/floor")
        if code == 200:
            try:
                info["host_label"] = json.loads(b).get("host_label") or info["host_label"]
            except Exception:
                pass
            print("Counter connected", flush=True)
        else:
            print(f"Counter answered {code}: check --counter and --key", flush=True)
    if a.example_data and not remote:
        seed_examples()
    with Server((a.host, a.port), make_handler(Desk(a.tenant), info, remote)) as s:
        where = f"Counter {a.counter}" if remote else "Counter on this machine"
        print(f"Deal Desk '{a.company}' on http://{a.host}:{a.port}  (data in {DATA / 'desks' / a.tenant}, {where})", flush=True)
        s.serve_forever()


if __name__ == "__main__":
    main()

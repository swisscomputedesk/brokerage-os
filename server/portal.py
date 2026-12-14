#!/usr/bin/env python3
"""portal.py: accounts and the Counter for a Brokerage OS network.

Every member runs their own Deal Desk (server/desk_server.py) on their own machine. This server never
holds a member desk. It does sign-in, approval, team access and the Counter: the shared order book
that members sync bids and offers to, where matches are found.

Runs on 127.0.0.1:$BROKER_PORTAL_PORT (default 8791) behind a TLS reverse proxy (see deploy/Caddyfile).

  /b/login                  Google sign-in (Google Identity Services, ID token verified server-side)
  /b/setup                  set up your company; every company waits for the operator's approval
  /b/account                alias, the Counter at a glance, connect your desk, Counter key, team
  /b/logout
  /api/floor (/api/counter) the Counter as this member sees it (Bearer Counter key or session)
  /api/floor/order          sync, edit, withdraw an order
  /api/pricing              reference prices
  /api/state                410: member desks are never on this server
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import http.server
import json
import os
import re
import secrets
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as R  # noqa: E402
import floor as X  # noqa: E402
import counter_mcp as CM  # noqa: E402
from mcp_rpc import CORS as MCP_CORS  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
APP = REPO / "app"
CLIENT_ID = os.environ.get("BOS_GOOGLE_CLIENT_ID", "").strip()
OPERATORS = {e.strip().lower() for e in os.environ.get("BOS_OPERATORS", "").split(",") if e.strip()}
SECRET_FILE = R.ROOT / "secret"
COOKIE = "bos_session"
INVITE_COOKIE = "bos_invite"
TTL = 14 * 24 * 3600
PORT = int(os.environ.get("BROKER_PORTAL_PORT", "8791"))
HOST_LABEL = os.environ.get("HOST_LABEL", "Host")
FLOOR_PATHS = {"/api/floor", "/api/floor/order", "/api/counter", "/api/counter/order",
               "/api/exchange", "/api/exchange/order"}
FEED_PATHS = {"/api/pricing", "/assets/market_metrics.json", "/assets/market_history.jsonl"}
REPO_URL = os.environ.get("BOS_REPO_URL", "https://github.com/swisscomputedesk/brokerage-os")
DOCS_URL = os.environ.get("BOS_DOCS_URL", "https://github.com/swisscomputedesk/brokerage-os")
COUNTER_URL = os.environ.get("BOS_COUNTER_URL", "https://counter.example.com")
MAX_BODY = 16 * 1024 * 1024
PUBLIC_FILES = {"/favicon.ico", "/favicon.svg", "/favicon-16.png", "/favicon-32.png", "/favicon-48.png",
                "/favicon-64.png", "/apple-touch-icon.png", "/icon-192.png", "/icon-512.png"}
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "content-length", "host"}


def _secret() -> bytes:
    if not SECRET_FILE.exists():
        SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        SECRET_FILE.write_text(secrets.token_hex(32))
        SECRET_FILE.chmod(0o600)
    return SECRET_FILE.read_text().strip().encode()


SECRET = _secret()


def _b64(b): return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
def _ub64(s): return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mint(email: str) -> str:
    payload = f"{email.lower()}|{int(time.time()) + TTL}".encode()
    return _b64(payload) + "." + _b64(hmac.new(SECRET, payload, hashlib.sha256).digest())


def verify(tok: str):
    try:
        p, s = tok.split(".", 1)
        payload = _ub64(p)
        if not hmac.compare_digest(_ub64(s), hmac.new(SECRET, payload, hashlib.sha256).digest()):
            return None
        email, exp = payload.decode().split("|")
        if int(exp) < time.time() or R.blocked(email):
            return None
        return email
    except Exception:
        return None


def verify_google(id_token: str):
    if not CLIENT_ID:
        return None, "sign-in is not configured"
    try:
        url = "https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(id_token)
        with urllib.request.urlopen(url, timeout=10) as r:
            c = json.loads(r.read().decode())
    except Exception:
        return None, "invalid token"
    if c.get("aud") != CLIENT_ID:
        return None, "wrong audience"
    if c.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        return None, "wrong issuer"
    if str(c.get("email_verified")).lower() != "true":
        return None, "email not verified"
    return (c.get("email") or "").lower(), None


# ---- pages -------------------------------------------------------------------------------------
CSS = """
:root{--bg:#FCFDFD;--surface:#FFF;--border:#E2E7EA;--text:#14181B;--ink:#0B0C0D;--muted:#5C666D;--faint:#93A0A8;
--accent:#2F6E8F;--lake:#6FA6C9;--err:#C1497A;--ok:#2C8A5E;--radius:15px;
--shadow:0 1px 2px rgba(11,12,13,.05),0 8px 28px rgba(11,12,13,.06);
--sans:'Geist','Inter',system-ui,-apple-system,'Segoe UI',Roboto,Arial,sans-serif;--mono:'Geist Mono',ui-monospace,Menlo,monospace}
*{box-sizing:border-box}html,body{min-height:100%}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--sans);-webkit-font-smoothing:antialiased;
display:flex;align-items:center;justify-content:center;padding:32px 20px}
.card{width:100%;max-width:__W__px;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);
box-shadow:var(--shadow);padding:34px 34px 26px}
.logo{display:block;height:28px;width:auto;margin-bottom:30px}
.eyebrow{font-family:var(--mono);font-size:11px;letter-spacing:2px;text-transform:uppercase;color:var(--accent);margin:0 0 10px}
h1{font-size:25px;font-weight:600;letter-spacing:-.02em;line-height:1.15;margin:0 0 10px;color:var(--ink)}
p{color:var(--muted);font-size:15px;line-height:1.5;margin:0 0 22px}
label{display:block;font-size:12px;font-weight:600;color:var(--muted);margin:14px 0 5px;text-transform:uppercase;letter-spacing:.5px}
input,textarea,select{width:100%;font:inherit;font-size:15px;padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:#fff;color:var(--text)}
textarea{min-height:64px;resize:vertical}
.row{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.btn{display:inline-block;margin-top:22px;background:var(--ink);color:#fff;border:0;border-radius:10px;padding:11px 18px;font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
.btn.sec{background:#fff;color:var(--ink);border:1px solid var(--border)}
.btn:disabled{opacity:.5;cursor:default}
.msg{margin-top:14px;font-size:14px;color:var(--err);min-height:1.2em}
.ok{color:var(--ok)}
.check{display:flex;gap:10px;align-items:flex-start;margin-top:18px;font-size:13.5px;color:var(--muted);line-height:1.45}
.check input{width:auto;margin-top:3px}
.foot{margin-top:24px;padding-top:14px;border-top:1px solid var(--border);display:flex;align-items:center;gap:8px;
font-family:var(--mono);font-size:11px;letter-spacing:1.5px;text-transform:uppercase;color:var(--faint)}
.foot i{width:14px;height:2px;background:var(--lake);display:inline-block}
ul.feat{margin:0 0 22px;padding-left:18px;color:var(--muted);font-size:14px;line-height:1.7}
table{width:100%;border-collapse:collapse;font-size:14px;margin-top:8px}td,th{text-align:left;padding:8px 6px;border-bottom:1px solid var(--border)}
th{font-size:11px;text-transform:uppercase;letter-spacing:.6px;color:var(--faint);font-weight:600}
.x{color:var(--err);cursor:pointer;background:none;border:0;font:inherit}
.spin{width:18px;height:18px;border:2px solid var(--border);border-top-color:var(--accent);border-radius:50%;display:inline-block;
animation:s 0.9s linear infinite;vertical-align:-4px;margin-right:8px}@keyframes s{to{transform:rotate(360deg)}}
a{color:var(--accent)}
"""


def page(title: str, body: str, width: int = 440, head: str = "") -> str:
    return f"""<!DOCTYPE html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>{html.escape(title)}</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%23111'/%3E%3Ctext x='16' y='22' font-family='Arial' font-size='18' font-weight='700' fill='%23fff' text-anchor='middle'%3EC%3C/text%3E%3C/svg%3E"><meta name="theme-color" content="#FCFDFD">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600&family=Geist+Mono:wght@400&display=swap">
{head}<style>{CSS.replace('__W__', str(width))}</style></head><body><main class=card>
<div class=logo style="font-weight:600;font-size:20px;height:auto;letter-spacing:-.01em">Counter</div>
{body}
<div class=foot><i></i>Counter</div></main></body></html>"""


def login_page(msg: str = "", invite: str = "") -> str:
    inv_note = ("<p class=ok style='margin:-8px 0 18px;font-size:14px'>Invite link recognised. "
                "Set up your company and we take it from there.</p>") if invite else ""
    body = f"""<div class=eyebrow>Counter</div><h1>Sign in</h1>
<p>You run your own Deal Desk with your own systems.
The Counter is the shared desk where members sync bids and offers, find matches and align on deals.
We never touch your data.</p>{inv_note}
<div id=gbtn style="min-height:44px"></div><div class=msg id=msg>{html.escape(msg)}</div>
<script>
function onCred(r){{fetch('/b/auth',{{method:'POST',headers:{{'Content-Type':'application/json'}},
 body:JSON.stringify({{credential:r.credential}})}}).then(x=>x.json()).then(d=>{{
 if(d.ok) location.href=d.next||'/'; else document.getElementById('msg').textContent=d.error||'Sign in failed.';}})
 .catch(()=>{{document.getElementById('msg').textContent='Sign in failed. Try again.';}});}}
window.onload=function(){{var cid={json.dumps(CLIENT_ID)};if(!cid)return;
 google.accounts.id.initialize({{client_id:cid,callback:onCred}});
 google.accounts.id.renderButton(document.getElementById('gbtn'),{{theme:'outline',size:'large',text:'continue_with',width:340,locale:'en'}});}};
</script>"""
    return page("Counter · Sign in", body, head='<script src="https://accounts.google.com/gsi/client?hl=en" async defer></script>')


def setup_page(email: str, invite: bool) -> str:
    note = ("Your invite link is applied. " if invite else "") + \
        "We approve every new company. You get in as soon as that is done."
    body = f"""<div class=eyebrow>Counter · Step 2 of 2</div><h1>Set up your company</h1>
<p>Signed in as <b>{html.escape(email)}</b>. {note}</p>
<form id=f autocomplete=on>
<label>Company name</label><input name=name required maxlength=80 placeholder="Acme Compute Partners">
<label>You are</label><select name=kind><option value=broker>A broker / co-broker</option>
<option value=supplier>A supplier (capacity owner, neocloud, data center)</option>
<option value=customer>A customer (buying compute)</option></select>
<div class=row><div><label>Website</label><input name=website placeholder="acme.com"></div>
<div><label>Country</label><input name=country placeholder="Switzerland"></div></div>
<div class=row><div><label>Your role</label><input name=your_role placeholder="Managing Partner"></div>
<div><label>Phone (optional)</label><input name=phone></div></div>
<label>What you broker</label><textarea name=focus placeholder="B300 / H200 capacity, 6-36 month terms, US and Europe"></textarea>
<label class=check style="text-transform:none;letter-spacing:0;font-weight:400"><input type=checkbox name=terms required>
<span>What I see on the Counter stays with me. I use it to work deals on this network and I don't go around
the operator to a counterparty it introduces. Orders on the Counter are indicative until they are firm, never binding offers.</span></label>
<button class=btn id=go type=submit>Create company</button><a class="btn sec" href="/b/logout" style="margin-left:8px">Sign out</a>
<div class=msg id=msg></div></form>
<script>
document.getElementById('f').onsubmit=function(e){{e.preventDefault();var b=document.getElementById('go');b.disabled=true;
 var fd=Object.fromEntries(new FormData(e.target).entries());
 fetch('/b/setup',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(fd)}})
 .then(r=>r.json()).then(d=>{{if(d.ok) location.href=d.next; else {{b.disabled=false;document.getElementById('msg').textContent=d.error||'Could not create the company.';}}}})
 .catch(()=>{{b.disabled=false;document.getElementById('msg').textContent='Network error. Try again.';}});}};
</script>"""
    return page("Counter · Set up your company", body, 520)


def wait_page(comp: dict) -> str:
    st = comp.get("status")
    if st == "pending":
        body = f"""<div class=eyebrow>Counter</div><h1>Almost there</h1>
<p><b>{html.escape(comp['name'])}</b> is registered. We look at every new company before it gets
access. This page moves on by itself once you are in.</p>
<p style="font-size:14px">Meanwhile: <a href="{DOCS_URL}" target=_blank rel=noopener>read the Counter docs</a>.</p>
<a class="btn sec" href="/b/logout">Sign out</a>
<script>setInterval(function(){{fetch('/b/api/me',{{cache:'no-store'}}).then(r=>r.json()).then(d=>{{
 if(d.status==='active') location.href='/b/account';}}).catch(()=>{{}});}},15000);</script>"""
        return page("Counter · Waiting for approval", body)
    if st == "suspended":
        body = f"""<div class=eyebrow>Counter</div><h1>Access paused</h1>
<p>Access for <b>{html.escape(comp['name'])}</b> is paused. Reply to your desk contact.</p>
<a class="btn sec" href="/b/logout">Sign out</a>"""
        return page("Counter · Paused", body)
    body = f"""<div class=eyebrow>Counter</div><h1>One moment</h1>
<p>We are setting up <b>{html.escape(comp['name'])}</b>. Reload in a little while.</p>
<a class="btn sec" href="/b/logout">Sign out</a>"""
    return page("Counter", body)

def _code(txt: str) -> str:
    return f"<pre class=code>{html.escape(txt)}</pre>"


def account_page(email: str, slug: str, comp: dict) -> str:
    admin = R.role_of(email, comp) == "admin"
    v = X.view(slug)
    orders = v.get("orders", [])
    nb = sum(1 for o in orders if o.get("side") == "Bid")
    no = sum(1 for o in orders if o.get("side") == "Offer")
    mine = sum(1 for o in orders if o.get("mine"))
    nm = len(v.get("matches", []))
    glance = (f"<div class=kpis><div><b>{nb}</b><span>bids</span></div><div><b>{no}</b><span>offers</span></div>"
              f"<div><b>{nm}</b><span>matches</span></div><div><b>{mine}</b><span>yours</span></div></div>")
    rows = "".join(
        f"<tr><td>{html.escape(m)}</td><td>{'admin' if m in comp.get('admins', []) else 'member'}</td>"
        f"<td>{('<button class=x data-rm=\"' + html.escape(m) + '\">remove</button>') if admin and m != email else ''}</td></tr>"
        for m in comp.get("members", []))
    rows += "".join(
        f"<tr><td>{html.escape(m)}</td><td style='color:var(--faint)'>invited</td>"
        f"<td>{('<button class=x data-rm=\"' + html.escape(m) + '\">cancel</button>') if admin else ''}</td></tr>"
        for m in comp.get("invited", []))
    form = """<label>Add a colleague (Google account email)</label>
<div style="display:flex;gap:8px"><input id=em type=email placeholder="name@company.com"><button class=btn id=add style="margin:0">Add</button></div>""" if admin else \
        "<p style='font-size:14px'>Only a company admin can add colleagues.</p>"
    company = comp["name"].replace('"', "")
    run = (f'python3 server/desk_server.py --company "{company}" \\\n'
           f'    --counter {COUNTER_URL} --key bos_…')
    keyblk = f"""<button class=btn id=key style="margin-top:4px">Issue a Counter key</button>
<p style="font-size:13px;margin-top:8px">{'A key was issued ' + html.escape(comp['floor_key_at'][:10]) + '. A new one replaces it. ' if comp.get('floor_key_at') else ''}Shown once. We keep only its hash.</p>
<pre id=keyout class=code style="display:none"></pre>""" if admin else \
        "<p style='font-size:14px'>Your company admin issues the Counter key.</p>"
    body = f"""<div class=eyebrow>Counter · {html.escape(comp['name'])}</div><h1>Your Counter account</h1>
<p>On the Counter you show up as <b>{html.escape(X.alias(slug))}</b>. Nobody sees your company name, your clients or your desk.</p>
<h2>The Counter right now</h2>{glance}
{ORDERS_BLOCK}
<h2>Connect your Deal Desk (optional)</h2>
<p style="font-size:14px">Your desk runs on your machine or your server, next to your own mail, chat, notes and agents.
We never see it. Only a bid or an offer you sync comes here.</p>
<ol class=steps><li>Get the code{_code("git clone " + REPO_URL + chr(10) + "cd brokerage-os && python3 scripts/build_app.py")}</li>
<li>Issue your Counter key<br>{keyblk}</li>
<li>Start your desk{_code(run)}Then open <b>http://127.0.0.1:8787</b>. The Counter tab is live.</li></ol>
<h2>Team</h2>
<p style="font-size:14px">Colleagues share your desk where you run it. Here they only get access to this account.</p>
<table><tr><th>Member</th><th>Role</th><th></th></tr>{rows}</table>{form}
<div class=msg id=msg></div>
<p style="margin-top:26px"><a class="btn sec" href="{DOCS_URL}" target=_blank rel=noopener>Docs</a>
<a class="btn sec" href="/b/logout" style="margin-left:8px">Sign out</a></p>
<script>
function call(action,em){{return fetch('/b/api/team',{{method:'POST',headers:{{'Content-Type':'application/json'}},
 body:JSON.stringify({{action:action,email:em}})}}).then(r=>r.json()).then(d=>{{if(d.ok) location.reload();
 else document.getElementById('msg').textContent=d.error||'Failed';}});}}
var a=document.getElementById('add');if(a)a.onclick=function(){{call('add',document.getElementById('em').value);}};
document.querySelectorAll('[data-rm]').forEach(function(b){{b.onclick=function(){{call('remove',b.dataset.rm);}};}});
var k=document.getElementById('key');if(k)k.onclick=function(){{k.disabled=true;fetch('/b/api/floor-key',{{method:'POST'}}).then(r=>r.json()).then(d=>{{
 var o=document.getElementById('keyout');o.style.display='block';o.textContent=d.ok?d.key:(d.error||'Failed');}});}};
</script>"""
    head = """<style>h2{font-size:17px;margin:30px 0 8px;letter-spacing:-.01em}
pre.code{white-space:pre-wrap;word-break:break-all;background:var(--soft,#f4f4f2);padding:10px 12px;font:12.5px 'Geist Mono',ui-monospace,monospace;margin:8px 0;border-radius:6px}
ol.steps{padding-left:20px;margin:6px 0}ol.steps li{margin:10px 0;font-size:14.5px}
.kpis{display:flex;gap:10px;margin:6px 0}.kpis div{flex:1;border:1px solid var(--border);border-radius:8px;padding:10px 12px}
.kpis b{display:block;font-size:22px;font-weight:600}.kpis span{font-size:12px;color:var(--faint)}</style>"""
    head += ORDERS_CSS
    return page("Counter · Account", body.replace("{ORDERS_BLOCK}", ORDERS_BLOCK), 860, head)


# ---- Your orders: post, edit and withdraw bids and offers in the browser (2026-12-14) -------
# Same API a member's own Deal Desk uses (/api/floor/order, signed-in cookie). The end party is never
# asked for here. A new or changed offer waits for the host desk's review before other members see it.
ORDERS_CSS = """<style>
.otab{width:100%;border-collapse:collapse;font-size:13.5px;margin:8px 0}.otab th,.otab td{text-align:left;padding:7px 6px;border-bottom:1px solid var(--border);vertical-align:top}
.otab th{font-size:12px;color:var(--faint);font-weight:500}.tag{display:inline-block;font-size:11.5px;padding:2px 7px;border-radius:10px;border:1px solid var(--border)}
.tag.pend{background:#FFF6E0;border-color:#E9CF8A}.tag.rej{background:#FBE9E9;border-color:#E2A9A9}.tag.ok{background:#E9F2F7;border-color:#A9C3D3}
.ogrid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px 12px;margin:10px 0}.ogrid label{font-size:12px;color:var(--faint);display:block;margin:0 0 3px}
.ogrid input,.ogrid select,.ogrid textarea{width:100%;box-sizing:border-box}.ogrid .w2{grid-column:span 2}.ogrid .w4{grid-column:span 4}
#oform{display:none;border:1px solid var(--border);border-radius:8px;padding:14px;margin:10px 0}
.linkbtn{background:none;border:0;color:var(--accent);cursor:pointer;font:inherit;padding:0;margin-right:10px}
</style>"""

ORDERS_BLOCK = """<h2>Your orders</h2>
<p style="font-size:14px">Post what you are looking for (a bid) or what you have (an offer), keep it current and withdraw it when it is gone.
Other members see your orders under your alias, region level only. Offers are checked by the desk before other members see them.</p>
<div><button class=btn id=newbid style="margin:0 8px 0 0">New bid</button><button class="btn sec" id=newoffer style="margin:0">New offer</button></div>
<div id=oform>
 <div style="font-weight:600;margin-bottom:4px" id=otitle>New bid</div>
 <div class=ogrid>
  <div><label>Side</label><select id=o_side><option>Bid</option><option>Offer</option></select></div>
  <div><label>GPU / chip *</label><input id=o_sku placeholder="B300, GB300 NVL72, H200"></div>
  <div><label>Form factor</label><input id=o_form_factor placeholder="HGX, NVL72 rack"></div>
  <div><label>Interconnect</label><input id=o_interconnect placeholder="InfiniBand 3.2T, RoCE"></div>
  <div><label>Nodes</label><input id=o_nodes type=number min=0></div>
  <div><label>GPUs</label><input id=o_gpus type=number min=0></div>
  <div><label>Region</label><select id=o_region><option value="">-</option><option>North America</option><option>Europe</option><option>APAC</option><option>Middle East</option><option>LatAm</option><option>Global</option></select></div>
  <div><label>Term (months)</label><input id=o_term_months type=number min=0></div>
  <div><label>Ready from (RFS)</label><input id=o_rfs_from placeholder="2027-02 or Feb 2027"></div>
  <div><label>Ready by (latest)</label><input id=o_rfs_to></div>
  <div><label>Price min $/GPU-hr</label><input id=o_price_min type=number step=0.01 min=0></div>
  <div><label>Price max $/GPU-hr</label><input id=o_price_max type=number step=0.01 min=0></div>
  <div class=w2><label>Commitment</label><select id=o_commitment><option value="">-</option><option>Verbal interest</option><option>Written mandate / LOI</option><option>Signed term sheet</option><option>Deposit or prepayment</option></select></div>
  <div><label>Valid until</label><input id=o_valid_until type=date></div>
  <div><label>Status</label><select id=o_status><option>Active</option><option>Indicative</option><option>Filled</option><option>Withdrawn</option></select></div>
  <div class=w4><label>Specs (memory, storage, CPU, network, prepayment, anything a buyer or seller needs)</label><textarea id=o_specs rows=2 maxlength=400></textarea></div>
 </div>
 <p style="font-size:12.5px;color:var(--faint);margin:0 0 10px">No company names, sites or contacts here: region level only. The desk takes it from there.</p>
 <button class=btn id=osave style="margin:0 8px 0 0">Save</button><button class="btn sec" id=ocancel style="margin:0">Cancel</button>
 <div class=msg id=omsg></div>
</div>
<table class=otab id=otab><tr><th>Side</th><th>GPU</th><th>Size</th><th>Region</th><th>Term</th><th>RFS</th><th>$/GPU-hr</th><th>Status</th><th></th></tr></table>
<h2>Your matches</h2>
<p style="font-size:14px">Orders on the Counter that fit one of yours. The desk sees the same match and gets in touch.</p>
<table class=otab id=mtab><tr><th>Yours</th><th>Fits</th><th>Kind</th><th>Spread</th><th>Term fit</th></tr></table>
<script>
(function(){
var F=['side','sku','form_factor','interconnect','nodes','gpus','region','term_months','rfs_from','rfs_to','price_min','price_max','commitment','valid_until','status','specs'];
var ORD=[],EDIT=null;
function $(i){return document.getElementById(i);}
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
function price(o){if(o.price_min&&o.price_max&&o.price_min!==o.price_max)return o.price_min+'-'+o.price_max;return o.price||o.price_min||o.price_max||'open';}
function size(o){return [o.nodes?o.nodes+' nodes':'',o.gpus?o.gpus+' GPUs':''].filter(Boolean).join(' / ')||'-';}
function tag(o){if(o.side==='Offer'&&o.review==='pending')return '<span class="tag pend">Desk check</span>';
 if(o.side==='Offer'&&o.review==='rejected')return '<span class="tag rej" title="'+esc(o.review_note)+'">Not shown'+(o.review_note?': '+esc(o.review_note):'')+'</span>';
 return '<span class="tag ok">'+esc(o.status)+'</span>';}
function open(o,side){EDIT=o?o.id:null;$('oform').style.display='block';$('omsg').textContent='';
 $('otitle').textContent=o?'Edit order':(side==='Offer'?'New offer':'New bid');
 F.forEach(function(k){var e=$('o_'+k);if(!e)return;e.value=o?(o[k]==null?'':o[k]):(k==='side'?side:(k==='status'?'Active':''));});
 $('o_side').disabled=!!o;$('oform').scrollIntoView({behavior:'smooth',block:'center'});}
function load(){fetch('/api/floor',{cache:'no-store'}).then(function(r){return r.json();}).then(function(d){
 ORD=(d.orders||[]);var mine=ORD.filter(function(o){return o.mine;});
 var t=$('otab');t.querySelectorAll('tr.r').forEach(function(r){r.remove();});
 if(!mine.length){var r=t.insertRow();r.className='r';r.innerHTML='<td colspan=9 style="color:var(--faint)">No orders yet.</td>';}
 mine.forEach(function(o){var r=t.insertRow();r.className='r';
  r.innerHTML='<td>'+esc(o.side)+'</td><td>'+esc(o.sku)+(o.form_factor?' '+esc(o.form_factor):'')+'</td><td>'+esc(size(o))+'</td><td>'+esc(o.region||'-')+
  '</td><td>'+(o.term_months?esc(o.term_months)+'m':'-')+'</td><td>'+esc(o.rfs_from||o.start||'-')+'</td><td>'+esc(price(o))+'</td><td>'+tag(o)+
  '</td><td><button class=linkbtn data-e="'+esc(o.id)+'">Edit</button>'+(['Filled','Withdrawn'].indexOf(o.status)<0?'<button class=linkbtn data-w="'+esc(o.id)+'">Withdraw</button>':'')+'</td>';});
 t.querySelectorAll('[data-e]').forEach(function(b){b.onclick=function(){open(ORD.find(function(o){return o.id===b.dataset.e;}));};});
 t.querySelectorAll('[data-w]').forEach(function(b){b.onclick=function(){post({id:b.dataset.w,status:'Withdrawn'});};});
 var by={};ORD.forEach(function(o){by[o.id]=o;});var m=$('mtab');m.querySelectorAll('tr.r').forEach(function(r){r.remove();});
 var ms=(d.matches||[]);if(!ms.length){var r=m.insertRow();r.className='r';r.innerHTML='<td colspan=5 style="color:var(--faint)">No matches yet.</td>';}
 ms.forEach(function(x){var mine=by[x.bid]&&by[x.bid].mine?by[x.bid]:by[x.offer],other=mine===by[x.bid]?by[x.offer]:by[x.bid];if(!mine||!other)return;
  var r=m.insertRow();r.className='r';r.innerHTML='<td>'+esc(mine.side+' '+mine.sku+' '+size(mine))+'</td><td>'+esc(other.label+': '+other.side+' '+other.sku+' '+size(other)+' '+(other.region||''))+
  '</td><td>'+esc(x.kind)+'</td><td>'+(x.spread==null?'-':esc(x.spread))+'</td><td>'+(x.term_ok?'yes':'check')+'</td>';});
});}
function post(b){return fetch('/api/floor/order',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)})
 .then(function(r){return r.json();}).then(function(d){if(!d.ok){$('omsg').textContent=d.error||'Failed';return false;}
 $('oform').style.display='none';load();return true;});}
$('newbid').onclick=function(){open(null,'Bid');};$('newoffer').onclick=function(){open(null,'Offer');};
$('ocancel').onclick=function(){$('oform').style.display='none';};
$('osave').onclick=function(){var b={};F.forEach(function(k){var e=$('o_'+k);if(e&&e.value!=='')b[k]=e.value;});
 if(!b.sku){$('omsg').textContent='GPU / chip is required.';return;}if(EDIT)b.id=EDIT;post(b);};
load();
})();
</script>"""


def counter_write(email, slug, comp, b) -> tuple[int, dict]:
    """Add, change or withdraw one member order. The browser (/api/floor/order), a member's Deal Desk
    and the Counter MCP all come through here, so every path gets the same checks and notices."""
    try:
        if b.get("delete") and b.get("id"):
            X.delete_order(slug, str(b["id"]))
            return 200, {"ok": True}
        if b.get("id"):
            row = X.update_order(slug, str(b["id"]), b)
            if row.get("review") == "pending" and row.get("side") == "Offer":
                R.notify(f"📈 Brokerage OS: {comp['name']} changed an Offer ({row['sku']}); it waits for your check: "
                         f"broker-portal review approve {row['id']} | reject {row['id']} \"why\"")
            return 200, {"ok": True, "order": row}
        row = X.add_order(slug, comp["name"], email, b, comp.get("kind") or "broker")
    except PermissionError as e:
        return 403, {"ok": False, "error": str(e)}
    except (ValueError, KeyError) as e:
        return 400, {"ok": False, "error": str(e)}
    price = f" @ {row['price']:g} {row['currency']}/GPU-hr" if row.get("price") else ""
    size = f"{int(row['gpus'])} GPUs " if row.get("gpus") else (f"{int(row['nodes'])} nodes " if row.get("nodes") else "")
    R.notify(f"📈 Brokerage OS: {comp['name']} posted a {row['side']}: {size}{row['sku']} "
             f"{row.get('region') or ''} {('%dm' % row['term_months']) if row.get('term_months') else ''}{price}\n"
             f"Counter (alias {X.alias(slug)})"
             + (f"\nOffer waits for your check: broker-portal review approve {row['id']} | reject {row['id']} \"why\""
                if row.get("review") == "pending" else ""))
    return 200, {"ok": True, "order": row}


MCP = CM.build(os.environ.get("HOST_LABEL", "the host"))


# ---- HTTP --------------------------------------------------------------------------------------
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _cookies(self):
        out = {}
        for part in self.headers.get("Cookie", "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                out[k] = v
        return out

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj, extra=None):
        return self._send(code, json.dumps(obj, default=str), "application/json", extra)

    def _redirect(self, loc, extra=None):
        return self._send(302, b"", extra=[("Location", loc)] + (extra or []))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0 or n > MAX_BODY:
            raise ValueError("body too large")
        return self.rfile.read(n) if n else b""

    def _json_body(self, limit=64 * 1024):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > limit:
            raise ValueError("bad request")
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise ValueError("json only")
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).netloc != (self.headers.get("Host") or ""):
            raise ValueError("cross-site request refused")
        return json.loads(self.rfile.read(n).decode() or "{}")

    def _clear(self):
        return [("Set-Cookie", f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax")]

    def do_GET(self): self._route()
    def do_HEAD(self): self._route()
    def do_POST(self): self._route()
    def do_PUT(self): self._route()
    def do_DELETE(self): self._route()
    def do_OPTIONS(self): self._route()

    def _route(self):
        try:
            self._route_inner()
        except BrokenPipeError:
            pass
        except Exception as e:
            R.log(f"error {self.command} {self.path}: {type(e).__name__}: {e}")
            try:
                self._json(500, {"ok": False, "error": "server error"})
            except Exception:
                pass

    def _route_inner(self):
        u = urllib.parse.urlparse(self.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)

        if path == "/b/healthz":
            return self._json(200, {"ok": True})
        if path == "/mcp":
            return self._mcp()
        if path in PUBLIC_FILES and self.command in ("GET", "HEAD"):
            return self._static(path)
        if path in ("/b", "/b/", "/brokers", "/b/login"):
            inv = (qs.get("invite") or [""])[0]
            extra = []
            if inv and re.fullmatch(r"[A-Za-z0-9_-]{8,40}", inv):
                extra = [("Set-Cookie", f"{INVITE_COOKIE}={inv}; Path=/b; Max-Age=86400; HttpOnly; Secure; SameSite=Lax")]
            email = self._email()
            if email and path != "/b/login":
                return self._redirect(self._next_for(email), extra)
            valid = R.invite_valid(inv or self._cookies().get(INVITE_COOKIE, ""))
            msg = "" if not inv or valid else "This invite link has expired or was already used. You can still sign up."
            return self._send(200, login_page(msg, inv if valid else ""), extra=extra)
        if path == "/b/logout":
            return self._redirect("/b/login", self._clear())
        if path == "/b/auth" and self.command == "POST":
            return self._auth()

        # a member's locally installed desk talks to the floor with its floor key
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer ") and (path in FLOOR_PATHS or path in FEED_PATHS):
            kslug, kcomp = R.company_by_key(auth[7:].strip())
            if not kslug:
                self._drain()
                return self._json(401, {"ok": False, "error": "unknown or revoked Counter key"})
            if path in FEED_PATHS:
                return self._feed(path)
            return self._floor(f"key:{kslug}", kslug, kcomp, path)

        email = self._email()
        if not email:
            if path.startswith("/api/") or path.startswith("/b/api/"):
                self._drain()
                return self._json(401, {"ok": False, "error": "auth required"}, self._clear())
            return self._redirect("/b/login", self._clear())

        slug, comp = R.company_of(email)
        if path == "/b/api/me":
            return self._json(200, {"ok": True, "email": email, "company": (comp or {}).get("name"),
                                    "status": (comp or {}).get("status"), "tenant": slug,
                                    "role": R.role_of(email, comp) if comp else None})
        if path == "/b/setup":
            if self.command == "POST":
                return self._setup(email)
            if comp:
                return self._send(200, wait_page(comp)) if comp.get("status") != "active" else self._redirect("/b/account")
            return self._send(200, setup_page(email, R.invite_valid(self._cookies().get(INVITE_COOKIE, ""))))
        if not comp:
            self._drain()
            return self._redirect("/b/setup") if not path.startswith("/api/") else \
                self._json(403, {"ok": False, "error": "set up your company first"})
        if comp.get("status") != "active":
            self._drain()
            return self._send(200, wait_page(comp)) if not path.startswith("/api/") else \
                self._json(403, {"ok": False, "error": "company not active"})

        # ---- active member -------------------------------------------------------------------
        if path in ("/", "/index.html", "/b/team", "/b/account") and self.command in ("GET", "HEAD"):
            if path != "/b/account":
                return self._redirect("/b/account")
            return self._send(200, account_page(email, slug, comp))
        if path == "/b/api/team" and self.command == "POST":
            return self._team(email, slug, comp)
        if path == "/b/api/floor-key" and self.command == "POST":
            if R.role_of(email, comp) != "admin":
                return self._json(403, {"ok": False, "error": "admins only"})
            self._drain()
            return self._json(200, {"ok": True, "key": R.new_floor_key(slug)})
        if path in FLOOR_PATHS:
            return self._floor(email, slug, comp, path)
        if path in FEED_PATHS:
            return self._feed(path)
        if path == "/api/state":
            # member desks run on the member's side; this server never stores them
            self._drain()
            return self._json(410, {"ok": False, "error": "your Deal Desk runs on your side, not here"})
        self._drain()
        return self._send(404, "not found", "text/plain")

    def _feed(self, path):
        self._drain()
        if path == "/api/pricing":
            return self._json(200, X.pricing_reference())
        m, h = X.market_files()
        return self._send(200, m if path.endswith(".json") else h,
                          "application/json" if path.endswith(".json") else "application/x-ndjson")

    def _floor(self, who, slug, comp, path):
        if path in ("/api/floor", "/api/counter", "/api/exchange"):
            if self.command not in ("GET", "HEAD"):
                self._drain()
                return self._json(405, {"ok": False, "error": "GET only"})
            return self._json(200, dict(X.view(slug), host_label=HOST_LABEL, counter=True))
        if self.command != "POST":
            return self._json(405, {"ok": False, "error": "POST only"})
        return self._counter_write(who, slug, comp)

    def _drain(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if 0 < n <= MAX_BODY:
                self.rfile.read(n)
            elif n:
                self.close_connection = True
        except Exception:
            self.close_connection = True

    def _email(self):
        tok = self._cookies().get(COOKIE)
        return verify(tok) if tok else None

    def _next_for(self, email):
        slug, comp = R.company_of(email)
        if not comp:
            return "/b/setup"
        return "/b/account" if comp.get("status") == "active" else "/b/setup"

    def _auth(self):
        try:
            body = self._json_body(8192)
            cred = body.get("credential") or ""
        except Exception:
            return self._json(400, {"ok": False, "error": "bad request"})
        email, err = verify_google(cred)
        if err:
            return self._json(401, {"ok": False, "error": err})
        if R.blocked(email):
            R.log(f"blocked sign-in {email}")
            R.notify(f"⛔ Brokerage OS: refused a sign-in from a blocked address ({email.split('@')[-1]}).")
            return self._json(403, {"ok": False, "error": "This account cannot use the portal."})
        R.claim_team_invite(email)
        R.log(f"sign-in {email}")
        return self._json(200, {"ok": True, "next": self._next_for(email)},
                          [("Set-Cookie", f"{COOKIE}={mint(email)}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age={TTL}")])

    def _setup(self, email):
        try:
            form = self._json_body()
            if not form.get("terms"):
                raise ValueError("Please accept the confidentiality terms.")
            slug, comp = R.create_company(email, form, self._cookies().get(INVITE_COOKIE, ""))
        except ValueError as e:
            return self._json(400, {"ok": False, "error": str(e)})
        return self._json(200, {"ok": True, "next": "/b/setup"},
                          [("Set-Cookie", f"{INVITE_COOKIE}=; Path=/b; Max-Age=0")])

    def _team(self, email, slug, comp):
        if R.role_of(email, comp) != "admin":
            return self._json(403, {"ok": False, "error": "admins only"})
        try:
            b = self._json_body()
            if b.get("action") == "add":
                R.add_member(slug, b.get("email", ""), by=email)
            elif b.get("action") == "remove":
                if (b.get("email") or "").lower() == email:
                    raise ValueError("You cannot remove yourself.")
                R.remove_member(slug, b.get("email", ""), by=email)
            else:
                raise ValueError("unknown action")
        except (ValueError, KeyError) as e:
            return self._json(400, {"ok": False, "error": str(e)})
        return self._json(200, {"ok": True})

    def _counter_write(self, email, slug, comp):
        try:
            b = self._json_body()
        except (ValueError, KeyError) as e:
            return self._json(400, {"ok": False, "error": str(e)})
        return self._json(*counter_write(email, slug, comp, b))

    def _mcp(self):
        """POST /mcp: the Counter as an MCP server (Streamable HTTP, stateless). Counter key only."""
        cors = list(MCP_CORS.items())
        if self.command == "OPTIONS":
            self._drain()
            return self._send(204, b"", "text/plain", cors)
        if self.command in ("GET", "HEAD"):
            self._drain()
            if "text/event-stream" in (self.headers.get("Accept") or ""):
                return self._send(405, b"", "text/plain", cors + [("Allow", "POST")])
            return self._json(200, {"name": "counter", "protocol": "MCP (Streamable HTTP)",
                                    "auth": "Authorization: Bearer <Counter key from /b/account>",
                                    "add": f"claude mcp add --transport http counter {COUNTER_URL}/mcp "
                                           "--header \"Authorization: Bearer bos_...\"",
                                    "tools": list(MCP.tools)}, cors)
        if self.command != "POST":
            self._drain()
            return self._send(405, b"", "text/plain", cors + [("Allow", "POST, GET, OPTIONS")])
        auth = self.headers.get("Authorization") or ""
        kslug, kcomp = R.company_by_key(auth[7:].strip()) if auth.startswith("Bearer ") else (None, None)
        if not kslug or (kcomp or {}).get("status") != "active":
            self._drain()
            return self._json(401, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32001, "message": "Counter key required (Authorization: Bearer bos_…)"}},
                              cors + [("WWW-Authenticate", 'Bearer realm="counter"')])
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 256 * 1024:
                raise ValueError
            raw = self.rfile.read(n)
        except ValueError:
            self.close_connection = True
            return self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "bad body"}}, cors)
        who = f"key:{kslug}"
        ctx = {"slug": kslug, "comp": kcomp, "who": who,
               "write": lambda body: counter_write(who, kslug, kcomp, body)}
        code, out = MCP.http_reply(raw, ctx)
        return self._send(code, out, "application/json" if out else "text/plain", cors)

    def _static(self, path):
        f = (APP / path.lstrip("/")).resolve()
        if not str(f).startswith(str(APP.resolve())) or not f.is_file():
            return self._send(404, "not found", "text/plain")
        ctype = {".png": "image/png", ".svg": "image/svg+xml", ".ico": "image/x-icon"}.get(f.suffix, "application/octet-stream")
        data = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


def _provision_bg(slug):
    try:
        R.provision(slug)
    except Exception:
        pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    print(f"Brokerage OS portal on 127.0.0.1:{port} · client id {'set' if CLIENT_ID else 'MISSING'}", flush=True)
    with Server(("127.0.0.1", port), Handler) as s:
        s.serve_forever()

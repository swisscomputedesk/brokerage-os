"""registry.py: which member company each Google account belongs to.

Registry: $BOS_DATA/portal/registry.json

  companies  slug -> {name, kind, website, country, about, status, admins, members, invited, floor_key_hash, ...}
             status: pending (waits for the operator) | active | suspended
  invites    code -> {note, created_at, expires, uses_left, used_by}
  users      email -> slug

Nothing of a member's desk is stored here. A hosted member keeps the desk in the browser; a member
who runs the desk on their own machine talks to the floor with a floor key (only its hash is kept).
Every sign-up waits as `pending` until the operator approves it (`bos-admin approve <slug>`).
"""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
DATA = Path(os.environ.get("BOS_DATA", HOME / "brokerage-os-data"))
ROOT = Path(os.environ.get("BROKER_PORTAL_ROOT", DATA / "portal"))
REG = ROOT / "registry.json"
LOCK = ROOT / ".lock"
LOG = ROOT / "events.log"
NOTIFY_CMD = os.environ.get("BOS_NOTIFY_CMD", "")      # e.g. a script that sends a chat message; gets the text as $1
MAX_COMPANIES = int(os.environ.get("BROKER_PORTAL_MAX_COMPANIES", "25"))

# Domains and addresses that may never sign in: BOS_BLOCKED_DOMAINS (comma separated) plus a block list file.
BLOCKED_DOMAINS = {d.strip().lower() for d in os.environ.get("BOS_BLOCKED_DOMAINS", "").split(",") if d.strip()}
EXTRA_BLOCK = ROOT / "blocklist.txt"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)


def blocked(email: str) -> bool:
    e = (email or "").strip().lower()
    dom = e.rsplit("@", 1)[-1]
    if any(dom == d or dom.endswith("." + d) for d in BLOCKED_DOMAINS):
        return True
    try:
        for line in EXTRA_BLOCK.read_text().splitlines():
            x = line.split("#", 1)[0].strip().lower()
            if x and (x == e or (x.startswith("@") and dom == x[1:]) or (x == dom)):
                return True
    except FileNotFoundError:
        pass
    return False


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(msg: str) -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(f"{_now()} {msg}\n")


def notify(msg: str) -> None:
    log("notify: " + msg.replace("\n", " | "))
    if os.environ.get("BROKER_PORTAL_NO_NOTIFY") == "1":
        return
    if not NOTIFY_CMD:
        return
    try:
        subprocess.run([NOTIFY_CMD, msg], capture_output=True, timeout=20)
    except Exception:
        pass


@contextmanager
def locked():
    ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(ROOT, 0o700)
    with open(LOCK, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def load() -> dict:
    try:
        d = json.loads(REG.read_text())
    except Exception:
        d = {}
    for k in ("companies", "invites", "users"):
        d.setdefault(k, {})
    return d


def save(d: dict) -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(ROOT), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(d, f, indent=1, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, REG)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def company_of(email: str, reg: dict | None = None):
    reg = reg or load()
    slug = reg["users"].get((email or "").lower())
    return (slug, reg["companies"].get(slug)) if slug else (None, None)


def role_of(email: str, comp: dict) -> str:
    return "admin" if email.lower() in [a.lower() for a in comp.get("admins", [])] else "member"


def slugify(name: str, taken) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")[:22] or "co"
    if not base[0].isalpha():
        base = "c" + base
    slug = "bk_" + base
    i = 2
    while slug in taken:
        slug = f"bk_{base[:19]}{i}"
        i += 1
    return slug


# ---- invites ---------------------------------------------------------------------------------
def make_invite(note: str = "", uses: int = 1, days: int = 14) -> str:
    code = secrets.token_urlsafe(12)
    with locked():
        reg = load()
        reg["invites"][code] = {"note": note, "created_at": _now(), "uses_left": int(uses),
                                "expires": (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds"),
                                "used_by": []}
        save(reg)
    log(f"invite created ({note or '-'}, uses {uses}, {days}d)")
    return code


def invite_valid(code: str, reg: dict | None = None) -> bool:
    if not code:
        return False
    inv = (reg or load())["invites"].get(code)
    if not inv or int(inv.get("uses_left", 0)) <= 0:
        return False
    return inv.get("expires", "") >= _now()


# ---- companies -------------------------------------------------------------------------------
def create_company(email: str, form: dict, invite: str = "") -> tuple[str, dict]:
    email = email.lower()
    name = re.sub(r"\s+", " ", str(form.get("name") or "")).strip()[:80]
    if len(name) < 2:
        raise ValueError("Company name is required.")
    with locked():
        reg = load()
        if reg["users"].get(email):
            raise ValueError("You already belong to a company.")
        live = [c for c in reg["companies"].values() if c.get("status") != "deleted"]
        if len(live) >= MAX_COMPANIES:
            raise ValueError("The portal is full right now. Ask the network operator for access.")
        slug = slugify(name, set(reg["companies"]) | {"host", "admin"})
        ok_invite = invite_valid(invite, reg)
        comp = {"name": name,
                "website": str(form.get("website") or "").strip()[:120],
                "country": str(form.get("country") or "").strip()[:60],
                "focus": str(form.get("focus") or "").strip()[:200],
                "phone": str(form.get("phone") or "").strip()[:40],
                "your_role": str(form.get("your_role") or "").strip()[:80],
                "created_at": _now(), "created_by": email,
                "admins": [email], "members": [email], "invited": [],
                "kind": form.get("kind") if form.get("kind") in ("broker", "supplier", "customer") else "broker",
                "status": "pending",
                "invite": invite if ok_invite else "",
                "terms_accepted_at": _now()}
        reg["companies"][slug] = comp
        reg["users"][email] = slug
        if ok_invite:
            inv = reg["invites"][invite]
            inv["uses_left"] = int(inv.get("uses_left", 1)) - 1
            inv["used_by"].append({"email": email, "company": slug, "at": _now()})
        save(reg)
    log(f"company {slug} '{name}' created by {email} status {comp['status']}")
    via = f"with your invite link ({reg['invites'][invite].get('note') or 'no note'})" if ok_invite else "without an invite"
    notify(f"Brokerage OS sign-up waiting for approval: {name} ({comp['kind']}, {email}, {comp['country'] or '-'}) {via}.\n"
           f"Approve: bos-admin approve {slug}   ·   decline: broker-portal suspend {slug}")
    return slug, comp


def set_status(slug: str, status: str, **extra) -> dict:
    with locked():
        reg = load()
        c = reg["companies"].get(slug)
        if not c:
            raise KeyError(slug)
        c["status"] = status
        c.update(extra)
        c["updated_at"] = _now()
        save(reg)
        return c


def provision(slug: str) -> dict:
    """Approve a company: mark it active. Nothing is created on the server for it.

    Members run their own Deal Desk on their side; nothing is set up here for them. Activation
    opens the Counter to the company. A per-company Counter key lets their desk read the Counter
    and sync the orders they choose.
    """
    reg = load()
    c = reg["companies"].get(slug)
    if not c:
        raise KeyError(slug)
    c = set_status(slug, "active", activated_at=_now(), error="", storage="self", port=None)
    log(f"company {slug} active (self-run desk)")
    notify(f"✅ Brokerage OS: {c['name']} is in.")
    return c


def _key_hash(key: str) -> str:
    return hashlib.sha256(("bos-floor-key|" + key).encode()).hexdigest()


def new_floor_key(slug: str) -> str:
    """Issue a Counter key for a company (shown once). Replaces any earlier key."""
    key = "bos_" + secrets.token_urlsafe(30)
    with locked():
        reg = load()
        c = reg["companies"][slug]
        c["floor_key_hash"] = _key_hash(key)
        c["floor_key_at"] = _now()
        save(reg)
    log(f"company {slug} new Counter key")
    return key


def company_by_key(key: str):
    if not key or not key.startswith("bos_"):
        return None, None
    h = _key_hash(key)
    for slug, c in load()["companies"].items():
        if c.get("floor_key_hash") and hmac.compare_digest(c["floor_key_hash"], h) and c.get("status") == "active":
            return slug, c
    return None, None


def suspend(slug: str) -> dict:
    c = set_status(slug, "suspended")
    log(f"company {slug} suspended")
    return c


def add_member(slug: str, email: str, by: str = "") -> dict:
    email = email.strip().lower()
    if not EMAIL_RE.match(email):
        raise ValueError("Not a valid email address.")
    if blocked(email):
        raise ValueError("This address cannot be invited.")
    with locked():
        reg = load()
        c = reg["companies"][slug]
        other = reg["users"].get(email)
        if other and other != slug:
            raise ValueError("That person already belongs to another company.")
        if email not in c["members"] and email not in c.get("invited", []):
            c.setdefault("invited", []).append(email)
        save(reg)
    log(f"company {slug}: {by or 'admin'} invited {email}")
    return c


def remove_member(slug: str, email: str, by: str = "") -> dict:
    email = email.strip().lower()
    with locked():
        reg = load()
        c = reg["companies"][slug]
        if email in c.get("admins", []) and len(c["admins"]) == 1 and email in c["members"]:
            raise ValueError("A company needs at least one admin.")
        c["members"] = [m for m in c["members"] if m != email]
        c["admins"] = [m for m in c.get("admins", []) if m != email]
        c["invited"] = [m for m in c.get("invited", []) if m != email]
        if reg["users"].get(email) == slug:
            reg["users"].pop(email, None)
        save(reg)
    log(f"company {slug}: {by or 'admin'} removed {email}")
    return c


def claim_team_invite(email: str):
    """A teammate an admin invited signs in for the first time: join that company."""
    email = email.lower()
    with locked():
        reg = load()
        if reg["users"].get(email):
            return reg["users"][email]
        for slug, c in reg["companies"].items():
            if email in c.get("invited", []):
                c["invited"].remove(email)
                c["members"].append(email)
                reg["users"][email] = slug
                save(reg)
                log(f"company {slug}: {email} joined")
                return slug
    return None

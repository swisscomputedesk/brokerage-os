"""bos_config.py: everything about YOUR desk that the automations need to know.

No file in this folder contains a name, an id or a path of a real desk. They all read it from here,
and this module reads it from $BOS_DATA/config.json (copy config.example.json) and the environment.
A field you leave empty switches off the part that needs it: no channel id, no post.
"""
import json
import os
import re
from pathlib import Path

HOME = Path.home()
DATA = Path(os.environ.get("BOS_DATA", HOME / "brokerage-os-data"))
try:
    CFG = json.loads((DATA / "config.json").read_text())
except (OSError, ValueError):
    CFG = {}


def get(key, default=""):
    v = CFG.get(key)
    return default if v in (None, "") else v


OWNER = get("owner", "the owner")                       # full name, used where a mail is signed
OWNER_EMAIL = get("owner_email", "you@example.com").lower()
COMPANY = get("company", "Example Desk")
OWN_DOMAIN = get("own_domain", "example.com").lower()
OWN_STEM = OWN_DOMAIN.split(".")[0]
OWNER_SLACK = get("owner_slack_id", "OWNER_SLACK_ID")   # your member id in Slack (U…)
TEAM_ID = get("slack_team_id", "SLACK_TEAM_ID")
DESK_URL = os.environ.get("DESK_URL") or get("desk_url", "http://127.0.0.1:8787")
PUBLIC_URL = get("public_url", DESK_URL)                # what a link in a message should point to
CHANNEL_SUFFIX = get("channel_suffix", "-desk")         # shared channels are named <party>-desk
SIGNATURE = get("signature", OWNER)
TELEGRAM_CHAT = str(get("telegram_chat", ""))

SECRETS = Path(os.environ.get("BOS_SECRETS", DATA / "secrets"))      # tokens; chmod 700, never in git
NOTES = Path(get("notes_dir", str(DATA / "notes")))                  # markdown notes: meetings, negotiations
PRIVATE = Path(get("private_notes_dir", str(DATA / "private-notes")))
HERE = Path(__file__).resolve().parent
for _d in (DATA / "state" / "jobs", DATA / "logs", DATA / "felix", DATA / "match", NOTES / "tasks", NOTES / "meetings", NOTES / "negotiations"):
    try:
        _d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
NOTIFY = str(get("notify_cmd", str(HERE / "notify.sh")))


def channel(name):
    """Slack channel id for a purpose: admin, order_book, dealdesk, outreach, legal, content."""
    return (CFG.get("channels") or {}).get(name) or f"CHANNEL_{name.upper()}"


def folder(kind):
    """Google Drive folder id for a pipeline: supplier, customer, broker, deskaas, financing, hardware, business."""
    return (CFG.get("drive_folders") or {}).get(kind) or f"FOLDER_{kind.upper()}"


# Material that must never enter the desk, whatever job reads it: a conflict of
# interest, a private matter. One regular expression, checked by every job before it reads or writes.
_pat = os.environ.get("BOS_BLOCK_PATTERN") or get("block_pattern")
BLOCK = re.compile(_pat or r"(?!x)x", re.I)
BLOCKED_DOMAINS = [d.lower() for d in get("blocked_domains", [])]

# Two spellings of the same company, lower case -> the name you use.
ALIASES = {k.lower(): v for k, v in get("aliases", {}).items()}
# Partners whose own desk you run, or suppliers that must never be filed as a customer.
NEVER_CUSTOMER = {s.lower() for s in get("never_customer", [])}
OWN = re.compile("|".join(re.escape(x) for x in {OWN_DOMAIN, OWNER, COMPANY} if x), re.I)

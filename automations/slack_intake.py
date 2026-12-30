#!/usr/bin/env python3
"""slack_intake.py: Reads every shared Slack channel, finds bids, offers and changes to known orders.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bos_config as C
try:
    DESK_URL, GATEWAY_URL = C.DESK_URL, C.PUBLIC_URL
except ImportError:
    DESK_URL, GATEWAY_URL = C.DESK_URL, C.PUBLIC_URL
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from intake import parse_intake, order_like, IntakeError
from mail_intake import append_orders, apply_updates
import demand_leads
import intake_gate
from mail_intake import _get_state

HOME = Path.home()
SLACK_TOKENS = C.SECRETS / "slack_tokens.json"
STATE_FILE = HERE / "slack_intake.state.json"
NOTIFY = C.NOTIFY
DESK_URL = C.DESK_URL
TEAM_ID = C.TEAM_ID
OWN_USERS = {C.OWNER_SLACK}
SLACKBOT_ORG = re.compile(r"<@(U\w+)>\*? from \*([^*]+)\*")
FIRST_RUN_LOOKBACK = 2 * 3600
THREAD_WINDOW = 7 * 86400
CONTEXT_CHANNEL = 10
CONTEXT_THREAD = 15
MAX_BODY = 4000
MAX_TRIES = 6
NOISE_SUBTYPES = ("channel_join", "channel_leave", "bot_add", "bot_message",
                  "channel_topic", "channel_purpose", "channel_name", "pinned_item")

ORDER_HINT = __import__("intake").ORDER_HINT


def load_state():
    try:
        s = json.loads(STATE_FILE.read_text())
    except Exception:
        s = {}
    s.setdefault("cursors", {})
    s.setdefault("user_org", {})
    s.setdefault("failures", {})
    s.setdefault("edits", {})
    s.setdefault("edits_since", time.time())
    return s


def save_state(s):
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(s, indent=2))
    tmp.replace(STATE_FILE)


class SlackError(RuntimeError):
    pass


class Slack:
    def __init__(self, key="bot"):
        self.key = key
        self.tok = json.loads(SLACK_TOKENS.read_text())[key]
        self.users = {}
        self.me = None
        self.url = ""

    def api(self, method, **params):
        err = ""
        for attempt in range(6):
            req = urllib.request.Request(
                f"https://slack.com/api/{method}?" + urllib.parse.urlencode(params),
                headers={"Authorization": "Bearer " + self.tok})
            try:
                d = json.load(urllib.request.urlopen(req, timeout=30))
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(min(int(e.headers.get("Retry-After") or 3), 60) + 0.5)
                    err = "ratelimited"
                    continue
                err = f"HTTP {e.code}"
                time.sleep(1 + attempt)
                continue
            except Exception as e:
                err = str(e)
                time.sleep(1 + attempt)
                continue
            if d.get("error") == "ratelimited":
                time.sleep(3)
                err = "ratelimited"
                continue
            if method in ("conversations.history", "conversations.replies"):
                try:
                    import slack_blocks
                    slack_blocks.fold(d)
                except Exception:
                    pass
                self._fill_team(d)
            return d
        print(f"[slack_intake] {method} failed: {err}", file=sys.stderr)
        return {"ok": False, "error": err or "failed"}

    def _fill_team(self, d):
        cache = self.__dict__.setdefault("_teams", {})
        for m in d.get("messages") or []:
            uid = m.get("user")
            if not uid or m.get("bot_id") or m.get("user_team") or m.get("team"):
                continue
            if uid not in cache:
                u = (self.api("users.info", user=uid) or {}).get("user") or {}
                cache[uid] = u.get("team_id") or ""
            if cache[uid]:
                m["user_team"] = cache[uid]

    def pages(self, method, key="messages", max_pages=6, **params):
        out, cur = [], None
        for _ in range(max_pages):
            d = self.api(method, **params, **({"cursor": cur} if cur else {}))
            if not d.get("ok"):
                raise SlackError(f"{method}: {d.get('error')}")
            out += d.get(key) or []
            cur = (d.get("response_metadata") or {}).get("next_cursor")
            if not cur:
                break
        return out

    def whoami(self):
        if self.me is None:
            d = self.api("auth.test")
            self.me = d.get("user_id", "")
            self.url = d.get("url", "")
        return self.me

    def name(self, uid):
        if not uid:
            return "?"
        if uid not in self.users:
            u = self.api("users.info", user=uid).get("user", {})
            prof = u.get("profile", {}) or {}
            label = u.get("real_name") or u.get("name") or uid
            if prof.get("email"):
                label += f" <{prof['email']}>"
            self.users[uid] = label
        return self.users[uid]

    def permalink(self, cid, ts, thread_ts=""):
        link = f"https://app.slack.com/client/{TEAM_ID}/{cid}/p{str(ts).replace('.', '')}"
        if thread_ts and thread_ts != ts:
            link += f"?thread_ts={thread_ts}"
        return link


def is_order_like(text):
    return order_like(text)


def is_noise(m):
    return bool(m.get("bot_id") or m.get("subtype") in NOISE_SUBTYPES)


def is_own(m, me=""):
    return (m.get("user") == me or m.get("user") in OWN_USERS
            or (m.get("user_team") or TEAM_ID) == TEAM_ID)


def _fmt(sl, m, me, user_org):
    ts = float(m.get("ts", 0))
    when = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    who = sl.name(m.get("user")).split(" <")[0] if m.get("user") else (m.get("username") or "bot")
    if is_own(m, me) or is_noise(m):
        who += " [DESK]"
    elif user_org.get(m.get("user")):
        who += f" ({user_org[m.get('user')]})"
    text = re.sub(r"\s+", " ", (m.get("text") or "")).strip()[:600]
    return f"[{when}] {who}: {text}"


def build_context(sl, me, user_org, msg, channel_top, thread_msgs):
    ts = float(msg["ts"])
    anchor = ts
    lines = []
    if thread_msgs:
        earlier = [m for m in thread_msgs if float(m["ts"]) < ts][-CONTEXT_THREAD:]
        anchor = float(thread_msgs[0]["ts"])
        thread_lines = [_fmt(sl, m, me, user_org) for m in earlier if (m.get("text") or "").strip()]
    else:
        thread_lines = []
    before = [m for m in channel_top if float(m["ts"]) < anchor and (m.get("text") or "").strip()
              and m.get("subtype") not in NOISE_SUBTYPES][-CONTEXT_CHANNEL:]
    lines += [_fmt(sl, m, me, user_org) for m in before]
    if thread_lines:
        lines.append("--- thread ---")
        lines += thread_lines
    return "\n".join(lines)


OUR_TEAM = C.TEAM_ID


def ext_org(sl, state, desk, uid):
    if not uid:
        return ""
    cache = state.setdefault("user_org", {})
    if uid in cache:
        return cache[uid]
    u = (sl.api("users.info", user=uid) or {}).get("user") or {}
    team = u.get("team_id") or ""
    org = ""
    if team and team != OUR_TEAM:
        org = team_orgs(sl, state, desk).get(team, "")
    cache[uid] = org
    return org


def team_orgs(sl, state, desk):
    tm = state.get("team_org") or {}
    if tm and time.time() - float(tm.get("_at", 0)) < 7 * 86400:
        return tm
    bot = Slack("bot")
    tm, seen = {"_at": time.time()}, {}
    try:
        chans = bot.pages("users.conversations", key="channels", types="public_channel,private_channel", limit=200)
    except SlackError:
        return state.get("team_org") or {}
    for c in chans:
        comp = intake_gate.channel_company(desk, "#" + c.get("name", ""))
        if not comp or not c.get("is_ext_shared"):
            continue
        try:
            members = bot.pages("conversations.members", key="members", channel=c["id"], limit=200)
        except SlackError:
            continue
        for uid in members:
            if uid not in seen:
                seen[uid] = ((bot.api("users.info", user=uid) or {}).get("user") or {}).get("team_id", "")
            t = seen[uid]
            if t and t != OUR_TEAM and t not in tm:
                tm[t] = comp
    state["team_org"] = tm
    return tm


EDIT_HINTS = C.DATA / "felix" / "edit_hints.jsonl"


def edit_hints():
    try:
        cut = time.time() - 86400
        return {d["key"] for d in map(json.loads, EDIT_HINTS.read_text().splitlines()[-500:]) if d.get("at", 0) > cut}
    except (OSError, ValueError, KeyError):
        return set()


def edit_done(state, cid, m):
    e = (m.get("edited") or {}).get("ts")
    if e:
        state["edits"][f"{cid}:{m['ts']}"] = e
        cut = time.time() - 30 * 86400
        state["edits"] = {k: v for k, v in state["edits"].items() if float(v) > cut}


def collect(sl, state, lookback_first, now=None, window=THREAD_WINDOW, only=None):
    me = sl.whoami()
    now = now or time.time()
    try:
        if getattr(sl, "key", "bot") == "user":


            chans = sl.pages("users.conversations", key="channels",
                             types="im,mpim,public_channel,private_channel", limit=200, exclude_archived="true")
            bot = Slack("bot")
            bot_in = {c["id"] for c in bot.pages("users.conversations", key="channels",
                                                  types="public_channel,private_channel", limit=200)}
            chans = [c for c in chans if c["id"] not in bot_in]
            for c in chans:
                if c.get("is_im"):
                    c["name"] = "dm-" + sl.name(c.get("user")).split(" <")[0].lower().replace(" ", "-")
        else:
            chans = sl.pages("users.conversations", key="channels",
                             types="public_channel,private_channel", limit=200)
    except SlackError as e:
        raise SystemExit(f"[slack_intake] cannot list channels: {e}")
    out, hints = {}, edit_hints()
    for c in chans:
        cid, cname = c["id"], c.get("name", c["id"])
        if only and cname not in only:
            continue
        last = state["cursors"].get(cid)
        last = float(last) if last is not None else now - lookback_first
        oldest = min(last, now - window)
        ch = out[cid] = {"name": cname, "last": last, "new": [], "failed": ""}
        try:
            top = sl.pages("conversations.history", channel=cid, oldest=f"{oldest:.6f}", limit=200)
        except SlackError as e:
            ch["failed"] = str(e)
            continue
        top = sorted(top, key=lambda m: float(m.get("ts", 0)))
        threads = {}
        try:
            for m in top:
                if m.get("reply_count") and (float(m.get("latest_reply") or 0) > last or f"{cid}:{m['ts']}" in hints):
                    rs = sl.pages("conversations.replies", channel=cid, ts=m["ts"], limit=200)
                    threads[m["ts"]] = sorted(rs, key=lambda x: float(x.get("ts", 0)))
        except SlackError as e:
            ch["failed"] = str(e)
            continue

        new = [(m, "") for m in top if float(m.get("ts", 0)) > last]

        def edited(m):
            e = float((m.get("edited") or {}).get("ts") or 0)
            return (float(m.get("ts", 0)) <= last and e > state.get("edits_since", now)
                    and e > float(state.get("edits", {}).get(f"{cid}:{m['ts']}", 0)))
        new += [(m, "") for m in top if edited(m)]
        seen = {m["ts"] for m, _ in new}
        for pts, rs in threads.items():
            for r in rs:
                if r["ts"] != pts and (float(r.get("ts", 0)) > last or edited(r)) and r["ts"] not in seen:
                    new.append((r, pts))
                    seen.add(r["ts"])
        new.sort(key=lambda x: float(x[0].get("ts", 0)))
        channel_top = [m for m in top if not (m.get("thread_ts") and m.get("thread_ts") != m.get("ts")
                                              and m.get("subtype") != "thread_broadcast")]
        for m, pts in new:
            if m.get("user") == "USLACKBOT":
                for uid, org in SLACKBOT_ORG.findall(m.get("text") or ""):
                    state["user_org"][uid] = org
            pts = pts or (m.get("thread_ts") if m.get("thread_ts") not in (None, m.get("ts")) else "")
            item = {"msg": m, "thread_ts": pts, "skip": "", "context": ""}
            text = (m.get("text") or "").strip()
            if is_noise(m) or m.get("user") == "USLACKBOT":
                item["skip"] = "noise"
            elif is_own(m, me):

                item["skip"] = "own workspace (outbound)" if order_like(text) else "noise"
            elif not order_like(text):
                item["skip"] = "no order keywords"
            else:
                thread_msgs = threads.get(pts) if pts else None
                if pts and thread_msgs is None:
                    try:
                        thread_msgs = sorted(sl.pages("conversations.replies", channel=cid, ts=pts, limit=200),
                                             key=lambda x: float(x.get("ts", 0)))
                    except SlackError:
                        thread_msgs = []
                item["context"] = build_context(sl, me, state["user_org"], m, channel_top, thread_msgs or [])
            ch["new"].append(item)
    return out


class DeskWriteError(RuntimeError):
    pass


def process(sl, desk, cid, cname, item, state, dry=False, parse=parse_intake):
    m = item["msg"]
    sender = sl.name(m.get("user"))
    bare = sender.split(" <")[0]
    text = (m.get("text") or "")[:MAX_BODY]
    source = f"slack: #{cname} — {bare}"[:90]
    link = sl.permalink(cid, m["ts"], item.get("thread_ts"))
    base = dict(source="slack", msg_id=f"{cid}:{m['ts']}", channel=f"#{cname}", thread=item.get("thread_ts") or "",
                permalink=link, sender=sender, text=text)
    rows = parse(text=text, source=source, context=item.get("context") or None, strict=True)
    if not rows:
        return [dict(base, disposition="not_commercial", reason="parser found no bid or offer")], [], [], []
    em = re.search(r"<([^>@\s]+@[^>\s]+)>", sender or "")
    company = (intake_gate.channel_company(desk, cname)
               or state["user_org"].get(m.get("user"), "")
               or (intake_gate.email_company(desk, em.group(1)) if em else "")
               or ext_org(sl, state, desk, m.get("user")))
    res = {}
    rows, leads = intake_gate.apply(rows, desk, default_company=company,
                                    tag=f"slack_intake #{cname} {bare}", result=res,
                                    channel_owner=intake_gate.channel_company(desk, cname),
                                    said_on=time.strftime("%Y-%m-%d", time.localtime(float((m.get("edited") or {}).get("ts") or m["ts"]))))
    leads = [demand_leads.to_lead(l) for l in leads]
    flat = re.sub(r"\s+", " ", text)
    why = f'slack_intake: {bare} in #{cname}: "{flat[:160]}"'
    decisions = []
    if dry:
        for r in rows:
            r.setdefault("id", "O-(dry)")
    elif rows or leads:
        if not append_orders(DESK_URL, rows, leads, by="slack_intake", why=why, src=link):
            raise DeskWriteError("order-book append failed")
        desk.setdefault("orders", [])[0:0] = [dict(r, intake=False, status="Indicative") for r in rows]
        desk.setdefault("demand_leads", [])[0:0] = leads
    for r in rows:
        decisions.append(dict(base, disposition=f"order {r['id']}", reason="captured" +
                              (f", missing {', '.join(r.get('gaps') or [])}" if r.get("gaps") else ""),
                              side=r.get("side"), company=r.get("company"), sku=r.get("sku"),
                              size=r.get("nodes") and f"{r['nodes']} nodes" or r.get("quantity"),
                              price=r.get("price")))
    for l in leads:
        decisions.append(dict(base, disposition=f"lead {l['id']}", reason="missing " + ", ".join(l.get("missing") or []),
                              side=l.get("side"), company=l.get("company"), sku=l.get("sku")))
    if res.get("updates"):
        if dry:
            done = [(ref["id"], fields) for _, ref, fields, _ in res["updates"]]
        else:
            try:
                done = apply_updates(res["updates"], by="slack_intake", src=link, quote=text)
            except Exception as e:
                raise DeskWriteError(f"update failed: {e}")
            for rid, fields in done:
                for coll in ("orders", "demand_leads"):
                    it = next((x for x in desk.get(coll, []) if x.get("id") == rid), None)
                    if it:
                        it.update(fields)
        for rid, fields in done:
            decisions.append(dict(base, disposition=f"updated {rid}",
                                  reason="restated with new " + ", ".join(f"{k}={v}" for k, v in fields.items())))
    for r, reason, dup_ref in res.get("held", []):
        decisions.append(dict(base, disposition="held", reason=reason, ref=dup_ref, side=r.get("side"),
                              company=r.get("company"), sku=r.get("sku"),
                              size=r.get("nodes") and f"{r['nodes']} nodes" or r.get("quantity")))
    summaries = []
    for r in rows:
        kind = "Demand" if r.get("side") == "Bid" else "Supply"
        summaries.append(f"{kind} · {r.get('quantity','?')}× {r.get('sku','?')} @ {r.get('price','?')} "
                         f"({r.get('company','?')}) — #{cname}")
    return decisions, summaries, leads, [r for r in rows if r.get("side") == "Bid"]


def _log(decision, dry):
    if dry:
        d = decision
        flat = re.sub(r"\s+", " ", d.get("text", ""))[:140]
        price = ("$" + str(d["price"])) if d.get("price") else ""
        print(f"[slack_intake] DRY {d['channel']} {d['sender'].split(' <')[0]}: {d['disposition']}"
              f" | {d.get('reason','')} | {d.get('side') or ''} {d.get('company') or ''} {d.get('sku') or ''}"
              f" {d.get('size') or ''} {price} | {flat}")
        return
    intake_gate.record_decision(**decision)


def main():
    ap = argparse.ArgumentParser(description="Poll desk Slack for bids/offers → order book.")
    ap.add_argument("--dry-run", action="store_true",
                    help="parse and print, do not write to the desk, the decision log or the cursors")
    ap.add_argument("--lookback", type=int, default=FIRST_RUN_LOOKBACK,
                    help="seconds to look back when a channel has no cursor yet")
    ap.add_argument("--since-days", type=float, default=None,
                    help="(with --dry-run) ignore cursors and replay this many days")
    ap.add_argument("--channels", default="",
                    help="(with --dry-run) only these channel names, comma-separated")
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--backfill", action="store_true",
                    help="with --since-days: really re-read that many days (one-off kick-off)")
    ap.add_argument("--as-user", action="store_true",
                    help="read the owner's DMs, group DMs and channels the bot is not in (user token)")
    a = ap.parse_args()
    if a.as_user:
        global STATE_FILE
        STATE_FILE = HERE / "slack_intake.user.state.json"
    if a.channels and not a.dry_run:
        ap.error("--channels only with --dry-run (other channels' cursors would not move)")

    if not SLACK_TOKENS.exists():
        print("[slack_intake] no slack token — nothing to do.")
        return 0

    try:
        sl = Slack("user") if a.as_user else Slack()
    except KeyError:
        print("[slack_intake] no user token stored; run slack-user-token oauth")
        return 78
    state = load_state()
    if a.since_days is not None:
        if not a.dry_run and not a.backfill:
            ap.error("--since-days only with --dry-run or --backfill (it would re-ingest history)")
        if a.dry_run:
            state["cursors"] = {}
        else:
            back = time.time() - a.since_days * 86400
            state["cursors"] = {k: min(float(v), back) for k, v in state["cursors"].items()}
        a.lookback = int(a.since_days * 86400)
    only = {c.strip().lstrip("#") for c in a.channels.split(",") if c.strip()}
    chans = collect(sl, state, a.lookback, only=only or None)
    failed = {cid: ch["failed"] for cid, ch in chans.items() if ch["failed"]}
    cands = sum(1 for ch in chans.values() for it in ch["new"] if not it["skip"])
    if not cands:
        if not a.dry_run:
            for cid, ch in chans.items():
                if ch["new"] and not ch["failed"]:
                    for it in ch["new"]:
                        if it["skip"] not in ("noise",):
                            _log(_skip_decision(sl, cid, ch["name"], it), False)
                        edit_done(state, cid, it["msg"])
                    state["cursors"][cid] = max([ch["last"]] + [float(it["msg"]["ts"]) for it in ch["new"]])
            save_state(state)
        print("[slack_intake] nothing new." + (f" {len(failed)} channel(s) not readable, retry next run."
                                                if failed else ""))
        return 1 if failed and len(failed) == len(chans) else 0

    try:
        desk = _get_state(DESK_URL)
    except Exception as e:
        print(f"[slack_intake] desk not reachable ({e}); retry next run.", file=sys.stderr)
        return 1

    added, updated, summaries, new_leads, booked, errors = 0, 0, [], [], [], 0
    for cid, ch in chans.items():
        if ch["failed"] or not ch["new"]:
            continue
        cname, hold = ch["name"], None
        prev_ts = ch["last"]
        for it in ch["new"]:
            m = it["msg"]
            if it["skip"]:
                if it["skip"] != "noise":
                    _log(_skip_decision(sl, cid, cname, it), a.dry_run)
                edit_done(state, cid, m)
                prev_ts = float(m["ts"])
                continue
            key = f"{cid}:{m['ts']}"
            try:
                decisions, summ, leads, bids = process(sl, desk, cid, cname, it, state, dry=a.dry_run)
            except (IntakeError, DeskWriteError) as e:
                errors += 1
                tries = state["failures"].get(key, 0) + 1
                gave_up = tries >= MAX_TRIES
                d = _skip_decision(sl, cid, cname, it)
                d.update(disposition="error",
                         reason=f"{e}" + (f"; gave up after {tries} tries" if gave_up else f"; retry next run (try {tries})"))
                _log(d, a.dry_run)
                if gave_up:
                    state["failures"].pop(key, None)
                    edit_done(state, cid, m)
                    prev_ts = float(m["ts"])
                    continue
                state["failures"][key] = tries
                hold = prev_ts
                break
            state["failures"].pop(key, None)
            edit_done(state, cid, m)
            for d in decisions:
                _log(d, a.dry_run)
                if d["disposition"].startswith("order"):
                    added += 1
                elif d["disposition"].startswith("updated"):
                    updated += 1
            summaries += summ
            new_leads += leads
            booked += bids
            prev_ts = float(m["ts"])
        newest = max(float(it["msg"]["ts"]) for it in ch["new"])
        state["cursors"][cid] = max(ch["last"], hold if hold is not None else newest)

    if not a.dry_run:
        save_state(state)

    print(f"[slack_intake] scanned {cands} order-like message(s), added {added} draft order(s), "
          f"updated {updated}, {len(new_leads)} demand lead(s), {errors} error(s)"
          + (f", {len(failed)} channel(s) not readable" if failed else "") + ".")

    if (new_leads or booked) and not a.dry_run:
        demand_leads.notify(new_leads, booked=booked)

    if added and not a.dry_run and not a.no_notify and os.path.exists(NOTIFY):
        msg = (f"📥 Desk intake — {added} draft order" +
               ("" if added == 1 else "s") + " from Slack:\n" +
               "\n".join("• " + s for s in summaries[:6]) +
               f"\n{DESK_URL}/ → Order Book (Indicative)")
        try:
            subprocess.run(["bash", NOTIFY, msg], capture_output=True, timeout=20)
        except Exception:
            pass

    return 1 if errors and not (added or updated) and errors >= cands else 0


def _skip_decision(sl, cid, cname, it):
    m = it["msg"]
    reason = it["skip"]
    disp = "not_commercial" if reason in ("no order keywords", "own workspace (outbound)") else "held"
    return dict(source="slack", msg_id=f"{cid}:{m['ts']}", channel=f"#{cname}", thread=it.get("thread_ts") or "",
                permalink=sl.permalink(cid, m["ts"], it.get("thread_ts")), sender=sl.name(m.get("user")),
                text=(m.get("text") or "")[:500], disposition=disp, reason=reason)


if __name__ == "__main__":
    sys.exit(main())

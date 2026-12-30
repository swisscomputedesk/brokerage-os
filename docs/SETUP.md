# Setup

## 1. Your Deal Desk

```bash
python3 scripts/build_app.py
python3 server/desk_server.py --company "My Desk" --example-data
```

Open http://127.0.0.1:8787. The tour starts on first load. Data lives in `~/brokerage-os-data`
(`BOS_DATA` to move it). Keep `--host 127.0.0.1`. The desk server has no login, so it should
only listen on your own machine unless a TLS proxy with authentication sits in front. For a
team, run it on a server you control behind your own sign-in, and everyone works in one desk.

Market data for the Pricing and Price indices tabs is optional: put a `market-full.json` (and
optionally `market_metrics.json`, `market_history.jsonl`) in `~/brokerage-os-data/market/`.
`scripts/fetch_market.py` downloads the public reference file.

## 2. Connect to a Counter

Ask the Counter's operator to approve your company. Then issue a Counter key on your Counter
account page.

```bash
python3 server/desk_server.py --company "My Desk" --counter https://counter.example.com --key bos_...
```

Or put `BOS_COUNTER_URL` and `BOS_COUNTER_KEY` in the environment. The key is a password for
your company on the Counter. Issuing a new one replaces the old one. The desk prints
`Counter connected` when the key works.

## 3. Connect your tools with Claude Code

1. Install Claude Code and log in.
2. Connect Gmail, Google Calendar, Google Drive, Slack and Granola as connectors. Approve each
   sign-in yourself, read-only where you can.
3. Build the `desk` CLI from `docs/DESK_API.md` so agents can read and write your desk.
4. Install the agents from `agents/` one at a time. Dry run first, then schedule.
5. For the scheduled jobs (Felix, the order gate, intake, matching, tasks) follow `docs/AUTOMATIONS.md`.

All of this runs on your machine against your desk. None of it touches the Counter. Syncing an
order stays a decision you make in the desk.

## 4. Run a Counter for others

You need a Linux server, a domain, Caddy and a Google OAuth client.

1. **Google OAuth client.** Google Cloud console, APIs and Services, Credentials, Create
   credentials, OAuth client ID, type Web application. Authorised JavaScript origin
   `https://counter.example.com`. On the consent screen choose External and publish it (email,
   profile, openid only).
2. **Code and env.**
   ```bash
   git clone https://github.com/swisscomputedesk/brokerage-os ~/brokerage-os
   cd ~/brokerage-os && python3 scripts/build_app.py
   mkdir -p ~/brokerage-os-data && cp deploy/portal.env.example ~/brokerage-os-data/portal.env
   # edit portal.env
   ```
3. **Service.**
   ```bash
   mkdir -p ~/.config/systemd/user
   cp deploy/brokerage-portal.service ~/.config/systemd/user/
   systemctl --user daemon-reload && systemctl --user enable --now brokerage-portal
   loginctl enable-linger "$USER"
   ```
4. **Caddy.** Put `deploy/Caddyfile` with your domain in `/etc/caddy/Caddyfile`, point DNS at the
   server, `sudo systemctl reload caddy`.
5. **Your own book on the Counter (optional).** Run your own desk and set `HOST_STATE` in
   `portal.env` to its `state.json`. Active and Indicative orders are shared, stripped the same way.
6. **Invite and approve.**
   ```bash
   BOS_DATA=~/brokerage-os-data bin/bos-admin invite --note "First member"
   BOS_DATA=~/brokerage-os-data bin/bos-admin approve <slug>
   ```
   Every sign-up waits until you approve it. Approval stores nothing for the member. Members run
   their own Deal Desk and connect it with a Counter key from their account page.
7. **Backups.** `deploy/backup.sh` nightly from cron. It backs up the Counter and the registry. There
   are no member desks on the server to back up.

## What the server holds

- The registry: company name, member emails, status, the hash of each Counter key.
- The Counter ledger: synced orders only, encrypted at rest with AES-256-GCM. The key is
  `$BOS_DATA/floor/floor_key` (0600). Keep it out of backups you send elsewhere.
- No desk state. The portal serves no desk app, and `/api/state` answers 410.

## Security notes

- A member's desk server sends the Counter only the `SHARED` fields of an order they sync
  (`server/desk_server.py`), so a CRM import or a contact can't be sent by accident.
- A Counter key reads the Counter and its price feed and changes that company's own orders.
- Sessions are HMAC-signed cookies, HttpOnly, Secure, SameSite=Lax.
- Writes must be same-site.
- `BOS_BLOCKED_DOMAINS` and `$BOS_DATA/portal/blocklist.txt` refuse sign-ins and team invites.

# Brokerage OS

Two parts. Your **Deal Desk** and **the Counter**. Free, open source, yours.

The Deal Desk is where you work. Order book, deals, CRM, commission, pricing, tasks. You run it
yourself, on your machine or your server, and connect it to your own mail, chat, meeting notes
and agents. Nobody else holds it.

The Counter is the shared OTC desk of a network. One order book. When you want a bid or an offer
seen, you sync it from your desk to the Counter. Members find matches there and align on deals.
That is the only shared part.

Around the desk sit the **automations**: Felix, who asks for what is missing on an order, the gate that decides
what is in the book, intake from Slack, mail and meetings, matching, tasks and the daily check-in. The code is in
`automations/`.

**The whole system in pictures, and why each part exists: https://www.swisscomputedesk.ch/bos**
The Counter: https://www.swisscomputedesk.ch/bos/counter

## Start

```bash
git clone https://github.com/swisscomputedesk/brokerage-os
cd brokerage-os
python3 scripts/build_app.py
python3 server/desk_server.py --company "My Desk" --example-data
# open http://127.0.0.1:8787
```

Python 3.10 or later. Standard library only. Your desk is a JSON file in `~/brokerage-os-data`
with revision checks and rolling backups. `--example-data` puts made-up orders on a Counter on
your own machine so you can see matching work.

## Connect to a Counter

A company admin issues a Counter key on the Counter account page. Then:

```bash
python3 server/desk_server.py --company "My Desk" --counter https://counter.example.com --key bos_...
```

Or set `BOS_COUNTER_URL` and `BOS_COUNTER_KEY`. Your desk still runs and stores everything on
your machine. Only the orders you sync go to the Counter.

## What leaves your desk

Only an order you sync, and only these fields: side, chip, size, region (region level), term,
RFS, specs, price range, commitment, status. The end party never leaves. The app sends a salted
fingerprint of it instead, and the salt stays with you, so nobody can work the name out by
guessing. Your notes and the exact location stay with you too. `server/desk_server.py`
(`SHARED`) drops any other field before it sends, and `RemoteFloor` is the only code that calls
the Counter.

On the Counter the order is stored encrypted (AES-256-GCM) and you show up as an alias.

## What is in here

| Path | What |
|---|---|
| `app/parts/` | The Deal Desk app (`head.html`, `app.js`, `matching.js`, `felix.js`, `brokeros.js`), built into `app/index.html` |
| `server/desk_server.py` | Your Deal Desk: serves the app, keeps state on your machine, talks to a Counter if you give it one |
| `server/floor.py` | The Counter: sanitiser, firm or indicative, aliases, encryption at rest, matcher |
| `server/portal.py` | For operators: Google sign-in, approval, team, Counter keys, the Counter API. Never holds a desk |
| `server/desk_mcp.py` | Your Deal Desk as an MCP server: private for your own assistant, public for your customers |
| `server/counter_mcp.py` | The Counter as an MCP server for members (the portal mounts it at `/mcp`) |
| `server/mcp_rpc.py` | The MCP core: JSON-RPC over stdio and Streamable HTTP, standard library only |
| `server/registry.py` | For operators: members, invites, approval, Counter key hashes |
| `bin/bos-admin` | Operator CLI |
| `automations/` | Felix, the order gate, the check-in, intake, matching, tasks, board upkeep, job monitoring. Start with `docs/AUTOMATIONS.md` |
| `server/felix_page.py` | The Felix page: every message he wants to send, with Send, Send edited and Reject |
| `agents/` | Claude Code agent templates: intake, meeting sync, outreach drafts, contract review, desk analyst, content, copyediting |
| `tests/` | Rules that must hold: what may enter the book, who is asked what, every write has a reason |
| `deploy/` | Caddy config, systemd unit, env example, backup script |
| `docs/` | Setup, automations, desk API, network rules, knowledge base |
| `examples/` | Made-up orders and a sample CRM file |

## Ask your desk from your AI (MCP)

MCP (Model Context Protocol) lets an assistant like Claude Code call tools. Your desk ships with an
MCP server, two ways. Private, for you: your assistant reads your whole desk, over stdio, on your
machine.

```bash
claude mcp add desk -- python3 ~/brokerage-os/server/desk_mcp.py --tenant local
```

Public, for your customers and suppliers: they ask their own assistant what you have and send you
requests. It shows only orders you ticked Public that are Active, at region level, without names.

```bash
python3 server/desk_mcp.py --public --http --port 8788 --company "My Desk" --about about.md
```

A Counter's portal serves the Counter MCP at `/mcp` for members with their Counter key. Setup,
every tool and the security notes: `docs/MCP.md`.

## Firm and indicative

An order is indicative until seven things are on file: a written commitment (mandate or LOI,
signed term sheet, or deposit), the end party, nodes, RFS window, price range, tech specs and
term. Then it is firm. The code checks this itself (`server/floor.py`, `CRITERIA`).

## Matching

Same chip family, compatible regions, then price. Cross when the bid's top reaches the offer's
bottom. Near when the gap is within 12 percent. Open when one side has no price. Firm against
firm ranks first.

## License

Apache License 2.0. See `LICENSE` and `NOTICE`. No customer data in here. Everything in
`examples/` and the in-app example data is made up and marked as such.

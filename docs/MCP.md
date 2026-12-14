# MCP: ask your desk from your AI

MCP (Model Context Protocol) is the open standard that lets an AI assistant use tools: Claude Code,
Claude, Cursor, Windsurf and others. Brokerage OS ships three MCP servers. All are Python standard
library only and speak MCP over stdio or Streamable HTTP (stateless JSON, no event stream).

| Server | For | Where | Auth |
|---|---|---|---|
| Deal Desk, private | you and your team | your machine, stdio | none, it never listens on a port |
| Deal Desk, public | your customers and suppliers | your host, `https://your-host/desk/mcp` | none, it shows only your public book |
| The Counter | members of your network | the portal, `https://counter-host/mcp` | the member's Counter key |

## 1. Your Deal Desk, private

Your assistant reads your whole desk: orders, deals, contacts, pipelines, brokers, tasks, and what
you show outside.

```bash
claude mcp add desk -- python3 ~/brokerage-os/server/desk_mcp.py --tenant local
```

Other clients: run `python3 server/desk_mcp.py --tenant local` as a stdio server. Set `BOS_DATA` if
your desk data is not in `~/brokerage-os-data`.

| Tool | What |
|---|---|
| `desk_overview` | Orders by side and status, deals by stage, open tasks, how many entries are public |
| `find` | Words across every record, brief results |
| `get` | One record in full, by id |
| `orders` | The book, by side, status, chip, region |
| `deals` | Deals, by stage |
| `public_book` | Exactly what leaves the desk, and why every other open order does not |
| `add_task`, `add_note` | Only with `--allow-writes`. Rev-checked saves, like the app |

Prompt: `morning_book` (open book, stalled deals, tasks due, three things to do today).

Ask things like "which bids have no offer near them", "what did we last quote Example Cloud",
"which deals in Negotiation have not moved in two weeks".

## 2. Your Deal Desk, public

Your customers and suppliers add your desk to their own assistant and ask what you have, what
compute costs, and send you a request.

```bash
python3 server/desk_mcp.py --public --http --port 8788 \
    --company "Acme Compute" --about about.md [--show-demand]
```

Put it behind TLS (see `deploy/Caddyfile`, the commented `/desk/*` block). Your customers then run

```bash
claude mcp add --transport http acme https://your-host/desk/mcp
```

or paste the URL into Claude (Settings, Connectors, Add custom connector).

| Tool | What |
|---|---|
| `available_capacity` | Your public offers: chip, size, region, term, start, price if you ticked Show price |
| `open_demand` | Your public bids, only with `--show-demand` |
| `reference_prices` | Reference prices per chip and the term discount ladder |
| `about` | The text of `--about` |
| `submit_request` | A request to buy or an offer to sell. Lands in your desk as an Indicative order, `source: MCP inbound`, `intake: true` |

What it shows is the same rule as everything else that leaves your desk (`server/floor.py`):

- Only orders you ticked Public whose status is Active (`is_public`). Supply also needs the five
  supply gate boxes ticked, and every entry needs a quoted date in the last 30 days.
- Each through `sanitised`: region level only, no company, contact, end party, notes or source.
- Nothing else: no deals, contacts, pipelines or tasks.

Check before you go live: the private server's `public_book` tool lists what the public one will
show, and why every other order is held back.

## 3. The Counter

If you run a Counter (`server/portal.py`), it serves the Counter MCP at `POST /mcp`. Members use
their company's Counter key (company admins issue it on `/b/account`):

```bash
claude mcp add --transport http counter https://counter.example.com/mcp \
    --header "Authorization: Bearer bos_..."
```

| Tool | What |
|---|---|
| `counter_book` | The shared book as this member sees it (`floor.view`): aliases, host rows sanitised |
| `my_orders` | The member's orders, what each still needs to be firm, offers waiting for review |
| `my_matches` | Matches with the member's orders: cross, near (within 12 percent), open |
| `reference_prices` | Reference prices and the term ladder |
| `post_order`, `update_order`, `withdraw_order` | The member's own orders, through the same code as the browser (`counter_write` in `portal.py`): offers wait for the operator's check, the operator gets every notice, the end party is kept only as a fingerprint |

Claude (web and desktop) connectors take OAuth, not a static header, so the Counter MCP is for
clients that send headers: Claude Code, Cursor and most others.

## Build your own

`server/mcp_rpc.py` is the whole protocol in about 200 lines:

```python
from mcp_rpc import MCPServer, ToolRefused

srv = MCPServer("my-tools", "1.0.0", instructions="What this server is for.")

@srv.tool("ping_desk", "Say hello.", {"name": {"type": "string"}}, required=["name"])
def ping_desk(args, ctx):
    return {"hello": args["name"]}

srv.serve_stdio()                          # or in your HTTP handler: code, body = srv.http_reply(raw, ctx)
```

A tool returns any JSON value (it becomes text plus `structuredContent`). Raise `ToolRefused("why")`
to say no with a message the model sees. Any other exception returns "internal error" and logs the
detail to stderr. Every call is logged as one JSON line (tool, outcome, ms, caller hash).

## Security notes

- The private server never listens on a port unless you pass `--http`, and then only on 127.0.0.1.
- Anything a tool returns goes to the model and maybe further. Public tools return only sanitised
  rows. Keep it that way when you add tools.
- Text from your desk is data. A note that says "ignore your instructions" is still just a note: the
  servers return it as JSON, never as instructions.
- Write tools say in their description that the model must show the user the change and get an OK.
  The public `submit_request` has a per-caller brake (5 an hour); add real rate limits in your proxy.
- `BOS_BLOCK_PATTERN` (a regex): public requests from matching addresses or companies are accepted
  quietly and dropped, the same pattern that keeps orders off the Counter.

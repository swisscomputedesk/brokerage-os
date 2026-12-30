# Automations

The desk app works on its own. This folder is what keeps it current without typing: the code a working GPU
brokerage runs every day, with its names, ids and paths taken out. The picture of how the parts fit together,
and why each one exists, is at **https://www.swisscomputedesk.ch/bos**.

## Three rules in every file

1. **Nothing goes out without a yes.** A job proposes (F1, S1, C1, U1) and a person approves.
2. **No value without a quote.** What a model reads out of a message is only used if the words are really there.
3. **Every write says why.** `desk_api.set_fields(..., why=, src=)` keeps the reason and the link on the item.

## Set up

```bash
mkdir -p ~/brokerage-os-data/secrets && chmod 700 ~/brokerage-os-data/secrets
cp automations/config.example.json ~/brokerage-os-data/config.json      # fill in what you have
python3 -m unittest discover tests                                       # no network, no Slack, no model
```

| You want | Put this in place |
|---|---|
| Slack (intake, Felix, approvals) | a Slack app with a bot token in `secrets/slack_tokens.json`: `{"bot": "xoxb-..."}`, channel ids in `config.json` |
| Mail, Drive | `secrets/google_token.json`, see `google_client.py` |
| Model calls | the `claude` command signed in on the machine. `llm_common.py` can also use an API key or a local model |
| Meetings | markdown notes in `<notes_dir>/meetings`, one file per meeting with the transcript below the notes |

Python 3.10 or later. Google needs `google-api-python-client google-auth`, @Felix needs `slack_sdk`, the rest is
standard library. The locks use `flock`, so run the jobs on Linux.

Then take `crontab.example`. Switch on one job, read what it writes for a week, switch on the next. A good order:
`slack_intake`, `order_book gate`, `order_book_checkin`, `felix`, `desk_sweep`, the rest.

To see the Felix page before you connect Slack:

```bash
mkdir -p ~/brokerage-os-data/felix && cp examples/felix-inbox.json ~/brokerage-os-data/felix/inbox.json
```

Restart the desk and open `/felix`. Everything in that file is made up.

## What is here

### Felix

| File | What it does |
|---|---|
| [`felix.py`](../automations/felix.py) | Felix, the order follow-up assistant in Slack. |
| [`felix_catalog.py`](../automations/felix_catalog.py) | The questions: which facts an order needs, how to ask for each one, and what counts as an answer. |
| [`felix_side.py`](../automations/felix_side.py) | Is this party buying or selling? Stops a buyer from getting a seller's question and the other way round. |
| [`felix_said.py`](../automations/felix_said.py) | What did they already say? Finds answers already given in the conversation so nobody is asked twice. |
| [`felix_repeat.py`](../automations/felix_repeat.py) | Has this been asked before? Compares a draft with everything already sent in the channel. |
| [`felix_closure.py`](../automations/felix_closure.py) | Is the order over? Reads the channel, the board, mail and calls before every message. |
| [`felix_board.py`](../automations/felix_board.py) | The Felix board: one Slack canvas, rewritten on every run, with what waits, what runs and what is done. |
| [`felix_inbox.py`](../automations/felix_inbox.py) | The Felix page of the desk: every waiting draft next to the order and the last messages of the channel. |
| [`felix_jobs.py`](../automations/felix_jobs.py) | @Felix in Slack: every mention becomes a tracked job with a reply, an action or a question to the owner. |
| [`felix_live.py`](../automations/felix_live.py) | Slack Socket Mode listener that wakes felix_jobs.py the moment somebody mentions Felix. |
| [`felix_lessons.py`](../automations/felix_lessons.py) | Weekly review of every rejected or rewritten draft: groups them into patterns for a person to fix in code. |

### Order book

| File | What it does |
|---|---|
| [`order_book.py`](../automations/order_book.py) | The gate between Indicative and Active. |
| [`order_book_overview.py`](../automations/order_book_overview.py) | One Slack post that always shows the current book, edited in place. |
| [`order_book_checkin.py`](../automations/order_book_checkin.py) | The agenda for the daily walk through the book: what is open, what is stale, what nobody chases. |
| [`checkin_reader.py`](../automations/checkin_reader.py) | Reads the recording of the check-in and turns what the owner said into changes C1, C2, ... |
| [`tear_sheet.py`](../automations/tear_sheet.py) | Makes an anonymised one-page PDF of selected offers. Needs your own HTML template (see BRAND). |

### Desk

| File | What it does |
|---|---|
| [`desk_api.py`](../automations/desk_api.py) | The one way a script writes to the desk: read, change, write with a revision check, always with a reason. |
| [`desk_set_stage.py`](../automations/desk_set_stage.py) | Move a deal, an account or a broker to another stage from the command line, with --why and --src. |
| [`desk_sweep.py`](../automations/desk_sweep.py) | Reads new mail, Slack and meetings and brings the board up to date. |
| [`desk_lint.py`](../automations/desk_lint.py) | Checks the board against itself: stale stages, missing values, contradictions, changes without a reason. |
| [`dealdesk_replies.py`](../automations/dealdesk_replies.py) | Reads `approve S3`, `reject S5 because ...` in the Slack channel and acts on it. |
| [`journal.py`](../automations/journal.py) | Who changed what, when and why, kept on the item itself. |
| [`sku.py`](../automations/sku.py) | One readable, unique code per order: side, chip, size, region, term. |
| [`pipeline_add.py`](../automations/pipeline_add.py) | Put a company on the first stage of a pipeline: pipeline_add.py customer "Acme" --next-step "..." |

### Intake

| File | What it does |
|---|---|
| [`intake.py`](../automations/intake.py) | Turns free text into structured orders. The model may only use what the text says. |
| [`intake_gate.py`](../automations/intake_gate.py) | Decides what may become an order: a real party, a real size, a real chip, not a duplicate, not our own message. |
| [`demand_leads.py`](../automations/demand_leads.py) | Holding list for requests that are too thin to be an order yet. |
| [`slack_intake.py`](../automations/slack_intake.py) | Reads every shared Slack channel, finds bids, offers and changes to known orders. |
| [`mail_intake.py`](../automations/mail_intake.py) | The same for the mailbox: classifies each mail, then reads orders out of the commercial ones. |
| [`gmail_ingest.py`](../automations/gmail_ingest.py) | Small helpers to read a Gmail message: headers, text body, attachments. |
| [`attachment_intake.py`](../automations/attachment_intake.py) | Finds contracts and spec sheets attached to mails, proposes the right Drive folder, files on a yes. |
| [`inbound_reconcile.py`](../automations/inbound_reconcile.py) | The safety net: every inbound message has to end up linked to something. What does not is listed as U1, U2, ... |
| [`granola_desk_sync.py`](../automations/granola_desk_sync.py) | Reads each meeting note and transcript and updates the accounts that were really discussed. |
| [`conversation_sync.py`](../automations/conversation_sync.py) | Keeps one status page per counterparty from mail and Slack: terms, open points, next step. |

### Matching

| File | What it does |
|---|---|
| [`match_core.py`](../automations/match_core.py) | Shared parts of matching: chip and region names, party names, the evidence store. |
| [`match_ingest.py`](../automations/match_ingest.py) | Collects the evidence: Slack, mail, meetings, orders, deals. |
| [`match_profiles.py`](../automations/match_profiles.py) | Builds one profile per party from that evidence: what they buy, what they sell, how serious they are. |
| [`match_engine.py`](../automations/match_engine.py) | Ranks parties for an offer or a bid. |
| [`match_learn.py`](../automations/match_learn.py) | Nightly: reads how each match went and refits the weights. Small steps, checked against a golden set. |

### Tasks

| File | What it does |
|---|---|
| [`task_gate.py`](../automations/task_gate.py) | Decides whether something said in a meeting, mail or Slack is a task for the owner, something to wait for, or noise. |
| [`task_sync.py`](../automations/task_sync.py) | Keeps desk tasks and markdown task files the same in both directions. |

### Outreach

| File | What it does |
|---|---|
| [`compute_radar.py`](../automations/compute_radar.py) | Finds companies that will need compute soon (funding news, filings, hiring) and proposes a first mail. |
| [`checkin_suggest.py`](../automations/checkin_suggest.py) | Who among the partners has not heard from us for too long, with a suggested line. |

### Content

| File | What it does |
|---|---|
| [`content_desk.py`](../automations/content_desk.py) | One post idea a day from the desk's own notes and prices. Checks that no private name or number is in it. |

### Shared

| File | What it does |
|---|---|
| [`llm_common.py`](../automations/llm_common.py) | Every model call goes through here: JSON judgments, drafts and research agents. |
| [`job_health.py`](../automations/job_health.py) | Alerts when a job stops succeeding. Judges by the last success, never by a running process or a fresh log. |
| [`jobrun.py`](../automations/jobrun.py) | Wraps a scheduled command and records whether it succeeded: jobrun.py <name> <command> |
| [`agent_scorecard.py`](../automations/agent_scorecard.py) | Weekly: re-runs the test cases of every agent and reports what got worse. |
| [`slack_http.py`](../automations/slack_http.py) | Slack requests with retries when Slack asks to slow down. |
| [`slack_blocks.py`](../automations/slack_blocks.py) | Turns Slack rich text and forwarded messages into plain text. |
| [`capacity_common.py`](../automations/capacity_common.py) | Google Sheets with a shared budget per minute and retries that never repeat an unsafe write. |

## What is not here, and why

- **Weights learned from real deals.** `match_engine.py` starts with neutral weights. `match_learn.py` fits them to yours.
- **The outreach batch.** It is built around one desk's prospect lists. `agents/outreach.md` is the reusable part.
- **Capacity sheets and one-page templates.** They depend on your own Drive and brand. `tear_sheet.py` shows how one is filled.
- **Comments.** They named parties and incidents, so they were removed. Each file starts with what it is for.

This code was written for one desk. It was changed to read every name from a config file and it is tested against an
empty desk. The parts that need Slack, Google or a model were not tested on anybody else's accounts. Dry-run first
(`--dry`, `--dry-run`).

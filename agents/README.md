# Agent templates

Each file is a system prompt for a Claude Code subagent (copy into `~/.claude/agents/` or your
project's `.claude/agents/`). They share three rules:

1. **Draft, never send.** Agents write to your desk and draft messages. Sending mail, posting in
   Slack, sharing files and syncing an order to the Counter stay with you.
2. **Read through connectors.** Gmail, Calendar, Drive, Slack and Granola through MCP, the desk
   through the `desk` CLI (docs/DESK_API.md), optionally the knowledge base through its MCP.
3. **Say where it came from.** Every order, stage change or task an agent writes carries a link or
   reference to its source.

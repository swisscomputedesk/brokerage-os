# Knowledge base (optional)

For desks that want every mail, meeting note, contract and deal searchable by their agents.

- **Postgres 16 + pgvector.** `sudo apt install postgresql-16 postgresql-16-pgvector`, then
  `CREATE EXTENSION vector;`
- **Schema.** One `documents` table (id, source, title, body, created_at, metadata jsonb), one
  `chunks` table (document_id, text, embedding vector(1024), tsv tsvector), and one `parties` table
  (name, category, region, context). Index `chunks` with HNSW on `embedding` and GIN on `tsv`.
- **Loaders.** Small scripts that read your desk state (`/api/state`), Granola notes (Granola MCP),
  Drive documents (Drive connector) and mail threads, split them into chunks, embed and upsert.
  Run them from cron every few minutes. Keep a hash per document so unchanged ones are skipped.
- **Search.** Hybrid: full-text rank plus vector similarity, then rerank the top results.
- **MCP server.** Expose three tools to Claude Code: `party(name)` (everything about one company),
  `search(query)` and read-only `sql(query)`. Agents call those instead of reading files.
- **Privacy.** Keep it on your own machine. Personal notes in a separate schema or database that
  agents cannot read.

Claude Code can build all of this for you with prompt 9 in the docs.

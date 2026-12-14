# 40 — Cutover: Postgres default for server deployments, deploy tickets adjusted, docs

Ticket: issue #92 (Postgres migration epic, unattended execution — gates are the
review; the last epic ticket). Goal: flip the served default for server deployments
to Postgres while the dual adapter stays — SQLite remains the fresh-clone local/dev
path with zero cloud dependency — and retire the SQLite-first assumptions in
`fly.toml` and the deployment docs.

## What was built

- **Server mode.** `config.server_mode()` reads `NDIS_SERVER` (truthy). A server
  deployment reads Postgres only: `create_app()` fails fast with a clear
  `RuntimeError` when `NDIS_SERVER` is set without `NDIS_DATABASE_URL` — startup,
  not first request, is the place a misconfiguration must surface (a Fly machine
  crash-loops visibly instead of silently serving the SQLite fallback).
- **One URL drives every database role.** On a server deployment the rule index and
  the query-time embedding cache follow the served database:
  `config.rule_index_database_url()` returns `NDIS_RULE_INDEX_URL` when set, else
  `NDIS_DATABASE_URL` under `NDIS_SERVER`, else empty (the sqlite-vec file). One fly
  secret therefore covers the application tables, the pgvector index + query cache
  (ticket 37) and the chat checkpoints (ticket 38). `NDIS_RULE_INDEX_URL` still
  overrides a deliberately split setup, and — pinned by a test — pointing a *local*
  process at Postgres without `NDIS_SERVER` keeps the sqlite-vec index selection
  unchanged, so no existing local/dev behaviour moved.
- **`GET /meta` reports the backend.** New `database: "postgres" | "sqlite"` field
  next to `chat_memory` (schema regenerated; the front end consumes nothing new).
  The smoke assertion the ticket asked for — "/meta reports db backend" — is now a
  field, not an inference from the chat-memory disclosure.
- **`fly.toml`.** `[env]` keeps only `NDIS_SERVER=1` and the file-artifact paths
  (`REGISTER_CSV_PATH`, `EXTRACTION_DIR`, `PAGES_DIR`); `NDIS_DB_PATH`,
  `RULE_INDEX_PATH` and `EMBEDDING_CACHE_PATH` are gone — the databases all live
  behind the `NDIS_DATABASE_URL` fly secret. The volume keeps the files only.
- **Docs.** AGENTS.md env facts, README (env paragraph, a "Serving from Postgres"
  runbook block, the stale "chat memory never survives a restart" Not-built-yet
  bullet corrected), `docs/deploy.md` (architecture, volume layout, secrets list,
  runbook), `.env.example` (both new envs).

## Verification (gates are the review)

- Full chain on both backends: default SQLite (1013 passed / 28 skipped) and
  `NDIS_TEST_DB_BACKEND=postgres` (1049 passed / 2 skipped). The one red
  `test_rule_store_latency` run on Postgres was a load flake — green twice after
  (isolated and full-chain); the p95 budget is wall-clock sensitive.
- Slow eval gate once before push: `uv run pytest -m eval --no-cov` — 16 passed /
  2 skipped (13:24). The register-backed suites read the SQLite snapshot directly by
  design (golden/parity build their engines from `NDIS_DB_PATH`), so "retrieval +
  chat-memory on Postgres" is proven by the Postgres-backend gate (contract, parity,
  latency, and the ticket-38 checkpointer suites), not by re-pointing the evals.
- Smoke on a real uvicorn, after running the ticket-39 migration into the local
  pgvector Docker (`ndis_cutover`, 20/20 verification checks): with
  `NDIS_SERVER=1` + `NDIS_DATABASE_URL` — `/meta` reports
  `database: "postgres"`, `chat_memory: "postgres"`; `/ask` provider question
  answered from the migrated register (20 providers near 4101); `/ask` rule question
  answered with 2 citations through the pgvector index; `/chat` two turns with the
  follow-up rewritten in context from the Postgres checkpointer (`checkpoints`
  populated). Without any env: `/meta` reports `database: "sqlite"`.
- The real Cloud SQL run stays with the owner (ticket 35 provisioning); this ticket
  proves the identical path against the migrated local Postgres.

## Follow-ups (not ticketed)

- `evals/test_ask_golden.py` / `test_ask_graph_parity.py` still build SQLite engines
  directly; an eval run against a migrated Postgres register would need them to go
  through the composition root.
- `scripts/rule_retrieval_report.py` and `evals/test_rule_retrieval.py` remain
  sqlite-vec-only (ticket 37 follow-up, unchanged).
- The `/meta` `database` field is stringly typed like `chat_memory` — deliberate
  (plain disclosure, no enum drift); a consumer wanting guarantees should treat
  unknown values as "not Postgres".

Part of the **Postgres migration epic** (decided 2026-12-14; unattended execution — gates are the review). Goal: the suite runs green on **both** SQLite and Postgres so every later ticket is verified on the target dialect.

## Scope

- Sweep SQLite-only constructs out of repositories/queries (dialect-specific SQL, PRAGMAs, json1 usage, autoincrement assumptions). Repositories stay behind their ports — `domain`/`application` untouched.
- `config.py` gains `NDIS_DATABASE_URL` (empty default → SQLite paths unchanged, so the running app and the current Fly scaffold are unaffected).
- pytest fixture parametrization `db_backend`: `sqlite` (default, fast) and `postgres` via a `pgvector/pgvector:pg16` service container; fixtures create/drop schema per test as today.
- New **required** CI job running the full gate chain with `db_backend=postgres`.

## AC

- [ ] Full suite green on sqlite AND postgres locally and in CI; the postgres job is required for merge.
- [ ] SQLite remains the default for speed; no behavior change on the current app.
- [ ] Coverage gate unchanged; import-linter contract unchanged; AGENTS.md env facts updated.

## Gates

Full chain twice (both backends).

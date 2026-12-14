Part of the **Postgres migration epic** (decided 2026-12-14; unattended execution — gates are the review). Last ticket in the epic: flips the default backend to Postgres and retires the SQLite-first assumptions in deploy/docs.

## Scope

- `config.py`: server deployments require `NDIS_DATABASE_URL`; SQLite paths remain as the documented local/dev fallback (dual adapter stays, per the cutover decision).
- `fly.toml` env updates: `DATABASE_URL` fly secret (SSL) replaces the `NDIS_DB_PATH`/`RULE_INDEX_PATH` DB roles; the volume keeps `pages/`, `extraction/`, `register.csv`.
- Docs: AGENTS.md env facts, README runbook, STATE.md decision entry ("Postgres migration, decided 2026-12-14"); reconcile the scope notes on #76 and #77 (ticket 27 gains `DATABASE_URL`).
- Verification: full gate chain, fast evals in CI, **full slow eval gate once before push**; smoke `/meta` (reports db backend), `/ask`, `/chat`.

## AC

- [ ] Fresh-clone dev path works on SQLite with zero GCP dependency.
- [ ] Server deployment reads Postgres only; smoke green.
- [ ] Slow evals green with the retrieval + chat-memory paths on Postgres.
- [ ] AGENTS.md, README, STATE.md updated.

## Gates

Full chain on both backends; slow eval gate once before push.

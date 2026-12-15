Part of the **Postgres migration epic** (follow-on to ticket 40's cutover). Owner
decision 2026-12-15: go **all-Google** — Cloud Run hosts the app, Cloud SQL Postgres
stays the database, GCS replaces the Fly volume. Fly.io is retired; one vendor, one
bill, no cross-cloud DB access.

## Scope

- Delete `fly.toml`. The multi-stage `Dockerfile` stays — Cloud Run deploys the same
  image; `CMD` must listen on Cloud Run's `PORT` (`--port ${PORT:-8000}`).
- File artifacts move to **GCS** (read-only volume mount or image-baked): `pages/`,
  `extraction/`, `register.csv`. Nothing under `data/private/` ships to git; the
  bucket holds only what the volume held.
- Secrets: **Secret Manager** instead of `fly secrets`, exposed as Cloud Run env
  vars: `NDIS_DATABASE_URL` (+ the Cloud SQL unix socket, no public DB IP),
  `LLM_BASE_URL`, `LLM_MODEL`, `EMBED_MODEL`, `LLM_API_KEY`, optional Langfuse keys.
- Docs: rewrite `docs/deploy.md` as the Cloud Run plan (same locked-decision
  structure, `gcloud run deploy` runbook, revision rollback replaces `fly rollback`);
  update `docs/runbooks/migrate-to-cloud-sql.md` connectivity (Cloud Run reaches
  Cloud SQL over the unix socket — delete the Fly public-IP/allowlist path);
  AGENTS.md, README, `.env.example`, STATE.md decision entry.
- Comments that name Fly keep the fact, drop the platform (`X-Accel-Buffering`
  is any reverse proxy; "one fly secret" becomes "one secret").
- Local/dev SQLite path unchanged: zero GCP dependency on a fresh clone.

## AC

- [ ] No `fly.toml`; `grep -ri fly` touches only historical/harness notes.
- [ ] Dockerfile serves `PORT` correctly (`docker run -e PORT=8080` smoke).
- [ ] `docs/deploy.md` is the Cloud Run plan; runbook commands verified by hand
      against the real project before the first real deploy (ticket 28's AC moves).
- [ ] AGENTS.md, README, STATE.md, `.env.example` updated.

## Gates

Full chain (docs+Dockerfile+comments only, so compile/test gates should pass
untouched); no `web/` change.

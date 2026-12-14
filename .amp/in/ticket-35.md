Part of the **Postgres migration epic** (decided 2026-12-14). The ONLY owner-touch ticket in the epic — everything else runs unattended.

## Owner steps (committed as a runbook in `docs/`)

1. Create/select a GCP project; enable billing and the Cloud SQL Admin API.
2. Create a Cloud SQL **PostgreSQL 16** instance: smallest tier (db-f1-micro class, ~US$10–15/mo expected), single zone (no HA), automated backups on, storage auto-increase on.
3. `CREATE EXTENSION vector;` on the instance (pgvector is supported on Cloud SQL Postgres 16).
4. Create a dedicated DB user with a strong password; enforce SSL.
5. Service account with Cloud SQL Client role → JSON key → GitHub secret `GCP_SA_KEY`.
6. Record instance connection name, public IP and DB name for the migration (39) and cutover (40) tickets.

## AC

- [ ] Runbook committed under `docs/`, including cost expectations and the rollback note (drop-and-recreate instance = clean slate).
- [ ] Read-only CI smoke: a `workflow_dispatch` job lists the instance via `gcloud` using `GCP_SA_KEY` — proves the key works without touching data.
- [ ] No secrets in git; key files stay local.

## Notes

- CI tests never talk to this instance — they use a local `pgvector/pgvector:pg16` service container. Only the migration run and cutover touch Cloud SQL (via Cloud SQL Auth Proxy where IP allowlisting is impractical, e.g. Actions runners).
- Blocked on owner action; mark `blocked` until the instance exists.

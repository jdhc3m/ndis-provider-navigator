# Deployment plan — Cloud Run path (all-Google)

Decided 2026-12-15 with the owner. Supersedes the 2026-11-24 Fly.io path:
go **all-Google** — Cloud Run hosts the app, Cloud SQL Postgres stays the
database (the 2026-12-14 migration epic, cutover ticket 40), and GCS replaces
the Fly volume. One vendor, one bill, and the app reaches the database over
Google's internal network — no public DB IP, no cross-cloud allowlisting.
`fly.toml` is deleted; the multi-stage `Dockerfile` stays (Cloud Run deploys
the same image).

## Locked decisions

- **Platform:** Cloud Run (`australia-southeast1`). Per-request billing scales
  to true zero when idle; revisions give instant rollback. Cheap-VPS and
  Mac-tunnel remain the fallback sketches, not the path.
- **Audience:** fully public — Epic B tickets are launch blockers, not
  follow-ups.
- **Domain:** `*.run.app` for launch. A custom domain is a later add-on: the
  free route is a Firebase Hosting proxy in front of the service; a load
  balancer is the paid route (see bottom).
- **Data:** derive-and-ship. The scraper (`collect_pages`) and extraction
  are build-time pipelines on the Mac; the server only reads materialized
  files. Zero LLM spend at deploy. Nothing under `data/private/` enters
  git (`scripts/check_private_data.py`); `data/private/cost/` stays home.
- **Spend cap:** provider-side budget alert \$10 / hard cap \$15 per month
  on the Gemini key, plus an app-level deterministic daily guardrail
  (ticket 29) so a bug or abuser cannot outrun the console cap.
- **Done means:** HTTPS URL reachable, full gate chain + slow eval gate
  green, smoke tests pass.

## Architecture on Cloud Run

One service (1 vCPU, 512MB, region `australia-southeast1`, no min
instances), serving the single `uvicorn` process built by the repo
`Dockerfile` — it listens on Cloud Run's injected `PORT` and falls back to
8000 locally. The service is stateless for data:

- **Databases:** one Cloud SQL Postgres 16 + pgvector instance behind
  `NDIS_DATABASE_URL` — the application tables, the pgvector rule index +
  query-time embedding cache, and the LangGraph chat checkpoints. The
  service connects over the **Cloud SQL unix socket** (unix domain socket
  mount, no public IP); conversations survive restarts, disclosed via
  `GET /meta` (`chat_memory: "postgres"`, `database: "postgres"`).
- **File artifacts:** a GCS bucket mounted read-only via the Cloud Run GCS
  volume mount (or baked into the image — decide at first deploy; the mount
  keeps images small). Layout at the mount root mirrors the old volume:

  ```
  /mnt/bucket/register.csv          (register snapshot date source)
  /mnt/bucket/pages/                (page text; verbatim quote re-verification reads it live)
  /mnt/bucket/extraction/           (per-provider extraction cache)
  ```

- **Local/dev:** SQLite files stay the fallback on a checkout; nothing
  database-shaped ships to the bucket. A fresh clone needs zero GCP
  dependency.

Env wiring (`--set-env-vars`): `NDIS_SERVER`, `REGISTER_CSV_PATH`,
`EXTRACTION_DIR`, `PAGES_DIR`. Secrets (Secret Manager, exposed as service
env vars): `NDIS_DATABASE_URL`, `LLM_BASE_URL`, `LLM_MODEL`, `EMBED_MODEL`,
`LLM_API_KEY`, optional Langfuse keys. Never in git, never in plain
env vars.

## Runbook (first deploy)

```bash
# One-time: the bucket and the secrets.
gcloud storage buckets create gs://ndis-navigator-data \
  --location=australia-southeast1 --uniform-bucket-level-settings
gcloud storage rsync data/public gs://ndis-navigator-data --recursive   # register.csv
gcloud storage rsync data/private/pages  gs://ndis-navigator-data/pages     --recursive
gcloud storage rsync data/private/extraction gs://ndis-navigator-data/extraction --recursive
printf '%s' "postgresql://.../ndis?sslmode=verify-full" | gcloud secrets create NDIS_DATABASE_URL --data-file=-
gcloud secrets create LLM_API_KEY --data-file=-   # + LLM_BASE_URL, LLM_MODEL, EMBED_MODEL, Langfuse

# Deploy: build from the repo Dockerfile, mount the bucket read-only, wire the socket.
gcloud run deploy ndis-navigator \
  --source . --region australia-southeast1 \
  --allow-unauthenticated --cpu 1 --memory 512Mi --no-min-instances \
  --add-cloudsql-instances PROJECT:australia-southeast1:INSTANCE \
  --add-volume name=data,type=cloud-storage,bucket=ndis-navigator-data,readonly=true \
  --add-volume-mount name=data,mount-path=/mnt/bucket \
  --set-env-vars NDIS_SERVER=1,REGISTER_CSV_PATH=/mnt/bucket/register.csv,EXTRACTION_DIR=/mnt/bucket/extraction,PAGES_DIR=/mnt/bucket/pages \
  --set-secrets NDIS_DATABASE_URL=NDIS_DATABASE_URL:latest,LLM_API_KEY=LLM_API_KEY:latest

# Rollback is one command — Cloud Run revisions.
gcloud run services update-traffic ndis-navigator --to-revisions REVISION=100
```

`NDIS_DATABASE_URL` is the single database credential since the cutover
(ticket 40): the app refuses to start without it (`NDIS_SERVER=1`), and the
rule index, query-time embedding cache and chat checkpoints follow the same
database — no SQLite files on the bucket.

Deploy-time facts to keep honest in the demo clip: image build is minutes;
revision cutover is seconds. Claim "deploy ~60–90s, rollback <15s", not
"N seconds".

## Branch/deploy strategy

Trunk-based, no `develop`. `ticket/NN-slug` → PR → `main`; `main` is
always deployable and only `main` deploys (ticket 32 gates deploys on the
quality job). Deployed releases are identified by git history + `gcloud run
revisions list`; rolling a revision back is the incident path.

## Custom domain later (~30 min, free route)

1. Buy the name (~A$15/yr) at any registrar.
2. Firebase Hosting: create a site, point it at the Cloud Run service
   (`firebase.json` rewrites), add the A/CNAME records the console prints —
   Firebase provisions and renews the Let's Encrypt certificate.
3. No code changes — the front end is same-origin, so no CORS or URL
   changes either.

# Deployment plan — Google Cloud Run

Decided 2026-11-24 with the owner (Fly.io); **2026-12-16 the serving side moved
to Google Cloud Run too** (ticket 41, issue #105): the database and the LLM key
already lived on Google after the Postgres migration epic, so one platform runs
everything. Tickets 25–33 (issues #75–#83) remain the historical record; their
Fly mechanics are superseded below.

## Locked decisions

- **Platform:** Google Cloud Run (Fly.io retired). The single-process,
  scale-to-zero model matches the app; TLS is automatic on `*.run.app`; deploys
  and rollback are `gcloud` one-liners. The data layer lives in Cloud SQL
  Postgres 16 + pgvector (the 2026-12-14 migration epic, cutover ticket 40).
- **Audience:** fully public — Epic B tickets are launch blockers, not
  follow-ups.
- **Domain:** `*.run.app` for launch; a custom domain is a domain-mapping
  add-on later (see bottom).
- **Data:** derive-and-ship. The scraper (`collect_pages`) and extraction are
  build-time pipelines on the Mac; the server only reads materialized files
  from a GCS bucket. Zero LLM spend at deploy. Nothing under `data/private/`
  enters git (`scripts/check_private_data.py`); `data/private/cost/` stays
  home.
- **Spend cap:** provider-side budget alert \$10 / hard cap \$15 per month on
  the Gemini key, plus an app-level deterministic daily guardrail (ticket 29)
  so a bug or abuser cannot outrun the console cap.
- **Done means:** HTTPS URL reachable, full gate chain + slow eval gate
  green, smoke tests pass.

## Architecture on Cloud Run

One Cloud Run service (`deploy/service.yaml`, region `australia-southeast1`,
1 vCPU / 1Gi, scale 0→3) serving `uvicorn` (single worker) from the same
multi-stage Dockerfile ticket 25 built. File artifacts come from a GCS bucket
mounted read-only via the GCS FUSE CSI volume at `/data`:

```
/data/public/register.csv          (register snapshot date source)
/data/private/pages/               (page text; verbatim quote re-verification reads it live)
/data/private/extraction/          (per-provider extraction cache)
```

The databases all live behind one URL — the `NDIS_DATABASE_URL` secret
(Secret Manager), pointing at the Cloud SQL instance over the private channel
(`/cloudsql/PROJECT:REGION:INSTANCE` unix socket via the service's
`cloudsql-instances` annotation): the application tables, the pgvector rule
index + query-time embedding cache, and the LangGraph chat checkpoints. No
public IP on the instance, no allowlist, no `sslmode=verify-full` client
setup; conversations live in the Postgres checkpointer and survive restarts,
disclosed via `GET /meta` (`chat_memory: "postgres"`, `database: "postgres"`).
The SQLite files (`ndis.db`, `rule_index.db`, `embedding_cache.db`, the Maps
export) stay the local/dev fallback on a checkout.

The service is stateless for data: a new revision loses nothing but the LLM
caches in the database (the embedding cache merges on re-sync,
`migrate-to-cloud-sql.md`).

Env wiring (`deploy/service.yaml`): `NDIS_SERVER`, `REGISTER_CSV_PATH`,
`EXTRACTION_DIR`, `PAGES_DIR`. Secrets (Secret Manager via `secretKeyRef`):
`NDIS_DATABASE_URL`, `LLM_BASE_URL`, `LLM_MODEL`, `EMBED_MODEL`,
`LLM_API_KEY`, optional Langfuse keys. Never in git, never in the service
definition.

## Service identity and secrets (one-time)

Extends `docs/runbooks/google-cloud-setup.md` (Steps 1–9 create the project,
instance, database and CI SA):

```bash
gcloud services enable run.googleapis.com artifactregistry.googleapis.com \
  storage.googleapis.com compute.googleapis.com

gcloud artifacts repositories create ndis --repository-format=docker \
  --location=$REGION

gcloud storage buckets create gs://ndis-navigator-artifacts --location=$REGION \
  --uniform-bucket-level-access
gsutil -m cp -r data/public/register.csv data/private/pages data/private/extraction \
  gs://ndis-navigator-artifacts/         # then lay out under public/ and private/
# re-sync later: scripts/migrate_sqlite_to_postgres.py handles the tables; the
# bucket files re-copy the same way (they are build-time artifacts, not DB rows)

# runtime identity: what the service runs as
gcloud iam service-accounts create ndis-runtime --display-name="NDIS runtime"
for role in roles/cloudsql.client roles/storage.objectViewer; do
  gcloud projects add-iam-policy-binding $PROJECT_ID \
    --member="serviceAccount:ndis-runtime@$PROJECT_ID.iam.gserviceaccount.com" \
    --role="$role"
done
# the GCS CSI driver needs the runtime SA tokenable (Workload Identity is automatic
# on Cloud Run; nothing else to wire)

# secrets: one Secret Manager entry per credential, latest version
for s in ndis-database-url llm-base-url llm-model embed-model llm-api-key; do
  echo "creating secret $s (value from your secret store — never typed here)"
  gcloud secrets create "$s" --replication-policy=automatic --data-file=-
done
# ndis-database-url value: postgresql://ndis_app:PASSWORD@/ndis?host=/cloudsql/PROJECT:REGION:INSTANCE
gcloud secrets add-iam-policy-binding "$s" \
  --member="serviceAccount:ndis-runtime@$PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/secretmanager.secretAccessor"
```

The deploy SA (`ndis-ci`, Step 8) gains, beyond the CI smoke role:
`artifactregistry.writer`, `run.admin`, `iam.serviceAccountUser` and
`storage.admin`.

## Runbook (first deploy)

```bash
gcloud auth login
export PROJECT_ID=ndis-navigator REGION=australia-southeast1
export ARTIFACTS_BUCKET=ndis-navigator-artifacts
export CLOUDSQL_CONNECTION=$PROJECT_ID:$REGION:ndis-pg
export RUNTIME_SA=ndis-runtime@$PROJECT_ID.iam.gserviceaccount.com
bash scripts/deploy_cloud_run.sh
```

The script builds on Cloud Build (the same Dockerfile), replaces the service
from `deploy/service.yaml` and prints the `*.run.app` URL. `NDIS_DATABASE_URL`
is the single database credential since the cutover (ticket 40): the app
refuses to start without it (`NDIS_SERVER=1`), and the rule index, query-time
embedding cache and chat checkpoints follow the same database.

Deploy-time facts to keep honest in the demo clip: build+release is minutes;
**revision swap** is seconds. Claim "deploy ~60–90s, rollback <15s", not
"N seconds".

## CI/CD

On merge to `main`, the `deploy` job in `.github/workflows/ci.yml` runs
`scripts/deploy_cloud_run.sh` with the `GCP_SA_KEY` deploy credential and the
repo secrets `NDIS_GCP_PROJECT_ID`, `NDIS_GCP_REGION`,
`NDIS_GCP_ARTIFACTS_BUCKET`, `NDIS_GCP_CLOUDSQL_CONNECTION`,
`NDIS_GCP_RUNTIME_SA`. Gate jobs (`quality`, `postgres`, `web`) must pass
first; `main` is always deployable and only `main` deploys.

## Rollback

Cloud Run keeps every revision: `gcloud run revisions list`, and
`gcloud run services update-traffic ndis-navigator --to-revisions REVISION=100`
(in Sydney region) is the incident path — faster than a rebuild. Re-running
the deploy script for a given commit is the other direction (the image tag is
the git short SHA, so an old build is always addressable).

## Branch/deploy strategy

Trunk-based, no `develop`. `ticket/NN-slug` → PR → `main`; `main` is always
deployable and only `main` deploys (the CI `deploy` job gates on the quality
jobs). Deployed releases are identified by git history + revision labels; the
traffic-split rollback above is the incident path.

## Custom domain later (~30 min)

1. Buy the name (~A\$15/yr) at any registrar.
2. `gcloud beta run domain-mappings create --service ndis-navigator
   --domain www.example.com`; add the DNS records it prints.
3. Managed certificate issuance and renewal are automatic; no code changes —
   the front end is same-origin, so no CORS or URL changes either.

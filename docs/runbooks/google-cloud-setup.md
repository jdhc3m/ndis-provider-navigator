# Runbook — Google Cloud setup (ticket 35, issue #87)

The one owner-touch runbook for the Google Cloud side of this application. You run
these steps once, in order; afterwards the machine does the rest. This document
explains **what to do** and, under every step, **what it means** in plain words.

Related documents, so you know who consumes what:

| After this runbook | Who uses it | Document |
| --- | --- | --- |
| Move the data in | the migration script | `docs/runbooks/migrate-to-cloud-sql.md` (ticket 39) |
| Serve the app against it | the Cloud Run deploy | `docs/deploy.md` (tickets 25–28; Cloud Run since ticket 41) |
| Prove CI can see it | a read-only GitHub Actions job | ticket 35's CI change |

## What this app actually uses from Google

Surprisingly little — three things, nothing more:

| # | Thing | What it does for the app |
| --- | --- | --- |
| 1 | **Cloud SQL for PostgreSQL 16** | *The* database. Every database role this app has lives in it: the provider/register tables, the pricing-rule index (pgvector), the query-time embedding cache, and the chat conversation memory. One running Postgres server, managed by Google. |
| 2 | **The LLM key** (`LLM_API_KEY`) | Created in Google AI Studio — the same Google account, but a different product from Cloud SQL. It powers the five model call sites (intent parse, extraction, rule judge, embeddings, follow-up rewrite). |
| 3 | **A service-account key** (`GCP_SA_KEY`) | Lets GitHub Actions check the database exists, read-only. Not used by the app itself. |

The web server, TLS certificates, and the file artifacts (register CSV, page text,
extraction cache) are **not** Google's job — they live in a GCS bucket on the app's
volume mount (see `docs/deploy.md`; ticket 41).

## Glossary (plain words first)

- **Project** — a folder at Google that holds everything you create and pays the bills.
  One app = one project keeps blast radius small.
- **Region** — the physical city where Google runs your machines. The app's Cloud Run
  service runs in
  `syd` (Sydney), so the database goes to `australia-southeast1` (Sydney) too — data
  physically close to the app means faster answers.
- **Instance** — a running database server (not "your data"; the *engine*). Databases
  live *inside* it.
- **Cloud SQL Auth Proxy** — a tiny program on your laptop/CI runner that opens a
  secure tunnel to the database. It logs in with your Google identity, so you never
  have to open the database to the whole internet just to run a migration.
- **pgvector** — an add-on for Postgres that stores *embeddings* (lists of numbers
  representing meaning) and finds similar ones fast. The pricing-rule index needs it.
- **IAM / service account** — Google's permission system. A service account is a
  robot user with a key file; you give it one narrow job and it can do nothing else.

## Conventions used below

```sh
export PROJECT_ID=ndis-navigator          # your project id (pick your own)
export REGION=australia-southeast1        # Sydney — same city as the Cloud Run service
export INSTANCE=ndis-pg                   # the database server's name
```

Secrets (the DB password, the LLM key, the service-account JSON) go into your secret
store (macOS Keychain or a password manager) and `~/.config/ndis/.env` — **never into
git**, never into the service definition. The pre-commit hook and CI check tracked
paths; keep it that way.

Tools you need (one-time): `gcloud` (`brew install google-cloud-sdk`),
`cloud-sql-proxy` (`brew install cloud-sql-proxy`), and `psql` (`brew install libpq`
then `brew link --force libpq`).

---

## Step 1 — Create the project

```sh
gcloud projects create $PROJECT_ID --name="NDIS Navigator"
gcloud config set project $PROJECT_ID
```

**What this means:** you just made an empty folder at Google and told your local `gcloud`
tool "everything I do next happens in there". Nothing costs money yet — a project is
free until you create billable things in it.

## Step 2 — Turn on billing, then a budget alarm

1. Billing: console.cloud.google.com → your project → link a billing account (card
   details; nothing is charged until Step 4's instance exists).
2. Budgets: Billing → **Budgets & alerts** → Create budget → scope it to this project →
   amount **US$15** → threshold rules at **66%** (≈ $10) and 100% → your email.

**What this means:** billing is Google's "may I charge you?" switch — without it no
resource can be created. The budget is an *alarm*, not a kill switch: at ~$10 you get an
email; Google will **not** stop charging at $15 by itself (that is a GCP fact to plan
around — see `docs/deploy.md`: the real cap is this alarm plus the app-level daily
guardrail, ticket 29, which starts returning 429s). Cloud SQL's cost is a fixed monthly
rent (Step 11), so the alarm is mostly a drift detector, not a usage meter.

## Step 3 — Enable the Cloud SQL Admin API

```sh
gcloud services enable sqladmin.googleapis.com
```

**What this means:** Google's services are "off" by default per project. This flips the
switch for the API that creates and manages database instances — both `gcloud` and the
Auth Proxy talk through it. It is free; you are enabling *permission*, not buying
anything.

## Step 4 — Create the database instance

```sh
gcloud sql instances create $INSTANCE \
  --database-version=POSTGRES_16 \
  --tier=db-f1-micro \
  --edition=enterprise \
  --region=$REGION \
  --availability-type=ZONAL \
  --backup-start-time=16:00 \
  --storage-auto-increase
```

Takes ~3–5 minutes. If `db-f1-micro` is rejected for POSTGRES_16 in your project, use
`--tier=db-custom-1-640` (1 shared-core vCPU, 640 MB) — same smallest-price class.

**What this means, flag by flag:**
- `POSTGRES_16` — the engine and version. The migration script, the pgvector port and
  the chat checkpointer are all built and tested against Postgres 16.
- `db-f1-micro` — the smallest machine Google rents: a shared CPU and ~0.6 GB RAM. This
  app is single-process and read-mostly; it does not need a bigger machine (ticket 35
  locked this decision).
- `--edition=enterprise` — the standard edition (the other one, Enterprise Plus, costs
  much more for features this app does not use).
- `--region` — Sydney, same city as the app (see Glossary).
- `--availability-type=ZONAL` — one machine in one zone, no standby replica. If Google
  has a bad day in that zone, the DB is down until they fix it — that is the accepted
  trade-off for ~$10–15/mo instead of ~3×.
- `--backup-start-time=16:00` — automatic daily backup starting 16:00 UTC (≈ 2–3 am
  Sydney). If the database is ever destroyed, you can restore from yesterday.
- `--storage-auto-increase` — if the data outgrows the disk, Google grows it instead of
  erroring. Safety net, rarely triggered at this scale (~a few hundred MB).

## Step 5 — Set the admin password

```sh
openssl rand -base64 24          # generate a password; store it in your secret store
gcloud sql users set-password postgres --instance=$INSTANCE --password='...'
```

**What this means:** every Cloud SQL instance ships with a built-in `postgres` admin
account that has *no* password — you just gave it one. This account is for **setup and
emergencies only**; the app gets its own, weaker-privileged account in Step 7. One-off
random password, straight into the secret store, never typed into a doc or shell
history you keep.

## Step 6 — Create the database, the pgvector extension, and the app user

Start the tunnel in one terminal (leave it running):

```sh
cloud-sql-proxy $PROJECT_ID:$REGION:$INSTANCE --port 5433
```

**What this means:** your laptop now has a private door to the database at
`127.0.0.1:5433`. The proxy authenticates with your Google login (run `gcloud auth
login` if it asks) — so the instance can keep its authorised-networks list *empty* and
still be reachable by you. This is also exactly how CI and the migration script will
connect later.

In another terminal, as the admin:

```sh
psql "host=127.0.0.1 port=5433 user=postgres dbname=postgres"
```

Then run, one by one (the migration runbook's prerequisite, verbatim):

```sql
-- 1. the app database, with byte-wise ordering (matches tests + the CI postgres job)
CREATE DATABASE ndis TEMPLATE template0 LC_COLLATE 'C' LC_CTYPE 'C' ENCODING 'UTF8';

-- 2. the app user (generate its password first, store it — Step 5's advice applies)
CREATE ROLE ndis_app LOGIN PASSWORD '...';

-- 3. the app user owns its database: it creates and migrates its own tables
ALTER DATABASE ndis OWNER TO ndis_app;

-- 4. the vector add-on, inside that database
\connect ndis
CREATE EXTENSION vector;
```

**What this means:**
- The `CREATE DATABASE` flags pin the database's *collation* — the rules for sorting and
  comparing text — to plain byte order (`'C'`). Why: the tests, the CI `postgres` job and
  the migration's checksum verification all assume the database sorts exactly like the
  SQLite sources did. A locale-aware collation could make two "equal" strings unequal.
- `ndis_app` is the only account the app ever uses. It owns its own database and nothing
  else: even if the password leaks, the blast radius is this one database on this one
  instance.
- `CREATE EXTENSION vector` installs pgvector into the `ndis` database — from now on it
  has a `vector` column type and similarity operators. The rule-index port
  (ticket 37) creates its `rule_chunks` table with it on first use.

## Step 7 — Connectivity for the app server (Cloud Run)

Two different doors for two different clients:

- **Mac / CI → proxy tunnel** (Step 6; nothing to configure — this is why it exists).
- **Cloud Run service → private channel, no public IP needed.** The service connects
  over the Cloud SQL unix socket: `NDIS_DATABASE_URL=postgresql://ndis_app:PASSWORD@/ndis?host=/cloudsql/$PROJECT_ID:$REGION:$INSTANCE`
  — set as a Secret Manager entry (ticket 41), never in the service definition. The
  wiring is the `run.googleapis.com/cloudsql-instances` annotation in
  `deploy/service.yaml` plus `roles/cloudsql.client` on the runtime service account
  (`docs/deploy.md`).

**What this means:** the socket path travels inside Google's network, so the instance
never needs a public IP or an authorised-networks entry for the app. The password
never leaves Google's network in clear. If a public IP was ever enabled for another
client, `--require-ssl` still governs it — the app itself does not use that door any
more. The database URL is stored in Secret Manager (`gcloud secrets create
ndis-database-url`, `docs/deploy.md`), replacing the old fly-secret rule.

## Step 8 — Service account for CI

```sh
gcloud iam service-accounts create ndis-ci --display-name="NDIS CI (read-only)"
gcloud projects add-iam-policy-binding $PROJECT_ID \
  --member="serviceAccount:ndis-ci@$PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/cloudsql.client"
gcloud iam service-accounts keys create ~/secrets/ndis-ci-key.json \
  --iam-account="ndis-ci@$PROJECT_ID.iam.gserviceaccount.com"
gh secret set GCP_SA_KEY < ~/secrets/ndis-ci-key.json   # repo: ndis-provider-navigator
```

**What this means:** a service account is a robot identity. `roles/cloudsql.client`
grants exactly one ability — *connect* to instances (via the proxy/API) — and nothing
else: it cannot read your data with `gcloud`, cannot create instances, cannot delete
anything. The JSON key is that robot's house key; it goes to GitHub as an encrypted
secret named `GCP_SA_KEY`, which ticket 35's CI smoke job uses to *list* the instance
(read-only proof the setup works). Keep the JSON in `~/secrets/` (outside the repo) and
delete it from disk once `gh secret set` confirms.

## Step 9 — Smoke test (2 minutes, proves Steps 4–7)

```sh
# through the proxy (Mac path):
psql "host=127.0.0.1 port=5433 user=ndis_app dbname=ndis" \
  -c "SHOW server_version;" \
  -c "SELECT extname FROM pg_extension WHERE extname='vector';" \
  -c "SELECT current_user;"
```

Expected: `16.x`, one row `vector`, `ndis_app`. Then confirm the facts the other
runbooks will ask for:

```sh
gcloud sql instances describe $INSTANCE --format='value(connectionName)'
gcloud sql instances describe $INSTANCE --format="value(ipAddresses[0].ipAddress)"
```

## Step 10 — Record the outputs (this runbook's deliverables)

| Fact | Value pattern | Consumer |
| --- | --- | --- |
| Connection name | `PROJECT:REGION:INSTANCE` | Auth Proxy invocations (CI, migration); the `cloudsql-instances` annotation (ticket 41) |
| Database name | `ndis` | the URL |
| App user | `ndis_app` | the URL |
| App-user password | *(secret store only)* | the URL |
| Admin (`postgres`) password | *(secret store only)* | emergencies |

## Step 11 — Cost expectations

| Item | Monthly (US$, Sydney) |
| --- | --- |
| Cloud SQL `db-f1-micro`, single zone | ~$10–12 |
| SSD storage (~10 GB, auto-increase) | ~$2 |
| Backups + egress (small) | ~$1 |
| **Cloud SQL total** | **~$13–15** — matches the budget alarm (Step 2) |
| LLM key | free tier while it lasts; alert $10 / cap $15 is the plan (`docs/deploy.md`) |

The eval gate spends nothing (replays committed captures); model spend only happens
when you serve or rebuild the index.

## Step 12 — Rollback / clean slate

Everything here is disposable by design. `gcloud sql instances delete $INSTANCE` removes
the instance (and its backups after the retention window) — that is the whole rollback:
re-running this runbook gives a clean slate, and the migration is truncate-and-load and
re-runnable (`docs/runbooks/migrate-to-cloud-sql.md`), so data is never the reason to
fear the delete. The service account and budget can likewise be deleted and recreated.
The only irreversible rule: **secrets are never committed** — if a key ever touches git,
rotate it (Step 8's key: `gcloud iam service-accounts keys delete`) rather than rewriting
history.

## You are done when

- [ ] `SHOW server_version` says 16, `vector` extension exists, user is `ndis_app` (Step 9)
- [ ] Budget alarm at ~$10 exists and emailed you a confirmation
- [ ] `GCP_SA_KEY` is a GitHub secret; the JSON is deleted from disk
- [ ] Step 10's table is filled in from your secret store
- [ ] Next actions: `docs/runbooks/migrate-to-cloud-sql.md` (ticket 39), then the Cloud Run first-deploy runbook (tickets 40, 41)

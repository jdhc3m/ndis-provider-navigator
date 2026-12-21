# Runbook — SQLite to Cloud SQL migration (ticket 39, issue #91)

One-off migration of the Mac's SQLite stores into the Cloud SQL Postgres database, with
a verification gate that makes an unattended run trustworthy. Script:
`scripts/migrate_sqlite_to_postgres.py`. The CI round trip (fixture sources → migrate →
verify → seeded corruption fails verification) lives in
`tests/test_migrate_sqlite_to_postgres.py` and runs in the required `postgres` job.

## What moves, and what never does

| Source | Target |
| --- | --- |
| `data/ndis.db` (register, catalogue, links, page metadata, centroids, localities, claims) | same table names, created from the ticket 36 repository metadata |
| `data/private/maps_brisbane.db` (5 tables + the `provider_summary` view, materialised) | same names under a `maps_` prefix |
| `data/rule_index.db` (sqlite-vec chunks + vectors, 3,072-dim) | `rule_chunks`/`rule_meta` via the ticket 37 pgvector port (HNSW index rebuilt by the port) |
| `data/private/embedding_cache.db` (build/query-time float32 cache) | `embedding_cache` (`double precision[]`), **merged**, not truncated |

Never moves: `data/private/cost/` is never read by anything in this flow; page text
(`data/private/pages/`) and extraction profiles (`data/private/extraction/`) are files
and stay as files — they ship to the GCS artifacts bucket (ticket 41; earlier the Fly
volume, ticket 26, whose scope this shrinks;
noted on issue #76). Chat threads are not migrated: in-memory history is dev-only by
design (tickets 16, 38) and the Postgres saver creates its own tables on first use.

Idempotency is truncate-and-load for the application and Maps tables (a re-run must
leave the target exactly equal to the source, including rows deleted since the last
run), per-strategy replace for the rule index, and a merge for the embedding cache —
the one table whose Postgres copy can legitimately hold rows the Mac never saw (the
query-time vectors cached after a cutover). The single content transformation: NUL
bytes are stripped from text values, because PostgreSQL text cannot store them and the
scraped Maps pages contain some; verification strips on both sides, so every other
byte is still proven intact.

## Prerequisites (blocked on ticket 35, issue #87)

1. Cloud SQL for PostgreSQL 16 instance up (ticket 35 runbook), with the `pgvector`
   extension available.
2. A database created with byte-wise ordering, matching what the tests and the
   `postgres` CI job use:

   ```sql
   CREATE DATABASE ndis TEMPLATE template0 LC_COLLATE 'C' LC_CTYPE 'C' ENCODING 'UTF8';
   ```

3. A service user owning that database (store its password in the secret store, never
   in the repo).

## Connectivity

**From CI or the Mac — Cloud SQL Auth Proxy** (Actions runners and the Mac have no
static IP; the proxy authenticates with IAM, no allowlisted IP needed):

```sh
cloud-sql-proxy PROJECT:REGION:INSTANCE --port 5433
export NDIS_DATABASE_URL=postgresql://ndis_app:PASSWORD@127.0.0.1:5433/ndis
```

**From the Cloud Run service — private channel** (no proxy on the machine): the app
connects over the Cloud SQL unix socket:

```
NDIS_DATABASE_URL=postgresql://ndis_app:PASSWORD@/ndis?host=/cloudsql/PROJECT:REGION:INSTANCE
```

The value lives in Secret Manager (secret `ndis-database-url`, ticket 41); the
`cloudsql-instances` annotation in `deploy/service.yaml` and `roles/cloudsql.client`
on the runtime SA complete the wiring (`docs/deploy.md`). The instance needs no
public IP for this door.

## Running it

All commands run on the Mac, where the four SQLite files live. The script reads only
those files; nothing else under `data/private/` is touched.

```sh
# 1. Plan — counts per source, what the target already has; writes nothing.
uv run python scripts/migrate_sqlite_to_postgres.py --dry-run \
    --target-url "$NDIS_DATABASE_URL"

# 2. Migrate, then verify (verification is the script's final step; exit 2 on mismatch).
uv run python scripts/migrate_sqlite_to_postgres.py --target-url "$NDIS_DATABASE_URL"

# 3. Standalone re-verification any time later (also the CI-checkable unit).
uv run python scripts/migrate_sqlite_to_postgres.py --verify-only \
    --target-url "$NDIS_DATABASE_URL"
```

`--index-url` overrides where the rule index and the embedding cache go when they are
not the application database (the default). `--skip-maps`, `--skip-rule-index` and
`--skip-cache` run partial migrations; verification then covers exactly what was
migrated.

### Recorded verification output

The Cloud SQL run happens after ticket 35 lands (the instance does not exist yet —
tracked on issue #91). Rehearsed end-to-end on 2026-12-14 against the local
`pgvector/pgvector:pg16` Docker with the **real** data snapshot (register 2026-11,
catalogue v1.1, PAPL index); exit 0, wall time ~82 s:

```
$ uv run python scripts/migrate_sqlite_to_postgres.py --target-url postgresql://.../ndis_rehearsal
INFO loaded providers: 29574 rows
INFO loaded outlets: 64734 rows
INFO loaded provider_registration_groups: 222054 rows
INFO loaded localities: 17959 rows
INFO loaded page_meta: 1951 rows
INFO loaded postcode_centroids: 3173 rows
INFO loaded support_items: 1017 rows
INFO loaded service_claims: 126 rows
INFO loaded provider_attributes: 10 rows
INFO loaded provider_links: 415 rows
INFO loaded maps_pages: 2316 rows
INFO loaded maps_provider_services: 3746 rows
INFO loaded maps_provider_summary: 415 rows
INFO loaded maps_providers: 415 rows
INFO loaded maps_reviews: 645 rows
INFO loaded maps_services: 36 rows
INFO loaded rule index: dimension 3072, fixed 175, heading 284
INFO merged embedding cache: 415 rows
INFO providers: ok (rows 29574 vs 29574, checksum ok)
INFO outlets: ok (rows 64734 vs 64734, checksum ok)
INFO provider_registration_groups: ok (rows 222054 vs 222054, checksum ok)
INFO localities: ok (rows 17959 vs 17959, checksum ok)
INFO page_meta: ok (rows 1951 vs 1951, checksum ok)
INFO postcode_centroids: ok (rows 3173 vs 3173, checksum ok)
INFO support_items: ok (rows 1017 vs 1017, checksum ok)
INFO service_claims: ok (rows 126 vs 126, checksum ok)
INFO provider_attributes: ok (rows 10 vs 10, checksum ok)
INFO provider_links: ok (rows 415 vs 415, checksum ok)
INFO maps_pages: ok (rows 2316 vs 2316, checksum ok)
INFO maps_provider_services: ok (rows 3746 vs 3746, checksum ok)
INFO maps_provider_summary: ok (rows 415 vs 415, checksum ok)
INFO maps_providers: ok (rows 415 vs 415, checksum ok)
INFO maps_reviews: ok (rows 645 vs 645, checksum ok)
INFO maps_services: ok (rows 36 vs 36, checksum ok)
INFO rule index dimension: ok (3072 vs 3072)
INFO rule index[fixed]: ok (175 chunks; ok)
INFO rule index[heading]: ok (284 chunks; ok)
INFO embedding cache (415 source rows): ok
INFO verification passed: 20 checks
```

The rule-index checks are stronger than a checksum: every stored vector is compared
within the 1e-5 tolerance of the ticket 37 parity test, and probe searches are replayed
through both the sqlite-vec and the pgvector store — identical top-5 and similarities.

## Re-runs, failure and rollback

- A failed run leaves the previous target contents intact (the load is one
  transaction; `setval` on the `outlets` sequence is the only non-transactional step
  and is idempotent).
- Re-running is always safe: truncate-and-load makes the target equal to the sources
  again, and the verification of a completed run is repeatable with `--verify-only`.
- If the scraper's Maps schema changed since the last run, the script fails loudly on
  the mismatched columns; drop the `maps_*` tables once and re-run to recreate them.
- The rule index is rebuilt per strategy through the writer port, so a re-run also
  rebuilds the HNSW indexes; the served `rule_meta.dimension` must match the source.
- After cutover (ticket 40) the same script doubles as a re-sync tool: application and
  Maps tables stay truncate-and-load, the embedding cache merges so query-time vectors
  cached on the server survive.

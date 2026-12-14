# 39 — SQLite to Cloud SQL migration script with verification

Ticket: issue #91 (Postgres migration epic, unattended execution — gates are the
review). Goal: the one-off data migration from the Mac's SQLite files into Cloud SQL,
plus the verification gate that makes an unattended run trustworthy. The real Cloud SQL
run waits on ticket 35 (instance not provisioned yet); the script, the CI round trip
and the runbook are the deliverable, rehearsed end-to-end against the real data
snapshot on the local `pgvector/pgvector:pg16` Docker.

## What was built

- **`scripts/migrate_sqlite_to_postgres.py`** — four sources, one target:
  `data/ndis.db` (the ten ticket-36 repository tables, schema created from
  `Base.metadata`, loaded through those same typed `Table` objects so both engines run
  identical result processors); `data/private/maps_brisbane.db` (every user table plus
  the `provider_summary` **view materialised as a table**, all under a `maps_` prefix —
  the name collision with the app's own `providers` table is why the prefix exists);
  `data/rule_index.db` (chunks + vectors loaded through the ticket 37
  `PgvectorRuleStore.replace_strategy` port, so the HNSW indexes and the fixed
  dimension are built exactly as a normal build would); `data/private/embedding_cache.db`
  (float32 blobs → `double precision[]`, merged with `ON CONFLICT DO NOTHING`).
- **Idempotency: truncate-and-load, decided and justified.** The SQLite files are the
  single source of truth until ticket 40, so a re-run must make the target *exactly*
  equal — including rows deleted at the source since the last run, which upsert
  semantics could never achieve. One `TRUNCATE ... CASCADE` covers the FK graph in a
  single statement; the load is one transaction. The embedding cache is the deliberate
  exception: after a cutover the Postgres table holds query-time vectors the server
  cached since, which a re-run must not discard — so it merges, and verification
  checks the source as an exactly-matched subset instead of demanding equal counts.
- **Verification** (the script's final step, and standalone via `--verify-only`,
  exit 2 on mismatch): per table, row count + SHA-256 over the rows' canonical forms.
  `canonical()` is the whole trick: `float.hex` for floats (exact, no repr ambiguity),
  `json.dumps` for strings (escapes control characters deterministically), explicit
  tags for bool/int/date/bytes/None, rows joined with `\x1e` and **sorted in Python**
  so neither engine's collation can influence the digest — the same reason the test
  databases are created `LC_COLLATE 'C'`, now made independent of the database's
  collation entirely. The rule index is verified beyond the checksum: every stored
  vector compared within the ticket-37 parity tolerance (1e-5; the port re-normalises
  the already-normalised float32 vectors, a ≤1-ulp float32 difference by design), plus
  probe searches replayed through both stores (identical top-5 and similarities) — the
  served behaviour, not just the bytes.
- **Two real-data discoveries.** (1) The Maps `provider_summary` is a view, not a
  table — SQLite reflection of views has no types, so view columns are typed from the
  storage classes `typeof()` reports. (2) The scraped Maps page text contains NUL
  bytes, which PostgreSQL text cannot store at all (`psycopg.DataError` mid-load).
  The copy performs exactly one content transformation — strip NULs from text on load,
  and `canonical()` strips them on both sides — so verification stays symmetric and
  every other byte is still proven intact. Documented in the runbook and the module
  docstring.
- **The outlets sequence.** The primary key arrives as explicit SQLite rowids (1..64,734,
  contiguous); inserting them into the SERIAL column leaves the sequence behind, and
  the next app insert would collide. `sync_outlet_sequence` sets the sequence to
  `MAX(id)` after the load, pinned by `test_outlet_sequence_continues_after_explicit_ids`.
- **Runbook: `docs/runbooks/migrate-to-cloud-sql.md`** — what moves and what never does
  (`data/private/cost/` is never read; page text and extraction profiles stay files on
  the Fly volume, ticket 26's scope shrinks accordingly, noted on #76), Cloud SQL Auth
  Proxy for CI/local vs public IP + `sslmode=verify-full` for Fly (with the egress-IP
  allowlisting note), the three commands, the recorded rehearsal output (20 checks,
  ~82 s), and the re-run/rollback rules.

## Tests

`tests/test_migrate_sqlite_to_postgres.py` — fixture-based and postgres-backend-only
(they run in CI's required `postgres` job; they skip on the SQLite backend like the
ticket 37 tests): round trip over all ten app tables + the Maps export with a view +
an 8-dim rule index + an embedding cache; idempotent re-run; corruption probes (a
tampered `providers` row, a deleted `postcode_centroids` row, a tampered rule chunk
text *and* a zeroed vector, a deleted cache row, a dropped `maps_reviews` table) each
fail `--verify-only` with exit 2; `--dry-run` writes nothing; the outlet sequence
continues after explicit ids; stored vectors round-trip as float32; the pure
`canonical`/`rows_checksum` helpers are pinned (order-independence, shape-sensitivity).
Measured: 11 passed on the postgres backend; 2 passed / 9 skipped on SQLite.

## Rehearsal (the honest record)

Against the real snapshot (29,574 providers, 222,054 group rows, 64,734 outlets,
415 links, 3,072-dim index with 175 fixed + 284 heading chunks, 415 cache rows):
migrate + verify passed all 20 checks in ~82 s on the local Docker; `--verify-only`
re-verified green. The `ndis_rehearsal` database on the local Docker holds the copy.
AC 2 ("real run against Cloud SQL recorded in the runbook") is the one item this
ticket cannot close: the instance is ticket 35's deliverable. The runbook records the
rehearsal as the reference output; the owner runs the same three commands against
Cloud SQL once #87 lands.

## Notes for the next ticket

- Ticket 40 (cutover) flips `NDIS_DATABASE_URL`; this script doubles as the re-sync
  tool afterwards (truncate-and-load + cache merge), so the Mac's SQLite files remain
  the derivation source until the owner says otherwise.
- The `maps_*` tables are plain tables (foreign keys not recreated, archive semantics
  — equality is proven by the checksums); if the scraper schema changes, drop the
  `maps_*` tables once and re-run.
- Verification holds the largest table's rows in memory on both sides (~222k small
  rows here; page text is only in the 2,316 Maps rows). Fine for this data size; a
  streaming variant would be the first change if the register ever grows an order of
  magnitude.

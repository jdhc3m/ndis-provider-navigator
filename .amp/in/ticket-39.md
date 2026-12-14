Part of the **Postgres migration epic** (decided 2026-12-14; unattended execution — gates are the review). One-off data migration from the SQLite files to Cloud SQL, plus the verification gate that makes an unattended run trustworthy.

## Scope

- `scripts/migrate_sqlite_to_postgres.py`: copies `ndis.db` tables, `maps_brisbane.db`, rule-index vectors and the embedding cache into Cloud SQL. `--dry-run` mode; idempotent (truncate-and-load or upsert — pick and justify).
- **Verification:** per-table row counts + content checksums, source vs target; exit non-zero on any mismatch. Runs as the script's final step and as a standalone CI-checkable unit against a seeded fixture DB.
- Page text and extraction artifacts are **files** — they stay on the Fly volume (ticket 26's scope shrinks accordingly; noted on #76). Nothing from `data/private/cost/` ever moves.
- Connectivity: from CI/local via Cloud SQL Auth Proxy (Actions runners have no static IP); from Fly via public IP + SSL (record the app's egress IP for allowlisting if used).

## AC

- [ ] Round-trip on a fixture SQLite in CI: migrate → verify passes; a seeded corruption fails verification (probe test).
- [ ] Real run against Cloud SQL recorded in the runbook with verification output.
- [ ] No private-cost data leaves the Mac.

## Gates

Full chain on both backends (the script is fully covered by fixture-based tests; the real run is manual via runbook).

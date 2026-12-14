Part of the **Postgres migration epic** (decided 2026-12-14; unattended execution — gates are the review). Replaces the sqlite-vec pricing-rule index with a **pgvector** adapter implementing the same retrieval port. Dual adapter: the SQLite path stays functional behind config until cutover (ticket 40).

## Scope

- New pgvector retrieval adapter: rule-chunk table + vector column, HNSW or ivfflat index — pick one and justify it in the PR body.
- Embedding cache: content-hash-keyed table in the same Postgres on the server side; the build-time cache on the Mac may stay a local SQLite — document the split.
- Ranking parity test: on a fixture corpus, same top-k and scores as the sqlite-vec adapter.
- Latency budget eval: retrieval p95 under a stated threshold (state the number in the PR); the gate fails if exceeded.
- Golden ask evals green (fast set in the gate; slow set once before push per AGENTS.md).

## AC

- [ ] Both retrieval adapters pass the same port contract tests.
- [ ] Parity + latency-budget tests exist and gate merges.
- [ ] No page text enters checkpointed or vector state (existing rule still holds).

## Gates

Full chain on both backends + fast evals; slow evals once before push.

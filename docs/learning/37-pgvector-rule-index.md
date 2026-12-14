# 37 — Rule index on pgvector, replacing the sqlite-vec adapter

Ticket: issue #89 (Postgres migration epic). Goal: the pricing-rule retrieval runs on
pgvector behind the same port, with the SQLite path intact until the ticket 40 cutover.

## What changed

- **`adapters/pgvector_rule_store.py`** — `PgvectorRuleStore`, the Postgres counterpart
  of `SqliteVecRuleStore`: one `rule_chunks` table (`chunk_id`, `strategy`, `page`,
  `text`, `embedding vector`) plus a `rule_meta` dimension row, implementing the same
  `RuleVectorStore` + `RuleIndexWriter` ports with the same semantics — unit-normalised
  vectors, per-strategy replace, one dimension fixed by the first build (`ALTER TABLE
  ... TYPE vector(dim)` on first write; a later different-dimension build raises, like
  the virtual table could not be re-dimensioned). Vectors travel as `'[…]'::vector`
  text literals formatted with `repr(float)` — no Python pgvector client package needed,
  and the stored float4 values match what sqlite-vec's `struct.pack` produced.
- **Index choice: HNSW over a `halfvec` expression index.** HNSW over ivfflat because
  the corpus is tiny (~460 chunks): ivfflat needs `lists ≳ √rows` training-sized
  partitions and loses recall at this scale, while HNSW needs no training data and
  tolerates the full replace-and-rebuild the `replace_strategy` port does. But plain
  HNSW caps at 2,000 dimensions and the embeddings are 3,072 — so the per-strategy
  *partial* index is an expression index over `embedding::halfvec(dim)` (half precision
  supports 4,000). The index only *selects* candidates: `search` runs one materialized
  CTE ordered by the half-precision distance (`hnsw.ef_search = 200`, raised inside the
  search transaction so the served corpus is searched near-exactly), then re-ranks the
  candidates with the exact float4 `embedding <=> query` cosine distance. Returned
  scores are therefore the same quantity the sqlite-vec adapter computes (`1 − d²/2`
  from unit vectors).
- **One bound parameter cannot wear two types.** The first draft bound the query
  literal once and cast it to `halfvec` in the CTE and to `vector` outside; Postgres
  resolved the parameter as halfvec and silently quantised the "exact" outer distance
  too — scores drifted ~1.5e-4, which the parity test caught immediately. The query
  literal is now bound twice (`:query_half`, `:query_exact`).
- **`adapters/pgvector_embedding_cache.py`** — the served embedding cache as a
  content-hash-keyed `embedding_cache` table (`key`, `model`, `dim`, `vector
  double precision[]`) in the same Postgres database, same `sha256(model + \0 + text)`
  key as the SQLite file. The documented split: the *build-time* cache stays the local
  SQLite `data/private/embedding_cache.db` (a build-machine artefact, written by
  `scripts/build_rule_index.py`); the *query-time* cache follows the index backend, so
  it survives process restarts where `data/private/` is not the build machine.
- **Wiring** (`config.rule_index_database_url()` → `NDIS_RULE_INDEX_URL`, empty
  default): a `postgresql://` URL serves the rule index and the query-time embedding
  cache from pgvector; the empty default keeps the sqlite-vec file and the private
  SQLite cache, byte-identical behaviour. `rule_store()` 503s while the pgvector table
  is empty ("not built yet"), `rule_store_maybe()` degrades to the refusing stand-in
  when Postgres is unreachable or the extension is missing — the same degrade the
  missing file gets. `scripts/build_rule_index.py` gained `--index-url` to build into
  Postgres (the embedding cache stays `--cache` SQLite either way).
- **No new dependency.** The `pgvector` Python package was considered and skipped: the
  store needs only text-literal serialization (10 lines, `repr(float)` round-trips
  float32) and never reads vectors back, so nothing imports `pgvector` and the
  dependency list is unchanged.

## Tests

- **`tests/test_rule_store_contract.py`** — the port contract both adapters must
  satisfy, parametrised over `("sqlite", "pgvector")`: the sqlite kind runs everywhere,
  the pgvector kind joins whenever the suite runs on the postgres test backend
  (CI's required `postgres` job). Ten port behaviours, from replace/count/dimension
  through cosine-true ranking against the domain function to the cross-thread use.
- **`tests/test_rule_store_parity.py`** — on a 48-chunk × 12-dim fixture corpus, both
  adapters return the same top-k in the same order with scores equal within 1e-5, for
  k over {3, 6, 12, all}. The fixture modulus exceeds the corpus size on purpose:
  exact ties may order differently in the two engines (sqlite-vec returned tied rows
  in reverse insertion order), so ties must not appear in a parity fixture — the
  separate ties test asserts sets and equal scores instead.
- **`tests/test_rule_store_latency.py`** — the latency budget: 2,000 chunks × 3072
  dims (10× the served index at true dimension, so an exact table scan cannot hide in
  the budget), p95 of 200 searches under **50 ms** (measured p95 ≈ 15 ms on local
  Docker; the budget also asserts via `pg_stat_user_indexes` that the HNSW index was
  actually scanned). Runs in the required postgres job, so the gate fails if exceeded.
- **`tests/test_pgvector_embedding_cache.py`** — round trip, misses, idempotent put,
  reopen. **`tests/test_api_ask_rule.py`** — wiring: URL set → pgvector store served
  (one shared store per URL), 503 while empty, `rule_store_maybe()` → `None` on an
  unreachable URL (tested on both backends), `rule_embedding_cache()` follows the
  backend.

## Measured

- sqlite (default gate): 1,008 passed / 12 skipped, coverage gate unchanged.
- postgres (`NDIS_TEST_DB_BACKEND=postgres` against local `pgvector/pgvector:pg16`,
  extension 1.0.0): the contract's pgvector kind + parity + latency + cache + wiring
  all green; latency p95 ≈ 15 ms at 2,000 × 3072 (budget 50 ms).
- No model calls anywhere: parity, contract and latency run on deterministic fixture
  vectors; the golden ask evals are untouched replay suites.

## Lessons

- **pgvector's HNSW dimension cap (2,000) is a real constraint at 3,072 dims** — the
  halfvec expression index + exact re-rank is the documented pattern; the re-rank must
  not share a bound parameter with the half-precision candidate query.
- **sqlite-vec tie order is reverse insertion order** — unspecified, but parity
  fixtures must avoid exact ties rather than rely on either engine's tie-breaking.
- A shared per-run Postgres test database needs explicit table resets for any tables
  outside the repository metadata (`drop_rule_tables` helper in `conftest.py`).

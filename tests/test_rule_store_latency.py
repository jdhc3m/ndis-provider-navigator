"""The retrieval latency budget on the pgvector rule index (ticket 37).

The served index holds ~460 chunks at 3072 dimensions; this fixture scales that shape
up (2,000 chunks, true dimension) so a lost HNSW index — an exact table scan at this
size — cannot hide inside the budget. The gate: p95 of 200 searches under
``LATENCY_BUDGET_MS``. Runs only on the postgres test backend.
"""

import time

import pytest
from sqlalchemy import text

from ndis.adapters.pgvector_rule_store import PgvectorRuleStore
from ndis.domain.pricing import STRATEGY_FIXED, PricingChunk

DIMENSION = 3072
CHUNKS = 2000
SEARCHES = 200
# Measured 2026-12-14 on the pgvector/pgvector:pg16 image (local Docker, Apple M-series):
# p95 ≈ 15 ms over 200 searches with the HNSW index (median ≈ 13 ms); the same corpus as
# an exact table scan costs ≈ 3-5× more per query on CI hardware. 50 ms is ~3× headroom
# over the measured indexed p95 and rejects a lost-index regression.
LATENCY_BUDGET_MS = 50.0


def _pseudo_vector(seed: int) -> tuple[float, ...]:
    """A deterministic pseudo-random direction from an integer LCG (fast, no deps)."""
    state = seed * 2654435761 + 1
    values: list[float] = []
    for _ in range(DIMENSION):
        state = (state * 6364136223846793005 + 1442695040888963407) % (1 << 64)
        values.append((state >> 11) / float(1 << 53) * 2.0 - 1.0)
    return tuple(values)


@pytest.fixture
def latency_store(pg_rule_store: PgvectorRuleStore) -> PgvectorRuleStore:
    chunks = tuple(
        PricingChunk(STRATEGY_FIXED, i, f"latency corpus chunk {i}") for i in range(CHUNKS)
    )
    vectors = tuple(_pseudo_vector(i) for i in range(CHUNKS))
    pg_rule_store.replace_strategy(STRATEGY_FIXED, chunks, vectors)
    return pg_rule_store


def test_retrieval_p95_stays_within_the_latency_budget(latency_store: PgvectorRuleStore) -> None:
    queries = [_pseudo_vector(CHUNKS + i) for i in range(SEARCHES // 2)] + [
        _pseudo_vector(i % CHUNKS) for i in range(SEARCHES // 2)
    ]
    for query in queries[:5]:  # warm the pool and the index cache; untimed
        latency_store.search(STRATEGY_FIXED, query, 6)

    before = _index_scans(latency_store)
    timings = []
    for query in queries:
        started = time.perf_counter()
        hits = latency_store.search(STRATEGY_FIXED, query, 6)
        timings.append((time.perf_counter() - started) * 1000.0)
        assert len(hits) == 6
    after = _index_scans(latency_store)

    timings.sort()
    p95 = timings[int(0.95 * (len(timings) - 1))]
    assert after > before, "the HNSW index was not used for retrieval"
    assert p95 < LATENCY_BUDGET_MS, (
        f"retrieval p95 {p95:.1f} ms exceeded the {LATENCY_BUDGET_MS} ms budget "
        f"(median {timings[len(timings) // 2]:.1f} ms)"
    )


def _index_scans(store: PgvectorRuleStore) -> int:
    with store._engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT COALESCE(SUM(idx_scan), 0) FROM pg_stat_user_indexes "
                "WHERE relname = 'rule_chunks'"
            )
        ).first()
        return int(row[0])

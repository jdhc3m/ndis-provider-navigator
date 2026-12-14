"""Ranking parity between the two rule-index adapters on a fixture corpus (ticket 37).

The pgvector store must return the same top-k in the same order with the same scores
the sqlite-vec store computes — cosine similarity of unit-normalised vectors, the
quantity the served similarity threshold is measured against. Runs only on the
postgres test backend (the sqlite-vec store alone runs everywhere).
"""

import pytest

from ndis.adapters.pgvector_rule_store import PgvectorRuleStore
from ndis.adapters.rule_vector_store import SqliteVecRuleStore
from ndis.domain.pricing import STRATEGY_FIXED, STRATEGY_HEADING, PricingChunk

SCORE_TOLERANCE = 1e-5


def _corpus(count: int, dim: int) -> tuple[tuple[PricingChunk, ...], tuple[tuple[float, ...], ...]]:
    """Deterministic chunks over a distinct-direction vector grid (unnormalised on
    purpose: normalising is the store's job, and both stores must do it alike). The
    modulus exceeds ``count`` so no two rows repeat — exact ties may order differently
    in the two engines and must not appear in a parity fixture."""
    chunks = tuple(
        PricingChunk(STRATEGY_FIXED, 100 + i, f"chunk {i} of the parity corpus")
        for i in range(count)
    )
    vectors = tuple(
        tuple((float((i * 7 + j * 13) % 101) - 50.0 + 0.5) for j in range(dim))
        for i in range(count)
    )
    return chunks, vectors


def _queries(dim: int, count: int) -> tuple[tuple[float, ...], ...]:
    """Stored directions (nearest-neighbour hits) plus off-corpus directions."""
    _chunks, vectors = _corpus(count, dim)
    stored = tuple(vectors[i] for i in (0, count // 3, count - 1))
    off = tuple(
        tuple(1.0 if j == (dim + offset) % dim else 0.0 for j in range(dim)) for offset in (1, 2, 5)
    )
    return stored + off


def test_pgvector_ranks_like_sqlite_vec(pg_rule_store: PgvectorRuleStore, tmp_path) -> None:
    count, dim = 48, 12
    chunks, vectors = _corpus(count, dim)
    queries = _queries(dim, count)

    sqlite_store = SqliteVecRuleStore(tmp_path / "parity.db")
    pg_store = pg_rule_store
    try:
        sqlite_store.replace_strategy(STRATEGY_FIXED, chunks, vectors)
        pg_store.replace_strategy(STRATEGY_FIXED, chunks, vectors)
        # Two strategies must stay independent in both stores.
        heading = (PricingChunk(STRATEGY_HEADING, 7, "heading chunk"),)
        heading_vector = (tuple(1.0 for _ in range(dim)),)
        sqlite_store.replace_strategy(STRATEGY_HEADING, heading, heading_vector)
        pg_store.replace_strategy(STRATEGY_HEADING, heading, heading_vector)

        for query in queries:
            for k in (3, 6, 12, count):
                expected = sqlite_store.search(STRATEGY_FIXED, query, k)
                actual = pg_store.search(STRATEGY_FIXED, query, k)
                assert [hit.chunk.page for hit in actual] == [hit.chunk.page for hit in expected]
                assert [hit.chunk.text for hit in actual] == [hit.chunk.text for hit in expected]
                assert [hit.similarity for hit in actual] == pytest.approx(
                    [hit.similarity for hit in expected], abs=SCORE_TOLERANCE
                )
        heading_hits = pg_store.search(STRATEGY_HEADING, heading_vector[0], 1)
        assert [hit.chunk.page for hit in heading_hits] == [7]

        # The top-1 score must be a true cosine of the stored direction (no adapter
        # drift): the first chunk is the query itself.
        self_hits = pg_store.search(STRATEGY_FIXED, vectors[0], 1)
        assert self_hits[0].chunk.page == 100
        assert self_hits[0].similarity == pytest.approx(1.0, abs=SCORE_TOLERANCE)
    finally:
        sqlite_store.close()


def test_duplicate_vectors_all_come_back_with_equal_scores(
    pg_rule_store: PgvectorRuleStore, tmp_path
) -> None:
    """A query equidistant to two stored directions must return every duplicate with
    the same score in both adapters (order may differ; scores may not)."""
    chunks = (
        PricingChunk(STRATEGY_FIXED, 1, "first"),
        PricingChunk(STRATEGY_FIXED, 2, "second"),
        PricingChunk(STRATEGY_FIXED, 3, "third"),
        PricingChunk(STRATEGY_FIXED, 4, "fourth"),
    )
    vectors = ((1.0, 2.0), (2.0, 1.0), (1.0, 2.0), (2.0, 1.0))
    pg_store = pg_rule_store
    sqlite_store = SqliteVecRuleStore(tmp_path / "ties.db")
    try:
        pg_store.replace_strategy(STRATEGY_FIXED, chunks, vectors)
        sqlite_store.replace_strategy(STRATEGY_FIXED, chunks, vectors)
        for store in (sqlite_store, pg_store):
            hits = store.search(STRATEGY_FIXED, (1.0, 1.0), 4)
            assert {hit.chunk.page for hit in hits} == {1, 2, 3, 4}
            assert len({round(hit.similarity, 6) for hit in hits}) == 1
    finally:
        sqlite_store.close()

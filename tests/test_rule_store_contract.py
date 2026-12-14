"""The port contract both rule-index adapters must satisfy (ticket 37).

Every test runs against the sqlite-vec store always, and against the pgvector store
whenever the suite runs on the postgres test backend — the same calls, the same
assertions, one specification for ``RuleVectorStore`` + ``RuleIndexWriter``.
Adapter-internal details (extension loading, struct packing, per-adapter thread
locking) stay in the adapter-specific modules.
"""

import os
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ndis.adapters.pgvector_rule_store import PgvectorRuleStore
from ndis.adapters.rule_vector_store import SqliteVecRuleStore
from ndis.application.pricing import ScoredChunk
from ndis.domain.pricing import STRATEGY_FIXED, STRATEGY_HEADING, PricingChunk, cosine_similarity
from tests.conftest import TEST_DB_BACKEND_ENV, drop_rule_tables

CHUNKS = (
    PricingChunk(STRATEGY_FIXED, 12, "cancellation fee rule"),
    PricingChunk(STRATEGY_FIXED, 13, "travel claim rule"),
    PricingChunk(STRATEGY_FIXED, 14, "TTP rule"),
    PricingChunk(STRATEGY_FIXED, 15, "price limit rule"),
    PricingChunk(STRATEGY_HEADING, 16, "quota rule"),
    PricingChunk(STRATEGY_HEADING, 17, "cancellation notice rule"),
)
VECTORS = (
    (1.0, 0.0, 0.0, 0.0),
    (0.6, 0.8, 0.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
    (0.5, 0.5, 0.5, 0.5),
    (0.0, 1.0, 0.0, 0.0),
    (0.8, 0.6, 0.0, 0.0),
)


def _store_kinds() -> tuple[str, ...]:
    """The adapters under test on this backend: both on postgres, sqlite only otherwise."""
    backend = os.environ.get(TEST_DB_BACKEND_ENV, "sqlite").strip().lower()
    return ("sqlite", "pgvector") if backend == "postgres" else ("sqlite",)


@pytest.fixture(params=_store_kinds())
def store(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[SqliteVecRuleStore | PgvectorRuleStore]:
    if request.param == "sqlite":
        sqlite_store = SqliteVecRuleStore(tmp_path / "contract.db")
        yield sqlite_store
        sqlite_store.close()
        return
    yield request.getfixturevalue("pg_rule_store")


def test_replace_then_count_and_dimension(store) -> None:
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:4], VECTORS[:4])
    assert store.count(STRATEGY_FIXED) == 4
    assert store.count(STRATEGY_HEADING) == 0
    assert store.dimension() == 4
    store.replace_strategy(STRATEGY_HEADING, CHUNKS[4:], VECTORS[4:])
    assert store.count(STRATEGY_HEADING) == 2


def test_replacing_a_strategy_drops_only_that_strategy(store) -> None:
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:4], VECTORS[:4])
    store.replace_strategy(STRATEGY_HEADING, CHUNKS[4:], VECTORS[4:])
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:2], VECTORS[:2])
    assert store.count(STRATEGY_FIXED) == 2
    assert store.count(STRATEGY_HEADING) == 2


def test_search_ranks_by_cosine_and_returns_chunk_text(store) -> None:
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:4], VECTORS[:4])
    hits = store.search(STRATEGY_FIXED, (1.0, 0.0, 0.0, 0.0), 4)
    assert [hit.chunk.text for hit in hits] == [
        "cancellation fee rule",
        "travel claim rule",
        "price limit rule",
        "TTP rule",
    ]
    assert hits[0].similarity == pytest.approx(1.0)
    assert hits[1].similarity == pytest.approx(0.6, abs=1e-5)
    assert [hit.chunk.page for hit in hits] == [12, 13, 15, 14]


def test_search_is_a_true_cosine_against_the_domain_function(store) -> None:
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:4], VECTORS[:4])
    query = (0.3, 0.4, 0.0, 0.5)
    hits = store.search(STRATEGY_FIXED, query, 4)
    expected = [cosine_similarity(query, vector) for vector in VECTORS[:4]]
    assert [hit.similarity for hit in hits] == pytest.approx(
        sorted(expected, reverse=True), abs=1e-5
    )


def test_search_truncates_to_k(store) -> None:
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:4], VECTORS[:4])
    hits = store.search(STRATEGY_FIXED, (1.0, 0.0, 0.0, 0.0), 2)
    assert [hit.chunk.page for hit in hits] == [12, 13]


def test_search_on_empty_strategy_returns_empty(store) -> None:
    assert store.search(STRATEGY_FIXED, (1.0, 0.0, 0.0, 0.0), 3) == ()
    assert store.dimension() is None


def test_wrong_query_dimension_is_rejected(store) -> None:
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:1], VECTORS[:1])
    with pytest.raises(ValueError, match="index dimension"):
        store.search(STRATEGY_FIXED, (1.0, 0.0, 0.0), 1)


def test_dimension_change_after_first_build_is_rejected(store) -> None:
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:1], VECTORS[:1])
    with pytest.raises(ValueError, match="does not match"):
        store.replace_strategy(STRATEGY_HEADING, CHUNKS[4:5], ((1.0, 0.0, 0.0),))


def test_replace_with_no_chunks_clears_the_strategy(store) -> None:
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:1], VECTORS[:1])
    store.replace_strategy(STRATEGY_FIXED, [], [])
    assert store.count(STRATEGY_FIXED) == 0


def test_scores_are_sorted_descending(store) -> None:
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:4], VECTORS[:4])
    hits: tuple[ScoredChunk, ...] = store.search(STRATEGY_FIXED, (0.7, 0.7, 0.0, 0.2), 4)
    scores = [hit.similarity for hit in hits]
    assert scores == sorted(scores, reverse=True)


# --- Thread safety (the API shares one store across request worker threads) ------------------


def test_store_built_in_one_thread_is_usable_from_another(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    if _store_kinds() == ("sqlite",):
        store: SqliteVecRuleStore | PgvectorRuleStore = SqliteVecRuleStore(tmp_path / "threads.db")
    else:
        url = request.getfixturevalue("postgres_test_url")
        drop_rule_tables(url)
        store = PgvectorRuleStore(url)
    with ThreadPoolExecutor(max_workers=1) as builder:
        builder.submit(store.replace_strategy, STRATEGY_FIXED, CHUNKS[:4], VECTORS[:4]).result()
    with ThreadPoolExecutor(max_workers=1) as reader:
        assert reader.submit(store.count, STRATEGY_FIXED).result() == 4
        hits = reader.submit(store.search, STRATEGY_FIXED, (1.0, 0.0, 0.0, 0.0), 2).result()
    assert [hit.chunk.page for hit in hits] == [12, 13]
    store.close()


def test_concurrent_reads_return_consistent_results(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    if _store_kinds() == ("sqlite",):
        store: SqliteVecRuleStore | PgvectorRuleStore = SqliteVecRuleStore(
            tmp_path / "concurrent.db"
        )
    else:
        url = request.getfixturevalue("postgres_test_url")
        drop_rule_tables(url)
        store = PgvectorRuleStore(url)
    store.replace_strategy(STRATEGY_FIXED, CHUNKS[:4], VECTORS[:4])
    workers = 4
    barrier = threading.Barrier(workers)

    def hammer() -> int:
        barrier.wait()
        for _ in range(10):
            assert store.count(STRATEGY_FIXED) == 4
            hits = store.search(STRATEGY_FIXED, (1.0, 0.0, 0.0, 0.0), 2)
            assert [hit.chunk.page for hit in hits] == [12, 13]
        return store.count(STRATEGY_FIXED)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(hammer) for _ in range(workers)]
        assert {future.result() for future in futures} == {4}
    store.close()

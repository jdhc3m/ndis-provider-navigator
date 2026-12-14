"""The Postgres embedding cache on the postgres test backend (ticket 37).

The served counterpart of the SQLite disk cache: same key, same semantics — misses are
``None``, existing keys are never overwritten, lengths are validated.
"""

import pytest
from sqlalchemy import text

from ndis.adapters.pgvector_embedding_cache import PgvectorEmbeddingCache


@pytest.fixture
def cache(postgres_test_url: str) -> PgvectorEmbeddingCache:
    """A cache over an empty table: unlike the rule store's tables, the embedding cache
    may hold rows from earlier tests, so this one truncates instead of dropping."""
    fresh = PgvectorEmbeddingCache(postgres_test_url)
    with fresh._engine.begin() as connection:
        connection.execute(text("TRUNCATE embedding_cache"))
    return fresh


def test_cache_round_trip_and_misses(cache: PgvectorEmbeddingCache) -> None:
    assert cache.get("m", ("a", "b")) == (None, None)
    cache.put("m", ("a", "b"), ((1.0, 2.0), (3.0, 4.0)))
    assert cache.get("m", ("a", "b")) == ((1.0, 2.0), (3.0, 4.0))
    assert cache.get("m", ("a", "c")) == ((1.0, 2.0), None)
    assert cache.get("other", ("a",)) == (None,)
    assert cache.count() == 2


def test_cache_put_is_idempotent_and_validates_lengths(cache: PgvectorEmbeddingCache) -> None:
    cache.put("m", ("a",), ((1.0, 2.0),))
    cache.put("m", ("a",), ((9.0, 9.0),))
    assert cache.get("m", ("a",)) == ((1.0, 2.0),)
    with pytest.raises(ValueError, match="one vector per text"):
        cache.put("m", ("a", "b"), ((1.0, 2.0),))


def test_cache_survives_reopening(cache: PgvectorEmbeddingCache, postgres_test_url: str) -> None:
    cache.put("m", ("a",), ((1.0, 2.0, 3.0),))
    cache.close()
    reopened = PgvectorEmbeddingCache(postgres_test_url)
    assert reopened.get("m", ("a",)) == ((1.0, 2.0, 3.0),)
    reopened.close()

"""The ``FindingCache`` port contract: the no-op default and the Postgres adapter behind
one specification (ticket 21), in the shared-contract style of ``test_rule_store_contract``.

The Postgres half runs only on the postgres test backend (``NDIS_TEST_DB_BACKEND=postgres``,
the CI ``postgres`` job); on the default backend the no-op contract runs alone.
"""

import os
from collections.abc import Iterator
from datetime import date

import pytest
from sqlalchemy import text

from ndis.adapters.database import create_database_engine
from ndis.adapters.research_findings import (
    NoOpFindingCache,
    PgFindingCache,
    ensure_research_schema,
)
from ndis.domain.research import Finding, FindingSource
from tests.conftest import TEST_DB_BACKEND_ENV

TODAY = date(2026, 12, 14)
ABN = "10000000001"
FINDINGS = (
    Finding(ABN, FindingSource.REGISTER, "status", "Approved", TODAY),
    Finding(
        ABN,
        FindingSource.WEBSITE,
        "service",
        "nursing",
        TODAY,
        quote="Registered nurses deliver community nursing care at home.",
        url="https://acme.example/services",
    ),
    Finding(ABN, FindingSource.ABR, "abn_status", "Active", TODAY),
)


def _cache_kinds() -> tuple[str, ...]:
    backend = os.environ.get(TEST_DB_BACKEND_ENV, "sqlite").strip().lower()
    return ("noop", "pg") if backend == "postgres" else ("noop",)


def _clear(url: str) -> None:
    engine = create_database_engine(url)
    ensure_research_schema(engine)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM ndis_chat.research_findings"))
    engine.dispose()


@pytest.fixture(params=_cache_kinds())
def cache(request: pytest.FixtureRequest) -> Iterator[NoOpFindingCache | PgFindingCache]:
    if request.param == "noop":
        yield NoOpFindingCache()
        return
    url = request.getfixturevalue("postgres_test_url")
    _clear(url)
    pg = PgFindingCache(url)
    yield pg
    _clear(url)
    pg.close()


def test_load_of_an_unknown_abn_is_empty(cache) -> None:
    assert cache.load("99999999999") == ()


def test_save_never_raises(cache) -> None:
    cache.save(ABN, FINDINGS)
    cache.save(ABN, ())


def test_save_then_load_matches_for_a_storing_cache(cache) -> None:
    """The no-op cache stores nothing by design; a real cache round-trips exactly."""
    cache.save(ABN, FINDINGS)
    loaded = cache.load(ABN)
    if isinstance(cache, NoOpFindingCache):
        assert loaded == ()
    else:
        assert {(f.source, f.kind, f.value) for f in loaded} == {
            (f.source, f.kind, f.value) for f in FINDINGS
        }
        assert all(f.abn == ABN for f in loaded)


def test_save_is_idempotent_for_a_storing_cache(cache) -> None:
    cache.save(ABN, FINDINGS)
    first = cache.load(ABN)
    cache.save(ABN, FINDINGS)
    second = cache.load(ABN)
    assert first == second


def test_quote_and_url_round_trip_within_bounds(cache) -> None:
    if isinstance(cache, NoOpFindingCache):
        pytest.skip("the no-op cache stores nothing")
    cache.save(ABN, FINDINGS)
    website = next(f for f in cache.load(ABN) if f.source is FindingSource.WEBSITE)
    assert website.quote == FINDINGS[1].quote
    assert len(website.quote or "") <= 400
    assert website.url == "https://acme.example/services"


def test_pg_cache_is_idempotent_across_rebuilds(engine, db_backend: str) -> None:
    """A second adapter over the same database reads the same rows (run twice → same),
    through the backend-selected ``engine`` fixture: it runs on the CI postgres job and
    skips visibly on the SQLite default."""
    if db_backend != "postgres":
        pytest.skip("needs the postgres test backend")
    url = engine.url.render_as_string(hide_password=False)
    _clear(url)
    first = PgFindingCache(url)
    first.save(ABN, FINDINGS)
    first.close()
    second = PgFindingCache(url)
    assert {(f.source, f.kind, f.value) for f in second.load(ABN)} == {
        (f.source, f.kind, f.value) for f in FINDINGS
    }
    second.close()
    _clear(url)

"""The SQLite-to-Postgres migration script: fixture round trip, verification probes
and the pure canonical/checksum helpers (ticket 39). The round-trip and corruption
tests run on the postgres test backend (CI's required ``postgres`` job) against their
own isolated ``ndis_migrate_test`` database; on the SQLite backend they skip."""

import sqlite3
import struct
from datetime import date, datetime
from itertools import permutations
from pathlib import Path

import pytest
from sqlalchemy import create_engine, insert, text
from sqlalchemy.orm import Session

from ndis.adapters.embedding_cache import EmbeddingCache
from ndis.adapters.rule_vector_store import SqliteVecRuleStore
from ndis.adapters.sqlite_repository import (
    OutletRow,
    PageMetaRow,
    ProviderAttributeRow,
    ProviderLinkRow,
    ServiceClaimRow,
    SqlAlchemyPostcodeCentroids,
    SqlAlchemyProviderRepository,
    SqlAlchemySupportItemRepository,
    create_sqlite_engine,
)
from ndis.domain.locality import Locality
from ndis.domain.pricing import PricingChunk
from scripts.migrate_sqlite_to_postgres import canonical, main, rows_checksum
from tests.conftest import (
    SEED_CENTROIDS,
    SEED_OUTLETS,
    SEED_PROVIDERS,
    SEED_SUPPORT_ITEMS,
)

FIXTURE_DIM = 8
CACHE_MODEL = "fixture-embed-model"


def unit_like(*weights: float) -> tuple[float, ...]:
    return tuple((*weights, *([0.0] * (FIXTURE_DIM - len(weights)))))


FIXED_VECTORS = [
    unit_like(1.0),
    unit_like(0.0, 1.0),
    unit_like(0.6, 0.8),
]
HEADING_VECTORS = [
    unit_like(0.0, 0.6, 0.8),
    unit_like(3.0, 4.0),
]
CACHE_VECTORS = [
    (0.5, 0.25, 0.125, 0.0625, 0.0, 0.0, 0.0, 0.0),
    (1.0, -1.0, 2.0, -2.0, 0.5, -0.5, 4.0, -4.0),
]


@pytest.fixture
def migration_sources(tmp_path: Path, maps_export: Path) -> dict[str, Path]:
    """Every source the script migrates, seeded in a temp directory: the application
    database (all ten repository tables), the Maps export (plus one view), a small
    sqlite-vec rule index and a small embedding cache."""
    app_db = tmp_path / "ndis.db"
    engine = create_sqlite_engine(app_db)
    SqlAlchemyProviderRepository(engine).replace_all(SEED_PROVIDERS, SEED_OUTLETS)
    SqlAlchemySupportItemRepository(engine).replace_all(SEED_SUPPORT_ITEMS)
    centroids = SqlAlchemyPostcodeCentroids(engine)
    centroids.replace_all(SEED_CENTROIDS)
    centroids.replace_all_localities(
        [Locality("WEST END", "QLD", "4101"), Locality("SOUTH BRISBANE", "QLD", "4101")]
    )
    with Session(engine) as session, session.begin():
        session.execute(
            insert(ProviderLinkRow).values(
                place_id="place-alpha",
                title="Alpha Therapy",
                category="Physiotherapist",
                website="https://alpha.example.com.au",
                website_domain="alpha.example.com.au",
                suburb="WEST END",
                postcode="4101",
                latitude=-27.48,
                longitude=153.01,
                abn="10000000001",
                match_status="registered",
                strategy="exact",
                confidence=0.98,
                matched_name="Alpha Therapy",
                candidates="[]",
            )
        )
        session.execute(
            insert(PageMetaRow).values(
                provider_key="place-alpha",
                url="https://alpha.example.com.au/",
                fetched_at="2026-11-07T03:49:42+00:00",
                status="ok",
                source="maps_crawl",
                text_hash="a" * 64,
                text_path="ab/alphahash.txt",
                title="Alpha Therapy",
            )
        )
        session.execute(
            insert(ServiceClaimRow).values(
                provider_key="place-alpha",
                url="https://alpha.example.com.au/",
                service="occupational therapy",
                confidence=0.9,
            )
        )
        session.execute(
            insert(ProviderAttributeRow).values(
                provider_key="place-alpha",
                telehealth=True,
                home_visits=False,
                age_groups='["adults"]',
                languages='["English"]',
                extracted_at="2026-11-08T00:00:00+00:00",
            )
        )
    engine.dispose()

    rule_index = tmp_path / "rule_index.db"
    store = SqliteVecRuleStore(rule_index)
    store.replace_strategy(
        "fixed",
        [
            PricingChunk("fixed", 12, "fixed chunk one"),
            PricingChunk("fixed", 13, "fixed chunk two"),
            PricingChunk("fixed", 14, "fixed chunk three"),
        ],
        FIXED_VECTORS,
    )
    store.replace_strategy(
        "heading",
        [
            PricingChunk("heading", 26, "heading chunk one"),
            PricingChunk("heading", 27, "heading chunk two"),
        ],
        HEADING_VECTORS,
    )
    store.close()

    cache_db = tmp_path / "embedding_cache.db"
    cache = EmbeddingCache(cache_db)
    cache.put(CACHE_MODEL, ["alpha query", "beta query"], CACHE_VECTORS)
    cache.close()

    connection = sqlite3.connect(maps_export)
    with connection:
        connection.execute(
            "CREATE VIEW provider_summary AS "
            "SELECT place_id, "
            "(SELECT COUNT(*) FROM pages WHERE pages.place_id = providers.place_id) AS pages_read "
            "FROM providers"
        )
    connection.close()
    return {"app": app_db, "maps": maps_export, "rule_index": rule_index, "cache": cache_db}


MIGRATION_TEST_DB = "ndis_migrate_test"


@pytest.fixture
def migration_target_url(postgres_admin) -> str:
    """An isolated migration target database (not the shared ``ndis_test`` one, whose
    table inventory other tests pin)."""
    if postgres_admin is None:
        pytest.skip("needs the postgres test backend")
    url = postgres_admin.url.set(database=MIGRATION_TEST_DB).render_as_string(hide_password=False)
    with postgres_admin.connect() as connection:
        connection.execute(text(f"DROP DATABASE IF EXISTS {MIGRATION_TEST_DB} WITH (FORCE)"))
        connection.execute(
            text(
                f"CREATE DATABASE {MIGRATION_TEST_DB} TEMPLATE template0 "
                "LC_COLLATE 'C' LC_CTYPE 'C' ENCODING 'UTF8'"
            )
        )
    return url


def migration_argv(sources: dict[str, Path], url: str, *extra: str) -> list[str]:
    return [
        "--target-url",
        url,
        "--sqlite",
        str(sources["app"]),
        "--maps",
        str(sources["maps"]),
        "--rule-index",
        str(sources["rule_index"]),
        "--cache",
        str(sources["cache"]),
        *extra,
    ]


def test_round_trip_verifies_and_is_idempotent(
    migration_sources: dict[str, Path], migration_target_url: str
) -> None:
    argv = migration_argv(migration_sources, migration_target_url)
    assert main([*argv, "--skip-maps", "--skip-rule-index", "--skip-cache"]) == 0
    assert main(argv) == 0
    assert main([*argv, "--verify-only"]) == 0
    target = create_engine(migration_target_url)
    with target.connect() as connection:
        providers = connection.execute(text("SELECT COUNT(*) FROM providers")).scalar_one()
        maps_providers = connection.execute(
            text("SELECT COUNT(*) FROM maps_providers")
        ).scalar_one()
        summaries = connection.execute(
            text("SELECT COUNT(*) FROM maps_provider_summary")
        ).scalar_one()
        fixed = connection.execute(
            text("SELECT COUNT(*) FROM rule_chunks WHERE strategy = 'fixed'")
        ).scalar_one()
        cached = connection.execute(text("SELECT COUNT(*) FROM embedding_cache")).scalar_one()
    target.dispose()
    assert (providers, maps_providers, summaries, fixed, cached) == (5, 5, 5, 3, 2)


def test_verify_only_detects_value_corruption(
    migration_sources: dict[str, Path], migration_target_url: str
) -> None:
    argv = migration_argv(migration_sources, migration_target_url)
    assert main(argv) == 0
    target = create_engine(migration_target_url)
    with target.begin() as connection:
        connection.execute(
            text("UPDATE providers SET business_name = 'tampered' WHERE abn = '10000000001'")
        )
    target.dispose()
    assert main([*argv, "--verify-only"]) == 2


def test_verify_only_detects_deleted_row(
    migration_sources: dict[str, Path], migration_target_url: str
) -> None:
    argv = migration_argv(migration_sources, migration_target_url)
    assert main(argv) == 0
    target = create_engine(migration_target_url)
    with target.begin() as connection:
        connection.execute(text("DELETE FROM postcode_centroids WHERE postcode = '4000'"))
    target.dispose()
    assert main([*argv, "--verify-only"]) == 2


def test_verify_only_detects_rule_corruption(
    migration_sources: dict[str, Path], migration_target_url: str
) -> None:
    argv = migration_argv(migration_sources, migration_target_url)
    assert main(argv) == 0
    target = create_engine(migration_target_url)
    with target.begin() as connection:
        connection.execute(text("UPDATE rule_chunks SET text = 'tampered' WHERE page = 12"))
        connection.execute(
            text(
                "UPDATE rule_chunks SET embedding = '[0,0,0,0,0,0,0,0]' "
                "WHERE strategy = 'heading' AND page = 26"
            )
        )
    target.dispose()
    assert main([*argv, "--verify-only"]) == 2


def test_verify_only_detects_missing_cache_row(
    migration_sources: dict[str, Path], migration_target_url: str
) -> None:
    argv = migration_argv(migration_sources, migration_target_url)
    assert main(argv) == 0
    target = create_engine(migration_target_url)
    with target.begin() as connection:
        connection.execute(text("DELETE FROM embedding_cache WHERE model = :m"), {"m": CACHE_MODEL})
    target.dispose()
    assert main([*argv, "--verify-only"]) == 2


def test_verify_only_detects_missing_table(
    migration_sources: dict[str, Path], migration_target_url: str
) -> None:
    argv = migration_argv(migration_sources, migration_target_url)
    assert main(argv) == 0
    target = create_engine(migration_target_url)
    with target.begin() as connection:
        connection.execute(text("DROP TABLE maps_reviews"))
    target.dispose()
    assert main([*argv, "--verify-only"]) == 2


def test_dry_run_writes_nothing(
    migration_sources: dict[str, Path], migration_target_url: str
) -> None:
    argv = migration_argv(migration_sources, migration_target_url)
    assert main([*argv, "--dry-run"]) == 0
    target = create_engine(migration_target_url)
    with target.connect() as connection:
        tables = connection.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = current_schema()"
            )
        ).scalar_one()
    target.dispose()
    assert tables == 0


def test_outlet_sequence_continues_after_explicit_ids(
    migration_sources: dict[str, Path], migration_target_url: str
) -> None:
    argv = migration_argv(
        migration_sources, migration_target_url, "--skip-maps", "--skip-rule-index", "--skip-cache"
    )
    assert main(argv) == 0
    target = create_engine(migration_target_url)
    with target.begin() as connection:
        connection.execute(
            insert(OutletRow).values(
                provider_abn="10000000001",
                name="Post-migration outlet",
                address_raw="1 New St",
                suburb="WEST END",
                state="QLD",
                postcode="4101",
                phone=None,
                brisbane_area=True,
            )
        )
        new_id = connection.execute(text("SELECT MAX(id) FROM outlets")).scalar_one()
    target.dispose()
    assert new_id == len(SEED_OUTLETS) + 1


def test_stored_vectors_round_trip_as_float32(
    migration_sources: dict[str, Path], migration_target_url: str
) -> None:
    argv = migration_argv(migration_sources, migration_target_url, "--skip-maps", "--skip-cache")
    assert main(argv) == 0
    target = create_engine(migration_target_url)
    with target.connect() as connection:
        rows = connection.execute(
            text("SELECT page, embedding FROM rule_chunks WHERE strategy = 'fixed' ORDER BY page")
        ).fetchall()
    target.dispose()
    stored = [
        struct.unpack(f"{FIXTURE_DIM}f", struct.pack(f"{FIXTURE_DIM}f", *vector))
        for vector in FIXED_VECTORS
    ]
    assert [page for page, _literal in rows] == [12, 13, 14]
    for (_page, literal), expected in zip(rows, stored, strict=True):
        values = [float(part) for part in str(literal).strip("[]").split(",")]
        assert len(values) == FIXTURE_DIM
        assert max(abs(a - b) for a, b in zip(values, expected, strict=True)) <= 1e-5


# --- Pure helpers ---------------------------------------------------------------------------


def test_canonical_distinguishes_shapes() -> None:
    assert canonical(None) == "n"
    assert canonical(True) == "b1" and canonical(False) == "b0"
    assert canonical(0) == "i0" and canonical(7) == "i7"
    assert canonical(0.5) == f"f{(0.5).hex()}"
    assert canonical("a\x1fb") == 's"a\\u001fb"'
    assert canonical(date(2026, 7, 1)) == "d2026-07-01"
    assert canonical(datetime(2026, 7, 1, 12, 30)) == "t2026-07-01T12:30:00"
    assert canonical(b"\x00\xff") == "x00ff"
    assert canonical(True) != canonical(1)
    assert canonical(0.5) != canonical("0.5")


def test_rows_checksum_is_order_independent_and_sensitive() -> None:
    rows = [(1, "alpha", 2.5), (2, "beta", None), (3, "gam ma", -0.0)]
    assert rows_checksum(rows) == rows_checksum(list(rows[1:]) + rows[:1])
    assert rows_checksum(rows) != rows_checksum(rows[:2])
    assert rows_checksum(rows) != rows_checksum(
        [(1, "alpha", 2.500001), (2, "beta", None), (3, "gam ma", -0.0)]
    )
    for permutation in permutations(rows):
        assert rows_checksum(list(permutation)) == rows_checksum(rows)

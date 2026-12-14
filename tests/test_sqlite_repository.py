"""SQLAlchemy repositories: filters, pagination, exact money round-trip, full refresh, the
links-to-register website join and the private-text/public-metadata page store. These run on
the backend-selected ``engine`` fixture — SQLite by default, Postgres under
``NDIS_TEST_DB_BACKEND=postgres`` — so the dialect-neutral sweep is verified on both."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import Engine, String, inspect, text

from ndis.adapters.sqlite_repository import (
    FilePageStore,
    SqlAlchemyPostcodeCentroids,
    SqlAlchemyProviderLinkRepository,
    SqlAlchemyProviderRepository,
    SqlAlchemyProviderSiteSource,
    SqlAlchemySupportItemRepository,
)
from ndis.application.providers import ProviderLocation, ProviderQuery
from ndis.domain.entity_resolution import (
    Candidate,
    EntityMatch,
    MatchStatus,
    MatchStrategy,
    ProviderLink,
)
from ndis.domain.geo import Coordinates
from ndis.domain.pages import FetchStatus, PageMeta, PageSource, ProviderSite
from tests.conftest import (
    SEED_CENTROIDS,
    SEED_OUTLETS,
    SEED_PROVIDERS,
    SEED_SUPPORT_ITEMS,
    make_place,
)


def abns(repository: SqlAlchemyProviderRepository, query: ProviderQuery) -> list[str]:
    return [provider.abn for provider in repository.find(query).items]


def test_tables_and_indexes_exist(seeded_repository: SqlAlchemyProviderRepository) -> None:
    inspector = inspect(seeded_repository._engine)
    # The ticket-37 pgvector rule index and its embedding cache live in this same
    # database when the suite runs on the postgres backend (dropped/created by their
    # own tests, outside the repository metadata), so they are subtracted here; the
    # ticket-38 chat checkpoint tables the same way (created by the checkpointer).
    assert set(inspector.get_table_names()) - {
        "rule_chunks",
        "rule_meta",
        "embedding_cache",
        "checkpoints",
        "checkpoint_blobs",
        "checkpoint_writes",
        "checkpoint_migrations",
    } == {
        "providers",
        "outlets",
        "provider_registration_groups",
        "support_items",
        "provider_links",
        "page_meta",
        "service_claims",
        "provider_attributes",
        "postcode_centroids",
        "localities",
    }
    assert {index["name"] for index in inspector.get_indexes("outlets")} >= {
        "ix_outlets_postcode",
        "ix_outlets_state",
    }


def test_round_trip_preserves_entities(seeded_repository: SqlAlchemyProviderRepository) -> None:
    page = seeded_repository.find(ProviderQuery(limit=200))
    assert page.total == len(SEED_PROVIDERS)
    assert sorted(page.items, key=lambda p: p.abn) == sorted(SEED_PROVIDERS, key=lambda p: p.abn)
    assert [p.business_name for p in page.items] == sorted(p.business_name for p in SEED_PROVIDERS)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (ProviderQuery(state="QLD"), ["10000000001", "10000000002", "10000000004", "10000000005"]),
        (ProviderQuery(state="NSW"), ["10000000003"]),
        (ProviderQuery(state="VIC"), ["10000000005"]),
        (ProviderQuery(postcode="4101"), ["10000000001", "10000000004"]),
        (ProviderQuery(postcode="4000"), ["10000000002", "10000000005"]),
        (ProviderQuery(group="Plan Management"), ["10000000002", "10000000005"]),
        (ProviderQuery(group="Therapeutic Supports", status="Revoked"), []),
        (ProviderQuery(status="Revoked"), ["10000000004"]),
        (ProviderQuery(brisbane_area=False), ["10000000003"]),
        (ProviderQuery(brisbane_area=True, state="VIC"), ["10000000005"]),
    ],
)
def test_filters(
    seeded_repository: SqlAlchemyProviderRepository, query: ProviderQuery, expected: list[str]
) -> None:
    page = seeded_repository.find(query)
    assert page.total == len(expected)
    assert sorted(p.abn for p in page.items) == expected


def test_pagination(seeded_repository: SqlAlchemyProviderRepository) -> None:
    first = seeded_repository.find(ProviderQuery(limit=2, offset=0))
    second = seeded_repository.find(ProviderQuery(limit=2, offset=2))
    last = seeded_repository.find(ProviderQuery(limit=2, offset=4))
    assert (first.total, second.total, last.total) == (5, 5, 5)
    assert [p.abn for p in first.items] == ["10000000001", "10000000002"]
    assert [p.abn for p in second.items] == ["10000000004", "10000000005"]
    assert [p.abn for p in last.items] == ["10000000003"]
    assert (last.limit, last.offset) == (2, 4)
    assert seeded_repository.find(ProviderQuery(limit=2, offset=40)).items == ()


def test_replace_all_is_a_full_refresh(engine: Engine) -> None:
    repository = SqlAlchemyProviderRepository(engine)
    repository.replace_all(SEED_PROVIDERS, SEED_OUTLETS)
    repository.replace_all(SEED_PROVIDERS[:1], SEED_OUTLETS[:1])
    assert abns(repository, ProviderQuery()) == ["10000000001"]
    assert abns(repository, ProviderQuery(postcode="4000")) == []
    reopened = SqlAlchemyProviderRepository(engine)
    assert reopened.find(ProviderQuery()).total == 1


def test_candidate_lookups(seeded_repository: SqlAlchemyProviderRepository) -> None:
    alpha, beta, gamma, delta, epsilon = SEED_PROVIDERS
    assert seeded_repository.find_by_website_domain("10000000001.example.com.au") == (alpha,)
    assert seeded_repository.find_by_website_domain("www.10000000001.example.com.au") == ()
    # Business and legal name (``ALPHA THERAPY``) normalise to the same key; one hit, not two.
    assert seeded_repository.find_by_normalised_name("alpha therapy") == (alpha,)
    assert seeded_repository.find_by_normalised_name("Alpha Therapy") == ()
    assert seeded_repository.find_by_normalised_name("") == ()
    assert seeded_repository.brisbane_providers() == (alpha, beta, delta, epsilon)
    assert gamma not in seeded_repository.brisbane_providers()


def test_name_index_is_rebuilt_after_replace_all(
    seeded_repository: SqlAlchemyProviderRepository,
) -> None:
    assert seeded_repository.find_by_normalised_name("gamma care") != ()
    seeded_repository.replace_all(SEED_PROVIDERS[:1], SEED_OUTLETS[:1])
    assert seeded_repository.find_by_normalised_name("gamma care") == ()
    assert seeded_repository.find_by_normalised_name("alpha therapy") == (SEED_PROVIDERS[0],)


def test_provider_links_round_trip(engine: Engine) -> None:
    repository = SqlAlchemyProviderLinkRepository(engine)
    alpha = SEED_PROVIDERS[0]
    linked = ProviderLink(
        make_place("place-b", "Alpha Therapy", website="https://www.alpha.example/x"),
        EntityMatch("place-b", alpha.abn, MatchStatus.REGISTERED, MatchStrategy.DOMAIN, 0.95, "A"),
    )
    unmatched = ProviderLink(
        make_place("place-a", "Nobody", category=None, postcode=None),
        EntityMatch("place-a", None, MatchStatus.UNREGISTERED, MatchStrategy.NONE, 0.4, None),
    )
    ambiguous = ProviderLink(
        make_place("place-c", "Franchise", website="https://franchise.example"),
        EntityMatch(
            "place-c", None, MatchStatus.AMBIGUOUS, MatchStrategy.DOMAIN, 0.3, None,
            (Candidate("10000000001", "Alpha Therapy"), Candidate("10000000002", "Beta Supports")),
        ),
    )  # fmt: skip
    repository.replace_all([linked, unmatched, ambiguous])
    assert repository.all() == (unmatched, linked, ambiguous)
    repository.replace_all([linked])
    assert SqlAlchemyProviderLinkRepository(engine).all() == (linked,)
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT abn, match_status, strategy, latitude, longitude, candidates "
                "FROM provider_links"
            )
        ).one()
    assert tuple(row) == (alpha.abn, "registered", "domain", -27.48, 153.01, "[]")


def test_matched_locations_ignore_pagination_and_keep_name_order(
    seeded_repository: SqlAlchemyProviderRepository,
) -> None:
    locations = seeded_repository.matched_locations(ProviderQuery(state="QLD", limit=1))
    assert locations == (
        ProviderLocation("10000000001", "4101"),
        ProviderLocation("10000000002", "4000"),
        ProviderLocation("10000000004", "4101"),
        ProviderLocation("10000000005", "3000"),
    )


def test_exact_coordinates_come_from_registered_links_only(
    seeded_repository: SqlAlchemyProviderRepository, engine: Engine
) -> None:
    links = SqlAlchemyProviderLinkRepository(engine)
    registered = EntityMatch(
        "p1", "10000000001", MatchStatus.REGISTERED, MatchStrategy.NAME, 0.9, "A"
    )
    second = EntityMatch("p2", "10000000001", MatchStatus.REGISTERED, MatchStrategy.NAME, 0.9, "A")
    ambiguous = EntityMatch(
        "p3", "10000000002", MatchStatus.AMBIGUOUS, MatchStrategy.NAME, 0.3, None
    )
    no_coords = EntityMatch(
        "p4", "10000000004", MatchStatus.REGISTERED, MatchStrategy.NAME, 0.9, "D"
    )
    links.replace_all(
        [
            ProviderLink(make_place("p1", "Alpha Therapy"), registered),
            ProviderLink(make_place("p2", "Alpha Therapy North", postcode="4000"), second),
            ProviderLink(make_place("p3", "Beta Supports"), ambiguous),
            ProviderLink(make_place("p4", "Delta Revoked"), no_coords),
        ]
    )  # fmt: skip
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE provider_links SET latitude = -27.46, longitude = 153.02 "
                "WHERE place_id = 'p2'"
            )
        )
        connection.execute(
            text(
                "UPDATE provider_links SET latitude = NULL, longitude = NULL WHERE place_id = 'p4'"
            )
        )
    assert seeded_repository.exact_coordinates() == {
        "10000000001": (Coordinates(-27.48, 153.01), Coordinates(-27.46, 153.02)),
    }


def test_find_by_abns_keeps_the_given_order_and_skips_unknown(
    seeded_repository: SqlAlchemyProviderRepository,
) -> None:
    providers = seeded_repository.find_by_abns(["10000000005", "99999999999", "10000000001"])
    assert [provider.abn for provider in providers] == ["10000000005", "10000000001"]
    assert providers[1].registration_groups == SEED_PROVIDERS[0].registration_groups
    assert seeded_repository.find_by_abns([]) == ()


def test_postcode_centroids_round_trip_and_replace(engine: Engine) -> None:
    repository = SqlAlchemyPostcodeCentroids(engine)
    repository.replace_all(SEED_CENTROIDS)
    found = repository.coordinates_for(["4101", "4101", "9999", "3000"])
    assert found == {
        "4101": Coordinates(-27.484254, 153.009661),
        "3000": Coordinates(-37.8142, 144.9632),
    }
    repository.replace_all(SEED_CENTROIDS[:1])
    assert repository.coordinates_for(["4000", "4101"]) == {"4000": SEED_CENTROIDS[0].coordinates}
    with engine.connect() as connection:
        row = connection.execute(text("SELECT * FROM postcode_centroids")).one()
    assert tuple(row) == ("4000", -27.468448, 153.023002, 10)


def test_support_items_round_trip_exact_decimals(
    seeded_support_items: SqlAlchemySupportItemRepository,
) -> None:
    for seed in SEED_SUPPORT_ITEMS:
        assert seeded_support_items.get(seed.item_number) == seed
    stored = seeded_support_items.get("01_002_0107_1_1")
    assert stored is not None
    assert isinstance(stored.limits.national, Decimal)
    assert str(stored.limits.remote) == "115.60"
    assert seeded_support_items.get("does_not_exist") is None
    assert seeded_support_items.get("01_002_0107_1_1 ") is None


def test_support_item_prices_are_stored_as_text(
    seeded_support_items: SqlAlchemySupportItemRepository,
) -> None:
    # The declared column is text on every dialect, so the exact decimal text survives
    # storage (never coerced to floating point); the raw values read back verbatim.
    columns = {
        column["name"]: column["type"]
        for column in inspect(seeded_support_items._engine).get_columns("support_items")
    }
    assert isinstance(columns["national"], String)
    with seeded_support_items._engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT item_number, national, remote, very_remote, end_date "
                "FROM support_items ORDER BY item_number"
            )
        ).all()
    assert [tuple(row)[:4] for row in rows] == [
        ("01_002_0107_1_1", "82.57", "115.60", "123.86"),
        ("01_003_0107_1_1", None, None, None),
        ("01_045_0115_1_1", "708.75", "992.25", "1063.13"),
    ]
    # The end date round-trips as a date value on both dialects (the raw driver value is
    # ISO text on SQLite, a date object on Postgres — ``str`` normalises both).
    assert [row[4] and str(row[4]) for row in rows] == [None, None, "2027-06-30"]


def test_support_item_all_items_lists_every_row_in_number_order(
    seeded_support_items: SqlAlchemySupportItemRepository,
) -> None:
    items = seeded_support_items.all_items()
    assert [item.item_number for item in items] == sorted(
        item.item_number for item in SEED_SUPPORT_ITEMS
    )
    assert len(items) == len(SEED_SUPPORT_ITEMS)


def test_support_items_share_the_register_database(
    seeded_repository: SqlAlchemyProviderRepository, engine: Engine
) -> None:
    catalogue = SqlAlchemySupportItemRepository(seeded_repository._engine)
    catalogue.replace_all(SEED_SUPPORT_ITEMS)
    catalogue.replace_all(SEED_SUPPORT_ITEMS[:1])
    assert catalogue.get("01_045_0115_1_1") is None
    reopened = SqlAlchemySupportItemRepository(engine)
    assert reopened.get("01_002_0107_1_1") == SEED_SUPPORT_ITEMS[0]
    assert seeded_repository.find(ProviderQuery()).total == len(SEED_PROVIDERS)


def test_provider_sites_join_links_to_the_register_website(
    seeded_repository: SqlAlchemyProviderRepository, engine: Engine
) -> None:
    alpha, beta = SEED_PROVIDERS[0], SEED_PROVIDERS[1]
    SqlAlchemyProviderLinkRepository(engine).replace_all(
        [
            ProviderLink(
                make_place("place-b", "Alpha", website="https://alpha.example/?utm_source=gbp"),
                EntityMatch("place-b", alpha.abn, MatchStatus.REGISTERED, MatchStrategy.DOMAIN,
                            0.95, "Alpha Therapy"),
            ),
            ProviderLink(
                make_place("place-a", "Nobody", website="https://nobody.example"),
                EntityMatch("place-a", None, MatchStatus.UNREGISTERED, MatchStrategy.NONE, 0.6,
                            None),
            ),
            ProviderLink(
                make_place("place-c", "Beta Supports"),
                EntityMatch("place-c", beta.abn, MatchStatus.REGISTERED, MatchStrategy.NAME, 0.9,
                            "Beta Supports"),
            ),
            ProviderLink(
                make_place("place-d", "Hire Co", category="Recruitment Agency"),
                EntityMatch("place-d", None, MatchStatus.NOT_A_PROVIDER, MatchStrategy.CATEGORY,
                            0.9, None),
            ),
        ]
    )  # fmt: skip
    assert SqlAlchemyProviderSiteSource(engine).sites() == (
        ProviderSite("place-a", None, MatchStatus.UNREGISTERED, None, "https://nobody.example"),
        ProviderSite("place-b", alpha.abn, MatchStatus.REGISTERED, alpha.website,
                     "https://alpha.example/?utm_source=gbp"),
        ProviderSite("place-c", beta.abn, MatchStatus.REGISTERED, beta.website, None),
        ProviderSite("place-d", None, MatchStatus.NOT_A_PROVIDER, None, None),
    )  # fmt: skip


def test_page_store_writes_text_privately_and_metadata_publicly(
    engine: Engine, tmp_path: Path
) -> None:
    pages_dir = tmp_path / "data" / "private" / "pages"
    store = FilePageStore(engine, pages_dir)
    fetched_at = datetime(2026, 11, 7, 3, 49, 42, tzinfo=UTC)
    ok = PageMeta(
        url="https://alpha.example/",
        provider_key="10000000001",
        fetched_at=fetched_at,
        status=FetchStatus.OK,
        source=PageSource.MAPS_CRAWL,
        text_hash="ab" * 32,
        text_path="0123456789abcdef.txt",
        title="Alpha",
    )
    failed = PageMeta("https://beta.example/", "place-beta", fetched_at, FetchStatus.TIMEOUT,
                      PageSource.LIVE)  # fmt: skip
    store.save(ok, "Alpha Therapy\nWest End")
    store.save(failed, None)
    assert (pages_dir / "0123456789abcdef.txt").read_text(encoding="utf-8") == (
        "Alpha Therapy\nWest End"
    )
    assert sorted(path.name for path in pages_dir.iterdir()) == ["0123456789abcdef.txt"]
    assert store.all() == (ok, failed)
    assert store.providers_with_ok_pages() == frozenset({"10000000001"})
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT url, fetched_at, status, text_hash FROM page_meta ORDER BY url")
        ).all()
    columns = {column["name"] for column in inspect(engine).get_columns("page_meta")}
    assert columns >= {"url", "fetched_at", "status", "text_hash"}
    assert "text" not in columns
    assert [tuple(row) for row in rows] == [
        ("https://alpha.example/", "2026-11-07T03:49:42+00:00", "ok", "ab" * 32),
        ("https://beta.example/", "2026-11-07T03:49:42+00:00", "timeout", None),
    ]


def test_page_store_upserts_by_provider_and_url(engine: Engine, tmp_path: Path) -> None:
    store = FilePageStore(engine, tmp_path / "pages")
    when = datetime(2026, 11, 9, tzinfo=UTC)
    first = PageMeta("https://alpha.example/", "k", when, FetchStatus.TIMEOUT, PageSource.LIVE)
    store.save(first, None)
    store.save(first, None)
    later = PageMeta("https://alpha.example/", "k", when, FetchStatus.OK, PageSource.LIVE,
                     "cd" * 32, "f.txt", None)  # fmt: skip
    store.save(later, "text")
    other = PageMeta("https://alpha.example/", "other", when, FetchStatus.EMPTY, PageSource.LIVE)
    store.save(other, None)
    assert store.all() == (later, other)
    assert store.providers_with_ok_pages() == frozenset({"k"})
    assert store.stored_pages() == frozenset(
        {("k", "https://alpha.example/"), ("other", "https://alpha.example/")}
    )

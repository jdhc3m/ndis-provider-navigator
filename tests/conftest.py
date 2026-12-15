"""Shared fixtures: inline register rows in the real CSV format, catalogue rows copied from the
real workbook (written to a small XLSX with the same sheet/column layout), seeded repos over
the backend-selected ``engine`` fixture (SQLite by default, Postgres via
``NDIS_TEST_DB_BACKEND``), a synthetic Maps export with crawled pages, and a local HTTP site
for the fetcher."""

import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import date
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url

from ndis.adapters.database import create_database_engine
from ndis.adapters.pgvector_rule_store import PgvectorRuleStore
from ndis.adapters.sqlite_repository import (
    Base,
    SqlAlchemyPostcodeCentroids,
    SqlAlchemyProviderRepository,
    SqlAlchemySupportItemRepository,
    create_sqlite_engine,
)
from ndis.api.dependencies import DATABASE_URL_ENV, DB_PATH_ENV
from ndis.application.ask import INTENT_SYSTEM_PROMPT
from ndis.application.chat import CONTEXTUALISE_SYSTEM_PROMPT
from ndis.application.extraction import LlmRequest, LlmResult
from ndis.application.research import ResearchDeps
from ndis.domain.answer import ClaimedService
from ndis.domain.catalogue import CellValue
from ndis.domain.entities import (
    AddressParts,
    Outlet,
    PriceLimits,
    Provider,
    RegistrationGroup,
    SupportItem,
)
from ndis.domain.entity_resolution import MapsPlace
from ndis.domain.extraction import TokenBudget
from ndis.domain.geo import Coordinates, PostcodeCentroid
from ndis.domain.locality import Locality, normalise_locality
from ndis.domain.register import website_domain
from ndis.domain.research import Finding

REGISTER_HEADER = (
    '"Provider business name","Legal name",ABN,"Head office address",Website,'
    '"Registration status","Period of registration in force until",'
    '"Approved registration groups","Conditions of registration","Outlet name",'
    '"Outlet address","Outlet phone"'
)

# Each line mirrors a shape seen in the real register (quoting, commas inside names and
# groups, stray ``?`` characters, bare ``AU`` addresses, empty outlets, Revoked rows).
GOOD_ROWS = [
    # Group names containing commas; conditions text with ``?`` and ``;``.
    '"HUNTER CARERS LTD","HUNTER CARERS LTD",48055975927,"CARDIFF, NSW, 2285, AU",'
    'https://huntercarers.org.au,Approved,"10 November 2028",'
    '"Assist-Personal Activities; Assist-Life Stage, Transition; Daily Tasks/Shared Living",'
    '"A condition has been imposed; the provider?s mid-term audit.","Hunter Carers Ltd",'
    '"Turn into Curry Street, 39 Camellia ST, Cardiff, NSW, 2285, AU",+610249540040',
    # Business name with comma and embedded quotes; website with https://www. and a path.
    '"Smith, Jones ""Care"" Pty Ltd","SMITH JONES CARE PTY LTD",11222333444,'
    '"WEST END, QLD, 4101, AU",https://www.SmithJonesCare.com.au/about/us?x=1,Approved,'
    '"02 March 2027","Therapeutic Supports; Early Childhood Supports","",'
    '"Smith Jones West End","12 Boundary St, West End, QLD, 4101, AU",+61733334444',
    # Head office is bare ``AU``; outlet empty; Revoked; website is not a real host.
    '"WE CARE DISABILITY SERVICES (QUIRINDI)Pty Ltd","M.J HALL & T.C HALL & C.M HAM & W WONG",'
    '74674814036,AU,https://188 George Street,Revoked,"18 November 2022","","","","",""',
    # Outlet address is bare ``AU``; head office has an extra leading part before the suburb.
    '"Ipswich Allied Health","IPSWICH ALLIED HEALTH PTY LTD",55666777888,'
    '"LEVEL 1, IPSWICH, QLD, 4305, AU",http://www.ipswichallied.com.au,Approved,'
    '"15 June 2026","Therapeutic Supports","","Ipswich Allied Health",AU,""',
    # Outlet address empty; no website; no groups. Second row for same ABN has a Brisbane
    # outlet so the provider flag must be merged across rows.
    '"Parramatta Plan Managers","PARRAMATTA PLAN MANAGERS PTY LTD",99888777666,'
    '"PARRAMATTA, NSW, 2150, AU",,Approved,"30 September 2029","","","","",""',
    '"Parramatta Plan Managers","PARRAMATTA PLAN MANAGERS PTY LTD",99888777666,'
    '"PARRAMATTA, NSW, 2150, AU",,Approved,"30 September 2029","Plan Management","",'
    '"Brisbane office","Level 3, 100 Brunswick St, FORTITUDE VALLEY, QLD, 4006, AU",136186',
]

# The same ABN with a Revoked row listed before its current Approved registration, as
# happens for a handful of real ABNs; the Approved row must win.
REREGISTERED_ROWS = [
    '"Phoenix Supports","PHOENIX SUPPORTS PTY LTD",22333444555,"TOOWONG, QLD, 4066, AU",'
    'https://phoenixsupports.com.au,Revoked,"01 February 2021","Household Tasks","",'
    '"Phoenix old office","1 Old St, TOOWONG, QLD, 4066, AU",""',
    '"Phoenix Supports Australia","PHOENIX SUPPORTS PTY LTD",22333444555,'
    '"MILTON, QLD, 4064, AU",https://phoenixsupports.com.au,Approved,"01 February 2029",'
    '"Household Tasks; Participate Community","","Phoenix Milton",'
    '"2 New St, MILTON, QLD, 4064, AU",+61733335555',
]

BAD_ROWS = [
    # ABN is not 11 digits.
    '"Bad ABN Co","BAD ABN CO",12345,"CARDIFF, NSW, 2285, AU",,Approved,"10 November 2028",'
    '"","","","",""',
    # Expiry date is not parseable.
    '"Bad Date Co","BAD DATE CO",12312312312,"CARDIFF, NSW, 2285, AU",,Approved,"someday",'
    '"","","","",""',
]


def write_register(path: Path, rows: list[str]) -> Path:
    path.write_text("\n".join([REGISTER_HEADER, *rows]) + "\n", encoding="utf-8-sig")
    return path


def research_deps_stub() -> ResearchDeps:
    """A research-deps stand-in whose every call site fails loudly: for chat tests that
    never enter the research branch, where a lookup turn would be a bug the test sees."""

    def _fail(*args: object, **kwargs: object) -> object:
        raise AssertionError("the research branch must not run in this test")

    return ResearchDeps(
        client=_fail,  # type: ignore[arg-type]
        providers=_fail,  # type: ignore[arg-type]
        outlets=_fail,  # type: ignore[arg-type]
        pages=_fail,  # type: ignore[arg-type]
        service_search=_fail,  # type: ignore[arg-type]
        cache=_fail,  # type: ignore[arg-type]
    )


@pytest.fixture
def register_csv(tmp_path: Path) -> Path:
    return write_register(tmp_path / "register.csv", GOOD_ROWS)


@pytest.fixture
def register_csv_with_bad_rows(tmp_path: Path) -> Path:
    return write_register(tmp_path / "register_bad.csv", GOOD_ROWS + BAD_ROWS)


@pytest.fixture
def register_csv_reregistered(tmp_path: Path) -> Path:
    return write_register(tmp_path / "register_rereg.csv", GOOD_ROWS + REREGISTERED_ROWS)


def make_provider(
    abn: str,
    name: str,
    *,
    state: str | None = "QLD",
    postcode: str | None = "4101",
    status: str = "Approved",
    groups: tuple[str, ...] = ("Therapeutic Supports",),
    brisbane_area: bool = True,
) -> Provider:
    return Provider(
        abn=abn,
        business_name=name,
        legal_name=name.upper(),
        head_office=AddressParts(suburb="SOMEWHERE", state=state, postcode=postcode),
        website=f"https://www.{abn}.example.com.au/",
        website_domain=f"{abn}.example.com.au",
        registration_status=status,
        registration_expires_on=date(2028, 1, 1),
        registration_groups=tuple(RegistrationGroup(group) for group in groups),
        brisbane_area=brisbane_area,
    )


SEED_PROVIDERS = [
    make_provider("10000000001", "Alpha Therapy"),
    make_provider("10000000002", "Beta Supports", postcode="4000", groups=("Plan Management",)),
    make_provider("10000000003", "Gamma Care", state="NSW", postcode="2150", brisbane_area=False),
    make_provider("10000000004", "Delta Revoked", status="Revoked", groups=()),
    make_provider(
        "10000000005",
        "Epsilon National",
        state="VIC",
        postcode="3000",
        groups=("Therapeutic Supports", "Plan Management"),
        brisbane_area=True,
    ),
]

SEED_OUTLETS = [
    Outlet("10000000001", "Alpha West End", "1 Boundary St, WEST END, QLD, 4101, AU",
           AddressParts("WEST END", "QLD", "4101"), "+61700000001", True),
    Outlet("10000000003", "Gamma Sydney", "2 George St, PARRAMATTA, NSW, 2150, AU",
           AddressParts("PARRAMATTA", "NSW", "2150"), None, False),
    # Epsilon's head office is in VIC but it has a Brisbane outlet.
    Outlet("10000000005", "Epsilon Brisbane", "3 Queen St, BRISBANE CITY, QLD, 4000, AU",
           AddressParts("BRISBANE CITY", "QLD", "4000"), None, True),
    Outlet("10000000004", None, None, AddressParts(), None, False),
]  # fmt: skip


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "ndis.db"


# --- Database backend (ticket 36) ------------------------------------------------------------

TEST_DB_BACKEND_ENV = "NDIS_TEST_DB_BACKEND"
TEST_POSTGRES_URL_ENV = "NDIS_TEST_POSTGRES_URL"
DEFAULT_TEST_POSTGRES_URL = "postgresql://postgres:postgres@localhost:5432/postgres"
POSTGRES_TEST_DB = "ndis_test"


def _postgres_test_url() -> str:
    """The admin URL from the environment pointing at the shared per-run test database."""
    base = os.environ.get(TEST_POSTGRES_URL_ENV, "").strip() or DEFAULT_TEST_POSTGRES_URL
    return make_url(base).set(database=POSTGRES_TEST_DB).render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def db_backend() -> str:
    """The database backend the repository fixtures run on: ``sqlite`` (default, fast)
    or ``postgres`` (via ``NDIS_TEST_DB_BACKEND`` and a running Postgres, as the CI
    ``postgres`` job does against its ``pgvector/pgvector:pg16`` service)."""
    backend = os.environ.get(TEST_DB_BACKEND_ENV, "sqlite").strip().lower()
    if backend not in ("sqlite", "postgres"):
        pytest.fail(f"{TEST_DB_BACKEND_ENV} must be 'sqlite' or 'postgres', not {backend!r}")
    return backend


@pytest.fixture(scope="session")
def postgres_admin(db_backend: str) -> Iterator[Engine | None]:
    """Admin engine for the Postgres backend: recreates one shared ``ndis_test``
    database per run — ``TEMPLATE template0`` with ``LC_COLLATE 'C'``, so string
    ordering is byte-wise exactly like SQLite's BINARY collation — and drops it at
    session end. Yields ``None`` on the SQLite backend."""
    if db_backend != "postgres":
        yield None
        return
    base = os.environ.get(TEST_POSTGRES_URL_ENV, "").strip() or DEFAULT_TEST_POSTGRES_URL
    admin = create_database_engine(base).execution_options(isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f"DROP DATABASE IF EXISTS {POSTGRES_TEST_DB} WITH (FORCE)"))
        connection.execute(
            text(
                f"CREATE DATABASE {POSTGRES_TEST_DB} TEMPLATE template0 "
                "LC_COLLATE 'C' LC_CTYPE 'C' ENCODING 'UTF8'"
            )
        )
    try:
        yield admin
    finally:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS {POSTGRES_TEST_DB} WITH (FORCE)"))
        admin.dispose()


@pytest.fixture
def postgres_test_url(db_backend: str, postgres_admin: Engine | None) -> str:
    """The test database URL for adapters that open their own engine (the pgvector rule
    index and the Postgres embedding cache, ticket 37). Depends on the session's
    ``postgres_admin`` so the shared test database exists; skips when the suite runs
    on the SQLite backend — there is no Postgres to point them at."""
    if db_backend != "postgres":
        pytest.skip("needs the postgres test backend")
    return _postgres_test_url()


def drop_rule_tables(url: str) -> None:
    """A clean slate for the pgvector rule store: its tables are not part of the
    repository metadata the ``engine`` fixture resets per test."""
    engine = create_database_engine(url)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS rule_chunks"))
        connection.execute(text("DROP TABLE IF EXISTS rule_meta"))
    engine.dispose()


@pytest.fixture
def pg_rule_store(postgres_test_url: str) -> Iterator[PgvectorRuleStore]:
    """A fresh pgvector rule store over the shared test database."""
    drop_rule_tables(postgres_test_url)
    store = PgvectorRuleStore(postgres_test_url)
    yield store
    store.close()


@pytest.fixture
def engine(db_backend: str, db_path: Path, postgres_admin: Engine | None) -> Iterator[Engine]:
    """One engine to the per-test database on the selected backend. SQLite: a fresh
    file under ``tmp_path``, as before this ticket. Postgres: the shared ``ndis_test``
    database with its tables dropped and recreated here, so every test starts from an
    empty schema exactly as the SQLite file did."""
    if db_backend == "sqlite":
        sqlite_engine = create_sqlite_engine(db_path)
        yield sqlite_engine
        sqlite_engine.dispose()
        return
    test_engine = create_database_engine(_postgres_test_url())
    with test_engine.connect() as connection:
        Base.metadata.drop_all(connection)
        Base.metadata.create_all(connection)
        connection.commit()
    yield test_engine
    test_engine.dispose()


@pytest.fixture
def database_env(
    db_backend: str, engine: Engine, db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Engine:
    """The ``engine`` plus the composition-root env pointing at the same database:
    ``NDIS_DB_PATH`` for SQLite, ``NDIS_DATABASE_URL`` for Postgres. The path is always
    set so the per-path repository caches key identically for the tests and the app."""
    monkeypatch.setenv(DB_PATH_ENV, str(db_path))
    if db_backend == "postgres":
        monkeypatch.setenv(DATABASE_URL_ENV, _postgres_test_url())
    else:
        monkeypatch.delenv(DATABASE_URL_ENV, raising=False)
    return engine


@pytest.fixture
def seeded_repository(engine: Engine) -> SqlAlchemyProviderRepository:
    repository = SqlAlchemyProviderRepository(engine)
    repository.replace_all(SEED_PROVIDERS, SEED_OUTLETS)
    return repository


@pytest.fixture
def seeded_sqlite_repository(db_path: Path) -> SqlAlchemyProviderRepository:
    """The register seeded into a plain SQLite file — for the script tests, which hand a
    database file path to ``scripts/`` code that stays SQLite-backed until ticket 39."""
    repository = SqlAlchemyProviderRepository(create_sqlite_engine(db_path))
    repository.replace_all(SEED_PROVIDERS, SEED_OUTLETS)
    return repository


# --- Postcode centroids ------------------------------------------------------------------

# The header of ``australian_postcodes.csv`` (``postcode``, ``lat`` and ``long`` matter for
# the centroids; ``locality``, ``state`` and ``type`` for the locality gazetteer).
POSTCODES_HEADER = (
    "id,postcode,locality,state,long,lat,dc,type,status,sa3,sa3name,sa4,sa4name,region,"
    "Lat_precise,Long_precise,SA1_MAINCODE_2011,SA1_MAINCODE_2016,SA2_MAINCODE_2016,"
    "SA2_NAME_2016,SA3_CODE_2016,SA3_NAME_2016,SA4_CODE_2016,SA4_NAME_2016,RA_2011,RA_2016,"
    "MMM_2015,MMM_2019,ced,altitude,chargezone,phn_code,phn_name,lgaregion,lgacode,electorate,"
    "electoraterating,sed_code,sed_name,SA1_MAINCODE_2021,SA2_CODE_2021,SA2_NAME_2021,"
    "SA3_CODE_2021,SA3_NAME_2021,SA4_CODE_2021,SA4_NAME_2021,RA_2021,MMM_2021,"
    "VIC_LGA_CODE_2021,VIC_LGA_NAME_2021"
)
_POSTCODE_TRAILER = "," * (POSTCODES_HEADER.count(",") - 8)

# Real locality rows of the shapes the source has: ``type`` is the column the locality
# step filters on — only ``Delivery Area`` rows are places; PO-box and LVR rows are not.
# Brisbane City (two localities), South Brisbane and West End (the same point, as in the
# source), Toowoomba (two), Cairns, Sydney, Parramatta and Melbourne (one each), a PO-box
# row with no location (the source writes ``0,0`` there) and the Santa-mail code: located
# (Melbourne GPO) and typed as an ordinary ``Delivery Area`` by the source, but rejected
# as non_geographic by both steps.
POSTCODE_ROWS = [
    f"1,4000,BRISBANE,QLD,153.0281,-27.4679,,Delivery Area{_POSTCODE_TRAILER}",
    f"2,4000,BRISBANE CITY,QLD,153.0178,-27.4689,,Delivery Area{_POSTCODE_TRAILER}",
    f"3,4001,BRISBANE GPO BOXES,QLD,0,0,,Post Office Boxes{_POSTCODE_TRAILER}",
    f"4,4101,SOUTH BRISBANE,QLD,153.009661,-27.484254,,Delivery Area{_POSTCODE_TRAILER}",
    f"5,4101,WEST END,QLD,153.009661,-27.484254,,Delivery Area{_POSTCODE_TRAILER}",
    f"6,4350,TOOWOOMBA,QLD,151.9539,-27.5598,,Delivery Area{_POSTCODE_TRAILER}",
    f"7,4350,WESTBROOK,QLD,151.7515,-27.5928,,Delivery Area{_POSTCODE_TRAILER}",
    f"8,4870,CAIRNS,QLD,145.742303,-16.923761,,Delivery Area{_POSTCODE_TRAILER}",
    f"9,2000,SYDNEY,NSW,151.2099,-33.8697,,Delivery Area{_POSTCODE_TRAILER}",
    f"10,2150,PARRAMATTA,NSW,151.0,-33.815,,Delivery Area{_POSTCODE_TRAILER}",
    f"11,3000,MELBOURNE,VIC,144.9632,-37.8142,,Delivery Area{_POSTCODE_TRAILER}",
    # A large-volume receiver: located, so the postcode keeps its centroid, but the row
    # names a mail route, not a place, so it never becomes a locality.
    f"12,4002,BRISBANE MAIL CENTRE,QLD,152.823141,-27.603479,,LVR{_POSTCODE_TRAILER}",
    f"13,9999,NORTH POLE,VIC,144.956776,-37.817403,,Delivery Area{_POSTCODE_TRAILER}",
]


def write_postcodes(path: Path, rows: list[str]) -> Path:
    path.write_text("\n".join([POSTCODES_HEADER, *rows]) + "\n", encoding="utf-8-sig")
    return path


@pytest.fixture
def postcodes_csv(tmp_path: Path) -> Path:
    return write_postcodes(tmp_path / "australian_postcodes.csv", POSTCODE_ROWS)


# The ticket-13 locality fixture: the real CSV rows (ids included) for the names the
# resolver tests ask about, plus a PO-box row and an LVR row for names that also appear
# there — the resolver must never see them.
LOCALITY_ROWS = [
    '4753,3006,SOUTHBANK,VIC,144.965926,-37.823258,,"Delivery Area","Updated 3-Dec-2022"',
    '8525,4000,BRISBANE,QLD,153.022126,-27.468391,,"Delivery Area","Updated 3-Dec-2022"',
    '21016,4000,BRISBANE CITY,QLD,153.0251227,-27.46977074,,"Delivery Area","Updated 3-Dec-2022"',
    '8193,4101,SOUTH BANK,QLD,153.009661,-27.484254,,"Delivery Area","Updated 3-Dec-2022"',
    '8196,4101,WEST END,QLD,153.009661,-27.484254,,"Delivery Area","Updated 3-Dec-2022"',
    '14190,4810,WEST END,QLD,146.764659,-19.227783,,"Delivery Area","Updated 3-Dec-2022"',
    '10850,6530,WEST END,WA,114.862505,-28.802491,,"Delivery Area","Updated 3-Dec-2022"',
    '8048,4152,WHITES HILL,QLD,153.096812,-27.501349,,"Delivery Area","Updated 3-Dec-2022"',
    '12144,4217,SURFERS PARADISE,QLD,153.412197,-28.008783,,"Delivery Area","Updated 3-Dec-2022"',
    '8267,4006,FORTITUDE VALLEY,QLD,153.175242,-27.36618,,"Delivery Area","Updated 3-Dec-2022"',
    # The same locality names on rows that are not places.
    '11334,9000,BRISBANE,QLD,152.823141,-27.603479,,"LVR","Updated 3-Dec-2022"',
    '8533,4001,BRISBANE,QLD,152.823141,-27.603479,,"Post Office Boxes","Updated 3-Dec-2022"',
]


def write_localities(path: Path, rows: list[str]) -> Path:
    """A postcodes CSV with the same header, carrying the given rows verbatim."""
    path.write_text("\n".join([POSTCODES_HEADER, *rows]) + "\n", encoding="utf-8-sig")
    return path


@pytest.fixture
def localities_csv(tmp_path: Path) -> Path:
    return write_localities(tmp_path / "localities.csv", LOCALITY_ROWS)


class LocalityDirectoryStub:
    """An in-memory ``LocalityDirectory`` for use-case tests: rows are looked up by the
    domain's normalised key, exactly as the SQLite adapter does."""

    def __init__(self, localities: Sequence[Locality]) -> None:
        index: dict[str, list[Locality]] = {}
        for locality in localities:
            index.setdefault(normalise_locality(locality.name), []).append(locality)
        self._index = {key: tuple(rows) for key, rows in index.items()}

    def localities_for(self, name_key: str) -> tuple[Locality, ...]:
        return self._index.get(name_key, ())


# Centroids the seeded providers and tests measure from (4000, 4101, 4350 from the real
# file's means; 2150 Parramatta and 3000 Melbourne so interstate providers get a distance).
SEED_CENTROIDS = [
    PostcodeCentroid("4000", Coordinates(-27.468448, 153.023002), 10),
    PostcodeCentroid("4101", Coordinates(-27.484254, 153.009661), 7),
    PostcodeCentroid("4350", Coordinates(-27.576308, 151.852689), 52),
    PostcodeCentroid("2150", Coordinates(-33.815, 151.000), 3),
    PostcodeCentroid("3000", Coordinates(-37.8142, 144.9632), 1),
]


@pytest.fixture
def seeded_centroids(engine: Engine) -> SqlAlchemyPostcodeCentroids:
    repository = SqlAlchemyPostcodeCentroids(engine)
    repository.replace_all(SEED_CENTROIDS)
    return repository


# --- Support catalogue -----------------------------------------------------------------

# The 21-column header of both sheets of ``NDIS-Support-Catalogue-2026-27 v1_1.xlsx``.
CATALOGUE_HEADER = (
    "Support Item Number", "Support Item Name", "Registration Group Number",
    "Registration Group Name", "Support Category Number", "Support Category Number (PACE)",
    "Support Category Name", "Support Category Name (PACE)", "Unit", "Quote", "Start date",
    "End Date", "National", "Remote", "Very Remote", "Non-Face-to-Face Support Provision",
    "Provider Travel", "Short Notice Cancellations.", "NDIA Requested Reports",
    "Irregular SIL Supports", "Type",
)  # fmt: skip

type CatalogueRow = dict[str, CellValue]


def catalogue_row(
    item_number: str,
    name: str,
    group_number: str,
    group_name: str,
    unit: str,
    quote: str,
    start: CellValue,
    end: CellValue,
    national: CellValue,
    remote: CellValue,
    very_remote: CellValue,
    kind: str | None = "Priced Supports",
) -> CatalogueRow:
    """A row in the workbook's column layout; the claim-flag columns are filled as ``N``."""
    return {
        "Support Item Number": item_number,
        "Support Item Name": name,
        "Registration Group Number": group_number,
        "Registration Group Name": group_name,
        "Support Category Number": 1,
        "Support Category Number (PACE)": 1,
        "Support Category Name": "Assistance with Daily Life (Includes SIL)",
        "Support Category Name (PACE)": "Assistance with Daily Life",
        "Unit": unit,
        "Quote": quote,
        "Start date": start,
        "End Date": end,
        "National": national,
        "Remote": remote,
        "Very Remote": very_remote,
        "Non-Face-to-Face Support Provision": "N",
        "Provider Travel": "N",
        "Short Notice Cancellations.": "N",
        "NDIA Requested Reports": "N",
        "Irregular SIL Supports": "N",
        "Type": kind,
    }


# Rows copied cell for cell from the real workbook (sheet, row). Prices are the Python values
# openpyxl yields for those cells: floats for decimal amounts, ints for whole dollars.
CURRENT_ROWS: list[CatalogueRow] = [
    # Current Support Items row 2
    catalogue_row("01_002_0107_1_1",
                  "Assistance With Self-Care Activities - Standard - Weekday Night",
                  "0107", "Daily Personal Activities", "H", "No", 20260701, 99991231,
                  82.57, 115.6, 123.86),
    # Current Support Items row 3: quotable, no prices (empty cells read as None)
    catalogue_row("01_003_0107_1_1", "Assistance From Live-In Carer", "0107",
                  "Daily Personal Activities", "H", "Yes", 20260701, 99991231,
                  None, None, None, kind="Quotable Supports"),
    # Current Support Items row 98: whole-dollar national price stored as the integer 97
    catalogue_row("01_650_0118_1_3_PT",
                  "ECI Professional - Occupational Therapist - Provider Travel",
                  "0118", "Early Intervention Supports For Early Childhood", "H", "No",
                  20260701, 99991231, 97, 135.8, 145.5),
    # Current Support Items row 232: "Unit Price = $1" item
    catalogue_row("03_040000919_0103_1_1", "Disability-Related Health Consumables - Low Cost",
                  "0103", "Assistive Products For Personal Care And Safety", "E", "No",
                  20260701, 99991231, 1, 1, 1, kind="Unit Price = $1"),
    # Current Support Items row 567
    catalogue_row("07_002_0106_8_3", "Support Coordination Level 2: Coordination of Supports",
                  "0106",
                  "Assistance In Coordinating Or Managing Life Stages, Transitions And Supports",
                  "H", "No", 20260701, 99991231, 100.14, 140.19, 150.21),
    # Current Support Items row 696 (N696 is stored in the XML as 271.58999999999997)
    catalogue_row("15_005_0118_1_3",
                  "ECI Professional - Other Early Childhood Professional - Direct Service",
                  "0118", "Early Intervention Supports For Early Childhood", "H", "No",
                  20260701, 99991231, 193.99, 271.58999999999997, 290.99),
    # Current Support Items row 756
    catalogue_row("15_056_0128_1_3", "Therapy - Other Professional - Direct Service", "0128",
                  "Therapeutic Supports", "H", "No", 20260701, 99991231, 156.16, 218.62, 234.24),
    # Current Support Items SIL item: not priced and not quotable, Type "Priced Supports"
    catalogue_row("01_821_0115_1_1", "Assistance in Supported Independent Living - Weekly", "0115",
                  "Assistance With Daily Life Tasks In A Group Or Shared Living Arrangement",
                  "WK", "No", 20260701, 99991231, None, None, None, kind="Priced Supports"),
]  # fmt: skip

LEGACY_ROWS: list[CatalogueRow] = [
    # Legacy Support Items row 2: quotable with empty-string price cells and an end date
    catalogue_row("01_022_0120_1_1",
                  "Assistance With The Cost Of Preparation And Delivery Of Meals",
                  "0120", "Household Tasks", "E", "Yes", 20260701, 20270930, "", "", "",
                  kind="Quotable Supports"),
    # Legacy Support Items row 27
    catalogue_row("01_045_0115_1_1", "STA And Assistance (Inc. Respite) - 1:4 - Weekday", "0115",
                  "Assistance With Daily Life Tasks In A Group Or Shared Living Arrangement",
                  "D", "No", 20260701, 20270630, 708.75, 992.25, 1063.13),
    # Legacy Support Items row 38
    catalogue_row("01_061_0115_1_1", "STA And Assistance (Inc. Respite) - 1:1 - Public Holiday",
                  "0115",
                  "Assistance With Daily Life Tasks In A Group Or Shared Living Arrangement",
                  "D", "No", 20260701, 20270630, 4270.25, 5978.35, 6405.38),
]  # fmt: skip

BAD_CATALOGUE_ROWS: list[CatalogueRow] = [
    # Start date from the 2025-26 catalogue.
    catalogue_row("01_011_0107_1_1", "Old Year Item", "0107", "Daily Personal Activities", "H",
                  "No", 20250701, 99991231, 70.23, 98.32, 105.35),
    # Sub-cent price.
    catalogue_row("99_001_0107_1_1", "Fractional Cents", "0107", "Daily Personal Activities",
                  "H", "No", 20260701, 99991231, 82.575, 115.6, 123.86),
]  # fmt: skip

# The same number as Current row 2 listed again on the legacy sheet with another price.
DUPLICATE_LEGACY_ROW = catalogue_row(
    "01_002_0107_1_1", "Older listing of the same item", "0107", "Daily Personal Activities",
    "H", "No", 20260701, 20260930, 1.0, 2.0, 3.0,
)  # fmt: skip


def write_catalogue(
    path: Path,
    current: list[CatalogueRow],
    legacy: list[CatalogueRow],
    *,
    header: tuple[str, ...] = CATALOGUE_HEADER,
    sheets: tuple[str, str] = ("Current Support Items", "Legacy Support Items"),
) -> Path:
    """Write a workbook with the real catalogue's two sheets and header row."""
    workbook = openpyxl.Workbook()
    first = workbook.active
    assert first is not None
    first.title = sheets[0]
    second = workbook.create_sheet(sheets[1])
    for sheet, rows in ((first, current), (second, legacy)):
        sheet.append(list(header))
        for row in rows:
            sheet.append([row.get(column) for column in header])
    workbook.save(path)
    return path


@pytest.fixture
def catalogue_xlsx(tmp_path: Path) -> Path:
    return write_catalogue(tmp_path / "support_catalogue.xlsx", CURRENT_ROWS, LEGACY_ROWS)


@pytest.fixture
def catalogue_xlsx_with_bad_rows(tmp_path: Path) -> Path:
    return write_catalogue(
        tmp_path / "support_catalogue_bad.xlsx",
        CURRENT_ROWS + BAD_CATALOGUE_ROWS,
        LEGACY_ROWS + [DUPLICATE_LEGACY_ROW],
    )


def make_support_item(
    item_number: str,
    name: str,
    *,
    national: str | None = "82.57",
    remote: str | None = "115.60",
    very_remote: str | None = "123.86",
    quotable: bool = False,
    legacy: bool = False,
    end_date: date | None = None,
) -> SupportItem:
    return SupportItem(
        item_number=item_number,
        name=name,
        registration_group_number="0107",
        registration_group_name="Daily Personal Activities",
        unit="H",
        quotable=quotable,
        start_date=date(2026, 7, 1),
        end_date=end_date,
        limits=PriceLimits(
            national=None if national is None else Decimal(national),
            remote=None if remote is None else Decimal(remote),
            very_remote=None if very_remote is None else Decimal(very_remote),
        ),
        legacy=legacy,
    )


SEED_SUPPORT_ITEMS = [
    make_support_item("01_002_0107_1_1", "Assistance With Self-Care Activities - Weekday Night"),
    make_support_item(
        "01_003_0107_1_1",
        "Assistance From Live-In Carer",
        national=None,
        remote=None,
        very_remote=None,
        quotable=True,
    ),
    make_support_item(
        "01_045_0115_1_1",
        "STA And Assistance (Inc. Respite) - 1:4 - Weekday",
        national="708.75",
        remote="992.25",
        very_remote="1063.13",
        legacy=True,
        end_date=date(2027, 6, 30),
    ),
]


@pytest.fixture
def seeded_support_items(engine: Engine) -> SqlAlchemySupportItemRepository:
    repository = SqlAlchemySupportItemRepository(engine)
    repository.replace_all(SEED_SUPPORT_ITEMS)
    return repository


# --- Maps export (synthetic; the real one is private and never leaves data/private/) --------

# The ``providers``, ``reviews`` and ``pages`` tables of the scraper's SQLite file, copied
# from db/schema.sql.
MAPS_SCHEMA = """
CREATE TABLE providers (
    place_id TEXT PRIMARY KEY, title TEXT NOT NULL, category TEXT, categories TEXT,
    address TEXT, suburb TEXT, state TEXT, postcode TEXT, phone TEXT, website TEXT,
    emails TEXT, review_rating REAL, review_count INTEGER, reviews_per_rating TEXT,
    latitude REAL, longitude REAL, maps_link TEXT, open_hours TEXT, instagram TEXT,
    facebook TEXT, linkedin TEXT, tiktok TEXT, youtube TEXT, x TEXT, scraped_at TEXT NOT NULL
);
CREATE TABLE reviews (
    id INTEGER PRIMARY KEY, place_id TEXT NOT NULL REFERENCES providers(place_id),
    rating INTEGER, when_text TEXT, text TEXT
);
CREATE TABLE pages (
    id INTEGER PRIMARY KEY, place_id TEXT NOT NULL REFERENCES providers(place_id),
    url TEXT NOT NULL, status TEXT NOT NULL, title TEXT, text TEXT, fetched_at TEXT NOT NULL,
    UNIQUE (place_id, url)
);
"""

# (place_id, title, category, website, suburb, postcode, latitude, longitude); shapes seen in
# the real export: utm-decorated URLs, blank website, blank category, decorated titles.
MAPS_ROWS = [
    ("place-alpha", "Alpha Therapy - NDIS Provider Brisbane", "Physiotherapist",
     "https://www.10000000001.example.com.au/about?utm_source=gbp", "West End", "4101",
     -27.48, 153.01),
    ("place-beta", "Beta Supports", "Disability services and support organization",
     None, "Brisbane City", "4000", -27.47, 153.02),
    ("place-delta", "Delta Revoked", "", "http://10000000004.example.com.au", "Milton",
     "4064", None, None),
    ("place-recruit", "Hire Co", "Recruitment Agency", "https://hireco.example.com",
     "Milton", "4064", -27.46, 153.0),
    ("place-unknown", "Nobody Known Pty Ltd", "Disability services and support organization",
     "https://nobody.example.com", " ", "", -27.5, 153.03),
]  # fmt: skip


# (place_id, url, status, title, text, fetched_at); shapes seen in the real crawl: several
# ``ok`` pages per place, an ``ok`` page with blank text, and every failure status.
MAPS_PAGES = [
    ("place-alpha", "https://www.10000000001.example.com.au/", "ok", "Alpha Therapy",
     "Alpha Therapy\nPhysiotherapy and occupational therapy for NDIS participants.\n\n\n",
     "2026-11-07T03:49:42+00:00"),
    ("place-alpha", "https://www.10000000001.example.com.au/about", "ok", None,
     "About Alpha Therapy.   \nWe are a team of allied health professionals in West End.",
     "2026-11-07T03:49:43+00:00"),
    ("place-alpha", "https://www.10000000001.example.com.au/missing", "http_404", None, None,
     "2026-11-07T03:49:44+00:00"),
    ("place-beta", "https://beta.example/", "ok", "", "  \n ", "2026-11-07T03:50:00+00:00"),
    ("place-delta", "http://10000000004.example.com.au/", "timeout", None, None,
     "2026-11-07T03:51:00+00:00"),
    ("place-recruit", "https://hireco.example.com/", "ok", "Hire Co",
     "Recruitment for the care sector.", "2026-11-07T03:52:00+00:00"),
    ("place-unknown", "https://nobody.example.com/", "error:SSL", None, None,
     "2026-11-07T03:53:00+00:00"),
]  # fmt: skip


def write_maps_export(
    path: Path, rows: list[tuple[object, ...]], pages: list[tuple[object, ...]] | None = None
) -> Path:
    connection = sqlite3.connect(path)
    with connection:
        connection.executescript(MAPS_SCHEMA)
        connection.executemany(
            "insert into providers (place_id, title, category, website, suburb, postcode, "
            "latitude, longitude, scraped_at) values (?, ?, ?, ?, ?, ?, ?, ?, '2026-11-01')",
            rows,
        )
        connection.execute(
            "insert into reviews (place_id, rating, when_text, text) "
            "values ('place-alpha', 5, 'a week ago', 'never read by the matcher')"
        )
        connection.executemany(
            "insert into pages (place_id, url, status, title, text, fetched_at) "
            "values (?, ?, ?, ?, ?, ?)",
            pages or [],
        )
    connection.close()
    return path


@pytest.fixture
def maps_export(tmp_path: Path) -> Path:
    return write_maps_export(tmp_path / "maps_brisbane.db", MAPS_ROWS, MAPS_PAGES)


def make_place(
    place_id: str,
    title: str,
    *,
    category: str | None = "Disability services and support organization",
    website: str | None = None,
    postcode: str | None = "4101",
) -> MapsPlace:
    return MapsPlace(
        place_id=place_id,
        title=title,
        category=category,
        website=website,
        website_domain=website_domain(website),
        suburb="WEST END",
        postcode=postcode,
        latitude=-27.48,
        longitude=153.01,
    )


# --- Local HTTP fixture for the polite fetcher ---------------------------------------------


class LocalSite:
    """A real HTTP server on localhost that records every request it receives.

    ``robots`` is served at ``/robots.txt`` with ``robots_status`` after ``robots_delay``
    seconds (``None`` → 404; ``robots_redirect_to`` set → 302 there instead). Paths:
    ``/page`` and ``/other`` return small HTML documents, ``/slow`` sleeps for
    ``slow_seconds`` before answering, ``/500`` answers 500, ``/404`` answers 404, ``/big``
    streams ``big_bytes`` of body, ``/pdf`` answers with a PDF media type, ``/drop`` closes
    the connection without answering, ``/redirect`` answers 302 to ``redirect_to`` (``None``
    → 302 without ``Location``), ``/loop`` redirects to itself and ``/private/secret`` is
    what a ``Disallow: /private`` rule should keep us away from.
    """

    def __init__(self) -> None:
        self.robots: str | None = ""
        self.robots_status = 200
        self.robots_delay = 0.0
        self.slow_seconds = 2.0
        self.big_bytes = 4096
        self.redirect_to: str | None = "/page"
        self.robots_redirect_to: str | None = None
        self.requests: list[tuple[str, float, str | None]] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def do_GET(self) -> None:
                site.requests.append((self.path, time.monotonic(), self.headers.get("User-Agent")))
                try:
                    self._answer()
                except (BrokenPipeError, ConnectionResetError):
                    return

            def _answer(self) -> None:
                if self.path == "/robots.txt":
                    time.sleep(site.robots_delay)
                    if site.robots_redirect_to is not None:
                        return self._redirect(site.robots_redirect_to)
                    if site.robots is None:
                        return self._send(404, b"nothing here")
                    body = site.robots.encode("utf-8")
                    return self._send(site.robots_status, body, "text/plain")
                if self.path == "/slow":
                    time.sleep(site.slow_seconds)
                    return self._send(200, b"<html><body>late</body></html>")
                if self.path == "/500":
                    return self._send(500, b"server error")
                if self.path == "/404":
                    return self._send(404, b"not here")
                if self.path == "/big":
                    return self._send(200, b"<html><body>" + b"x" * site.big_bytes)
                if self.path == "/pdf":
                    return self._send(200, b"%PDF-1.4 not html", "application/pdf")
                if self.path == "/drop":
                    self.close_connection = True
                    return self.connection.close()
                if self.path in {"/redirect", "/loop"}:
                    return self._redirect("/loop" if self.path == "/loop" else site.redirect_to)
                name = self.path.strip("/") or "page"
                body = PAGE_HTML.replace(b"{name}", name.encode("utf-8"))
                return self._send(200, body)

            def _redirect(self, target: str | None) -> None:
                self.send_response(302)
                if target is not None:
                    self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _send(self, status: int, body: bytes, content_type: str = "text/html") -> None:
                self.send_response(status)
                self.send_header("Content-Type", f"{content_type}; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    @property
    def host(self) -> str:
        return "127.0.0.1"

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}{path}"

    def paths(self) -> list[str]:
        return [path for path, _, _ in self.requests]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


PAGE_HTML = b"""<!doctype html><html><head><title>Acme Care | {name}</title></head><body>
<nav><ul><li><a href="/">Home</a></li><li><a href="/about">About us</a></li>
<li><a href="/contact">Contact</a></li></ul></nav>
<main><h1>Acme Care {name}</h1>
<p>Acme Care provides support coordination and daily personal activities for NDIS
participants across Brisbane. Our team of experienced support workers helps you live the
life you choose, at home and in the community, seven days a week.</p></main>
<footer><p>Copyright 2026 Acme Care. Privacy policy. Terms of use.</p></footer>
</body></html>"""


@pytest.fixture
def local_site() -> Iterator[LocalSite]:
    site = LocalSite()
    yield site
    site.close()


# --- Chat fakes (ticket 16): one fake LLM client routed by system prompt -------------------


def chat_intent_payload(**overrides: object) -> str:
    """An intent payload in the shape the model writes, with the given parts set."""
    document: dict[str, Any] = {
        "provider_filters": None,
        "price_query": None,
        "rule_question": None,
        "provider_lookup": None,
        "decision_request": False,
    }
    for key, value in overrides.items():
        document[key] = (
            json.loads(value)
            if key in ("provider_filters", "price_query", "provider_lookup")
            else value
        )
    return json.dumps(document)


# --- Research-in-chat fakes (ticket 22) ------------------------------------------------------

RESEARCH_TODAY = date(2026, 12, 14)

# The register providers the research branch of the chat tests resolves against: one
# unique name and a pair that share one, for the ambiguous pause.
RESEARCH_UNIQUE = make_provider("90000000001", "Unique Therapy")
RESEARCH_AMBIG_A = make_provider("90000000002", "Twin Support Services")
RESEARCH_AMBIG_B = make_provider("90000000003", "Twin Support Services", postcode="4000")

RESEARCH_PAGE_TEXT = "We provide occupational therapy for NDIS participants every day."
RESEARCH_QUOTE = "We provide occupational therapy for NDIS participants"

# The real ambiguous pair the ticket-22 golden conversation pauses on: two register
# providers that share the name "Allcare Support Services" (both DECEPTION BAY QLD), so
# the capture-time candidates and the replay's fixture candidates carry the same ABNs
# and the golden `choose` id works on both sides.
RESEARCH_GOLDEN_NAME = "Allcare Support Services"
RESEARCH_GOLDEN_ABN_A = "56415376149"
RESEARCH_GOLDEN_ABN_B = "80658514384"
RESEARCH_GOLDEN_PROVIDERS = (
    make_provider(RESEARCH_GOLDEN_ABN_A, RESEARCH_GOLDEN_NAME, postcode="4505"),
    make_provider(RESEARCH_GOLDEN_ABN_B, RESEARCH_GOLDEN_NAME, postcode="4505"),
)


class ResearchChatClient:
    """One fake client for a whole lookup turn: the rewrite, the intent parse and the
    per-page extraction all come from canned routes, keyed by the request's system
    prompt."""

    def __init__(
        self,
        rewrite_payload: str,
        intent_payloads: Mapping[str, str],
        claims_by_marker: Mapping[str, list[dict[str, object]]],
    ) -> None:
        self._rewrite = rewrite_payload
        self._intents = dict(intent_payloads)
        self._claims = dict(claims_by_marker)
        self.extraction_calls: list[str] = []

    def complete(self, request: LlmRequest) -> LlmResult:
        from ndis.application.extraction import EXTRACTION_SYSTEM_PROMPT

        if request.system == CONTEXTUALISE_SYSTEM_PROMPT:
            return LlmResult(self._rewrite, 5, 3)
        if request.system == INTENT_SYSTEM_PROMPT:
            prefix = "Question: "
            start = request.user.index(prefix) + len(prefix)
            question = request.user[start : request.user.index("\n\n", start)]
            return LlmResult(self._intents[question], 100, 40)
        if request.system == EXTRACTION_SYSTEM_PROMPT:
            self.extraction_calls.append(request.user[:60])
            for marker, claims in self._claims.items():
                if marker in request.user:
                    return LlmResult(json.dumps({"claims": claims}), 20, 10)
            return LlmResult(json.dumps({"claims": []}), 20, 10)
        raise AssertionError(f"unexpected system prompt: {request.system[:60]!r}")

    @property
    def budget(self) -> TokenBudget:
        return TokenBudget(0)


class ResearchFakeProviders:
    """The register rows the research branch resolves against, keyed by ABN and name."""

    def __init__(self, providers: Sequence[Provider]) -> None:
        self.providers = tuple(providers)

    def find_by_abns(self, abns: Sequence[str]) -> tuple[Provider, ...]:
        return tuple(provider for provider in self.providers if provider.abn in set(abns))

    def find_by_normalised_name(self, name: str) -> tuple[Provider, ...]:
        from ndis.domain.entity_resolution import normalise_name

        return tuple(p for p in self.providers if normalise_name(p.business_name) == name)


class ResearchFakePages:
    """Stored pages per ABN; a provider without them has no readable live page."""

    def __init__(self, stored: Mapping[str, Sequence[str]]) -> None:
        self._stored = {abn: tuple(pages) for abn, pages in stored.items()}
        self.fetch_calls = 0

    def stored_pages(self, provider_key: str) -> tuple[object, ...]:
        from ndis.domain.extraction import StoredPage

        return tuple(
            StoredPage(provider_key, f"https://{provider_key}.example/{index}", None, text)
            for index, text in enumerate(self._stored.get(provider_key, ()), start=1)
        )

    def fetch_page(self, provider_key: str, url: str) -> None:
        self.fetch_calls += 1
        return None


class ResearchFakeOutlets:
    """No outlets: the dossier's outlet findings come from the real register rows."""

    def outlets_for(self, abns: Sequence[str]) -> dict[str, tuple[object, ...]]:
        return {}


class ResearchFakeSearch:
    """The catalogue search the price context runs; the given items match everything."""

    def __init__(self, items: Sequence[SupportItem] = ()) -> None:
        self._items = tuple(items)

    def __call__(self, phrase: str) -> object:
        from ndis.application.catalogue import ServiceSearchResult

        return ServiceSearchResult(phrase, self._items)


class ResearchFakeCache:
    """An in-memory findings cache, so a second lookup can be served from it."""

    def __init__(self, loaded: Mapping[str, Sequence[Finding]] | None = None) -> None:
        self._loaded = {abn: tuple(rows) for abn, rows in (loaded or {}).items()}
        self.saved: dict[str, tuple[Finding, ...]] = {}

    def load(self, abn: str) -> tuple[Finding, ...]:
        return self._loaded.get(abn, ())

    def save(self, abn: str, findings: Sequence[Finding]) -> None:
        self.saved[abn] = tuple(findings)


def research_claim(service: str, quote: str) -> dict[str, object]:
    """One extraction claim the fake client answers with."""
    return {"service": service, "quote": quote, "confidence": 1.0}


class ChatFakeClient:
    """A fake ``LlmClient`` for the chat graph, routed by the request's system prompt:
    the rewrite prompt gets the canned rewrite payload, the intent prompt gets the
    canned payload for the question in its user prompt. Records every request so tests
    can assert which question reached which stage."""

    def __init__(self, rewrite_payload: str, intent_payloads: Mapping[str, str]) -> None:
        self._rewrite = rewrite_payload
        self._intents = dict(intent_payloads)
        self.requests: list[LlmRequest] = []
        self.lock = threading.Lock()

    def complete(self, request: LlmRequest) -> LlmResult:
        with self.lock:
            self.requests.append(request)
        if request.system == CONTEXTUALISE_SYSTEM_PROMPT:
            return LlmResult(self._rewrite, 5, 3)
        if request.system == INTENT_SYSTEM_PROMPT:
            prefix = "Question: "
            start = request.user.index(prefix) + len(prefix)
            question = request.user[start : request.user.index("\n\n", start)]
            return LlmResult(self._intents[question], 100, 40)
        raise AssertionError(f"unexpected system prompt: {request.system[:60]!r}")

    @property
    def budget(self) -> TokenBudget:
        return TokenBudget(0)


class ChatFakeEvidence:
    """Claims over canned providers, plus one optional page text (for the checkpoint
    test): the claims quote a span of that text so the mention survives the guard."""

    def __init__(
        self,
        claims: Mapping[str, tuple[ClaimedService, ...]] | None = None,
        page_text: str = "",
    ) -> None:
        self._claims = dict(claims or {})
        self._page_text = page_text

    def claims_for(self, provider_keys: Sequence[str]) -> Mapping[str, tuple[ClaimedService, ...]]:
        return {key: self._claims.get(key, ()) for key in provider_keys}

    def page_text(self, provider_key: str, url: str) -> str:
        del provider_key, url
        return self._page_text

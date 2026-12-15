"""One-off migration of this machine's SQLite stores into Postgres, with verification.

Ticket 39 (issue #91), part of the Postgres migration epic. The sources are the four
SQLite stores the pipelines maintain here:

* the application database ``data/ndis.db`` — the ticket 36 repository metadata
  (register, catalogue, links, page metadata, centroids, localities, extraction claims);
* the private Maps export ``data/private/maps_brisbane.db`` — every user table, plus the
  ``provider_summary`` view materialised as a table, all under a ``maps_`` prefix;
* the sqlite-vec pricing-rule index ``data/rule_index.db`` — loaded through the same
  writer port the build uses, so the pgvector store ends up exactly as a ticket 37 build
  would have made it;
* the embedding cache ``data/private/embedding_cache.db`` — merged into the served
  query-time cache of ticket 37.

Idempotency is truncate-and-load for the application and Maps tables: the SQLite files
are the single source of truth until ticket 40 flips the default, so a re-run must leave
the target exactly equal to them, row for row, including rows deleted at the source
since the previous run — which is precisely what the checksum verification compares.
The rule index is replaced per strategy by the port itself. The embedding cache is the
one exception: it is merged (``ON CONFLICT DO NOTHING``), because after a cutover the
Postgres table also holds query-time vectors the server cached since, which a re-run
must not discard.

Verification — the script's final step, and standalone under ``--verify-only`` —
compares per table the row count and a content checksum. Rows are canonicalised value
by value (booleans, dates, floats by exact ``hex`` form), sorted in Python so neither
side's collation can change the outcome, and hashed with SHA-256. The rule index
additionally compares every stored vector within the 1e-5 tolerance the ticket 37
parity test uses, and replays probe searches through both stores. Any mismatch is
reported and the script exits 2. The fixture-based CI test seeds every source, runs the
round trip, then corrupts the target and proves verification fails.

The one content transformation the copy performs: NUL bytes are stripped from text
values, because PostgreSQL text columns cannot store them and the scraped Maps pages
contain some; the canonical form strips them on both sides, so a verified checksum
still means every other byte arrived intact.

What never moves: page text (``data/private/pages/``) and extraction profiles
(``data/private/extraction/``) are files that stay on the server's data bucket
(ticket 41 moved that to GCS; ticket 26's scope
shrunk accordingly); nothing under ``data/private/cost/`` is ever read or copied. Chat
threads are not migrated — the in-memory history is dev-only by design (tickets 16, 38).

Usage::

    uv run python scripts/migrate_sqlite_to_postgres.py --dry-run
    uv run python scripts/migrate_sqlite_to_postgres.py --target-url postgresql://...
    uv run python scripts/migrate_sqlite_to_postgres.py --verify-only --target-url ...

Runbook: ``docs/runbooks/migrate-to-cloud-sql.md``. Exit codes: 0 success, 1 error,
2 verification mismatch.
"""

import argparse
import hashlib
import json
import logging
import sqlite3
import struct
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import sqlite_vec
from sqlalchemy import (
    BigInteger,
    Column,
    Connection,
    Double,
    LargeBinary,
    MetaData,
    Table,
    Text,
    bindparam,
    func,
    insert,
    select,
    text,
)
from sqlalchemy.engine import Engine, make_url

from ndis.adapters.database import create_database_engine
from ndis.adapters.pgvector_embedding_cache import PgvectorEmbeddingCache
from ndis.adapters.pgvector_rule_store import PgvectorRuleStore
from ndis.adapters.rule_vector_store import SqliteVecRuleStore
from ndis.adapters.sqlite_repository import Base, create_sqlite_engine
from ndis.config import database_url
from ndis.domain.pricing import PricingChunk

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_APP_DB = ROOT / "data" / "ndis.db"
DEFAULT_MAPS_DB = ROOT / "data" / "private" / "maps_brisbane.db"
DEFAULT_RULE_INDEX = ROOT / "data" / "rule_index.db"
DEFAULT_CACHE_DB = ROOT / "data" / "private" / "embedding_cache.db"

MAPS_PREFIX = "maps_"
BATCH_SIZE = 1000
VECTOR_TOLERANCE = 1e-5
PROBES_PER_STRATEGY = 3
PROBE_K = 5
KEY_BATCH = 500

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_VERIFY = 2

logger = logging.getLogger("migrate_sqlite_to_postgres")


# --- Canonical values and checksums ---------------------------------------------------------


def clean_text(value: str) -> str:
    """The one content transformation of the copy: PostgreSQL text cannot hold NUL
    bytes, so they are stripped on load — and identically in :func:`canonical`, keeping
    the verification symmetric about the stripped bytes."""
    return value.replace("\x00", "")


def canonical(value: object) -> str:
    """The deterministic text form of one column value, identical on both backends.

    ``float.hex`` is exact (no decimal-repr ambiguity), ``json.dumps`` escapes control
    characters and quotes deterministically, and ``datetime`` is checked before ``date``
    because it is its subclass."""
    if value is None:
        return "n"
    if isinstance(value, bool):
        return "b1" if value else "b0"
    if isinstance(value, int):
        return f"i{value}"
    if isinstance(value, float):
        return f"f{value.hex()}"
    if isinstance(value, str):
        return "s" + json.dumps(clean_text(value))
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "x" + bytes(value).hex()
    if isinstance(value, datetime):
        return f"t{value.isoformat()}"
    if isinstance(value, date):
        return f"d{value.isoformat()}"
    raise TypeError(f"cannot canonicalise a value of type {type(value).__name__}")


def row_line(values: tuple[object, ...]) -> str:
    """One row's canonical line: the values' canonical forms joined by ``\\x1e``."""
    return "\x1e".join(canonical(value) for value in values)


def rows_checksum(rows: list[tuple[object, ...]]) -> tuple[int, str]:
    """Row count and SHA-256 over the rows sorted by their canonical forms.

    Sorting in Python makes the digest independent of both engines' collation; rows that
    tie on every value are identical, so their relative order cannot change the hash."""
    lines = sorted(row_line(row) for row in rows)
    digest = hashlib.sha256()
    for line in lines:
        digest.update(line.encode("utf-8"))
        digest.update(b"\x00")
    return len(lines), digest.hexdigest()


@dataclass
class Check:
    label: str
    ok: bool
    detail: str = ""

    def line(self) -> str:
        suffix = f" ({self.detail})" if self.detail else ""
        return f"{self.label}: {'ok' if self.ok else 'FAIL'}{suffix}"


def read_table(engine: Engine, table: Table) -> list[tuple[object, ...]]:
    """Every row of ``table``, read through the same column types on both engines so the
    SQLAlchemy result processors (booleans, dates) normalise identically."""
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(select(table))]


def table_count(engine: Engine, table: Table) -> int:
    with engine.connect() as connection:
        return int(connection.execute(select(func.count()).select_from(table)).scalar_one())


def verify_pair(
    label: str,
    source_engine: Engine,
    source_table: Table,
    target_engine: Engine,
    target_table: Table,
) -> Check:
    """Row count plus content checksum of one table, source against target. The two
    tables may be different objects (the Maps export is read through its unprefixed
    shadow) as long as their columns and types match."""
    try:
        source_rows = read_table(source_engine, source_table)
        target_rows = read_table(target_engine, target_table)
    except Exception as exc:  # noqa: BLE001 - a broken target is a verification finding
        return Check(label, ok=False, detail=f"{type(exc).__name__}: {exc}")
    source_count, source_digest = rows_checksum(source_rows)
    target_count, target_digest = rows_checksum(target_rows)
    detail = f"rows {source_count} vs {target_count}, "
    detail += "checksum ok" if source_digest == target_digest else "checksum differs"
    return Check(
        label,
        ok=source_count == target_count and source_digest == target_digest,
        detail=detail,
    )


# --- Maps export schema (tables plus views, mirrored under the maps_ prefix) ----------------


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


_DECLARED_TYPES = (
    ("INT", BigInteger()),
    ("CHAR", Text()),
    ("CLOB", Text()),
    ("TEXT", Text()),
    ("BLOB", LargeBinary()),
    ("BINARY", LargeBinary()),
    ("REAL", Double()),
    ("FLOA", Double()),
    ("DOUB", Double()),
    ("NUM", Double()),
)

_TYPEOF_TYPES = {"integer": BigInteger(), "real": Double(), "text": Text(), "blob": LargeBinary()}


def _declared_pg_type(declared: str) -> object:
    """The Postgres type for a declared SQLite column type (type-affinity rules)."""
    upper = declared.upper()
    for marker, pg_type in _DECLARED_TYPES:
        if marker in upper:
            return pg_type
    return Text()


def _typeof_pg_type(connection: sqlite3.Connection, name: str, column: str) -> object:
    """The Postgres type for a view column, inferred from the storage classes it holds."""
    rows = connection.execute(
        f"SELECT DISTINCT typeof({_quote(column)}) FROM {_quote(name)} "
        f"WHERE {_quote(column)} IS NOT NULL LIMIT 4"
    ).fetchall()
    for (storage,) in rows:
        if storage in _TYPEOF_TYPES:
            return _TYPEOF_TYPES[storage]
    return Text()


@dataclass
class MapsSpec:
    name: str
    columns: list[tuple[str, object, bool, bool]] = field(default_factory=list)


def maps_specs(maps_path: Path) -> list[MapsSpec]:
    """Column plans for every user table and view of the Maps export. Views are
    materialised; foreign keys are not recreated — the export is an archive copy whose
    equality the checksums prove, and the SQLite files stay the source of truth."""
    connection = sqlite3.connect(maps_path)
    try:
        objects = connection.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        specs: list[MapsSpec] = []
        for name, _kind in objects:
            info = connection.execute(f"PRAGMA table_info({_quote(name)})").fetchall()
            columns = []
            for _cid, column_name, declared, not_null, _default, pk in info:
                pg_type = (
                    _typeof_pg_type(connection, name, column_name)
                    if declared == ""
                    else _declared_pg_type(declared)
                )
                columns.append((column_name, pg_type, bool(pk), not not_null))
            specs.append(MapsSpec(name, columns))
        return specs
    finally:
        connection.close()


def maps_table_pair(spec: MapsSpec) -> tuple[Table, Table]:
    """(source shadow, prefixed target) for one Maps table: identical columns and types
    so reads go through identical result processors on both engines."""
    source_columns = [
        Column(name, pg_type, primary_key=pk, nullable=False if pk else nullable)
        for name, pg_type, pk, nullable in spec.columns
    ]
    target_columns = [
        Column(name, pg_type, primary_key=pk, nullable=False if pk else nullable)
        for name, pg_type, pk, nullable in spec.columns
    ]
    source = Table(spec.name, MetaData(), *source_columns)
    target = Table(MAPS_PREFIX + spec.name, MetaData(), *target_columns)
    return source, target


def create_maps_tables(target_engine: Engine, pairs: list[tuple[Table, Table]]) -> None:
    metadata = MetaData()
    for _source, target in pairs:
        target.to_metadata(metadata)
    metadata.create_all(target_engine)


# --- Rule index source ----------------------------------------------------------------------


@dataclass
class RuleStrategySource:
    strategy: str
    pages: list[int]
    texts: list[str]
    vectors: list[tuple[float, ...]]


@dataclass
class RuleIndexSource:
    dimension: int | None
    strategies: list[RuleStrategySource]


def read_rule_index(path: Path) -> RuleIndexSource:
    """The chunks and stored vectors of the sqlite-vec index, per strategy in chunk-id
    order. Vectors come back exactly as the build stored them: float32 of the
    unit-normalised embeddings."""
    connection = sqlite3.connect(path)
    connection.enable_load_extension(True)
    sqlite_vec.load(connection)
    connection.enable_load_extension(False)
    try:
        row = connection.execute("SELECT value FROM rule_meta WHERE key = 'dimension'").fetchone()
        dimension = int(row[0]) if row else None
        strategies: list[RuleStrategySource] = []
        names = [
            str(name)
            for (name,) in connection.execute(
                "SELECT DISTINCT strategy FROM rule_chunks ORDER BY strategy"
            )
        ]
        for strategy in names:
            chunks = connection.execute(
                "SELECT chunk_id, page, text FROM rule_chunks WHERE strategy = ? ORDER BY chunk_id",
                (strategy,),
            ).fetchall()
            vectors_by_id = {
                int(rowid): blob
                for rowid, blob in connection.execute(
                    f"SELECT rowid, chunk_vector FROM rule_vec_{strategy}"
                )
            }
            strategies.append(
                RuleStrategySource(
                    strategy=strategy,
                    pages=[int(page) for _chunk_id, page, _text in chunks],
                    texts=[str(chunk_text) for _chunk_id, _page, chunk_text in chunks],
                    vectors=[
                        struct.unpack(f"{dimension}f", vectors_by_id[int(chunk_id)])
                        for chunk_id, _page, _text in chunks
                    ],
                )
            )
        return RuleIndexSource(dimension=dimension, strategies=strategies)
    finally:
        connection.close()


def load_rule_index(source: RuleIndexSource, store: PgvectorRuleStore) -> dict[str, int]:
    """Build every strategy of the pgvector store from the source through the same port
    the build script uses (unit-normalised, per-strategy replace, HNSW index)."""
    counts: dict[str, int] = {}
    for entry in source.strategies:
        chunks = [
            PricingChunk(entry.strategy, page, chunk_text)
            for page, chunk_text in zip(entry.pages, entry.texts, strict=True)
        ]
        store.replace_strategy(entry.strategy, chunks, entry.vectors)
        counts[entry.strategy] = len(chunks)
    return counts


# --- Embedding cache source -----------------------------------------------------------------


def read_embedding_cache(path: Path) -> list[tuple[str, str, int, tuple[float, ...]]]:
    """The cache rows as (key, model, dim, vector); the vector unpacks from the stored
    float32 blob to the exact doubles the Postgres ``double precision[]`` column keeps."""
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute("SELECT key, model, dim, vector FROM embedding_cache").fetchall()
        return [
            (str(key), str(model), int(dim), struct.unpack(f"{int(dim)}f", blob))
            for key, model, dim, blob in rows
        ]
    finally:
        connection.close()


def load_embedding_cache(
    rows: list[tuple[str, str, int, tuple[float, ...]]], engine: Engine
) -> None:
    """Merge the cache rows into the served Postgres cache; existing keys are kept."""
    payloads = [
        {"key": key, "model": model, "dim": dim, "vector": list(vector)}
        for key, model, dim, vector in rows
    ]
    with engine.begin() as connection:
        for start in range(0, len(payloads), BATCH_SIZE):
            connection.execute(
                text(
                    "INSERT INTO embedding_cache (key, model, dim, vector) "
                    "VALUES (:key, :model, :dim, :vector) ON CONFLICT (key) DO NOTHING"
                ),
                payloads[start : start + BATCH_SIZE],
            )


# --- Verification of the rule index and the cache -------------------------------------------


def _parse_vector_literal(literal: object) -> tuple[float, ...]:
    """The floats of a pgvector text output (``[v,v,...]``)."""
    body = str(literal).strip()
    if body.startswith("[") and body.endswith("]"):
        body = body[1:-1]
    return tuple(float(part) for part in body.split(",") if part)


def _vector_gap(source: tuple[float, ...], target: tuple[float, ...]) -> float:
    return max((abs(left - right) for left, right in zip(source, target, strict=True)), default=0.0)


def _probe_findings(
    entry: RuleStrategySource, sqlite_store: SqliteVecRuleStore, store: PgvectorRuleStore
) -> list[str]:
    """Replay a few stored chunk vectors as queries through both stores; the served
    top-k (page, text) must be identical and the similarities equal within tolerance."""
    if not entry.vectors:
        return []
    step = max(1, len(entry.vectors) // PROBES_PER_STRATEGY)
    findings: list[str] = []
    for index in range(0, len(entry.vectors), step):
        query = entry.vectors[index]
        sqlite_results = sqlite_store.search(entry.strategy, query, PROBE_K)
        pg_results = store.search(entry.strategy, query, PROBE_K)
        if [(result.chunk.page, result.chunk.text) for result in sqlite_results] != [
            (result.chunk.page, result.chunk.text) for result in pg_results
        ]:
            findings.append(f"probe {index}: top-{PROBE_K} order differs")
            continue
        sqlite_scores = [result.similarity for result in sqlite_results]
        pg_scores = [result.similarity for result in pg_results]
        if any(
            abs(left - right) > VECTOR_TOLERANCE
            for left, right in zip(sqlite_scores, pg_scores, strict=True)
        ):
            findings.append(f"probe {index}: similarity differs")
    return findings


def verify_rule_index(
    source: RuleIndexSource, source_path: Path, store: PgvectorRuleStore, index_engine: Engine
) -> list[Check]:
    """Dimension, per-strategy counts, a content checksum over (strategy, page, text),
    every stored vector within tolerance, and probe searches through both stores."""
    checks: list[Check] = []
    target_dimension = store.dimension()
    checks.append(
        Check(
            "rule index dimension",
            source.dimension == target_dimension,
            f"{source.dimension} vs {target_dimension}",
        )
    )
    sqlite_store = SqliteVecRuleStore(source_path)
    try:
        for entry in source.strategies:
            problems: list[str] = []
            target_count = store.count(entry.strategy)
            if target_count != len(entry.texts):
                problems.append(f"{len(entry.texts)} source chunks vs {target_count} target chunks")
            else:
                with index_engine.connect() as connection:
                    rows = connection.execute(
                        text(
                            "SELECT strategy, page, text, embedding FROM rule_chunks "
                            "WHERE strategy = :strategy"
                        ),
                        {"strategy": entry.strategy},
                    ).fetchall()
                source_contents = sorted(
                    row_line((entry.strategy, page, chunk_text))
                    for page, chunk_text in zip(entry.pages, entry.texts, strict=True)
                )
                target_contents = sorted(
                    row_line((str(strategy), int(page), str(chunk_text)))
                    for strategy, page, chunk_text, _literal in rows
                )
                if target_contents != source_contents:
                    problems.append("chunk content differs")
                target_by_content = {
                    (str(strategy), int(page), str(chunk_text)): _parse_vector_literal(literal)
                    for strategy, page, chunk_text, literal in rows
                }
                worst = 0.0
                for page, chunk_text, vector in zip(
                    entry.pages, entry.texts, entry.vectors, strict=True
                ):
                    target_vector = target_by_content.get((entry.strategy, page, chunk_text))
                    if target_vector is None:
                        problems.append("chunks unmatched against vectors")
                        break
                    worst = max(worst, _vector_gap(vector, target_vector))
                else:
                    if worst > VECTOR_TOLERANCE:
                        problems.append(
                            f"vectors differ by {worst:.2e} (tolerance {VECTOR_TOLERANCE:.0e})"
                        )
                try:
                    problems.extend(_probe_findings(entry, sqlite_store, store))
                except Exception as exc:  # noqa: BLE001 - a broken store is a finding
                    problems.append(f"probe search failed: {type(exc).__name__}: {exc}")
            checks.append(
                Check(
                    f"rule index[{entry.strategy}]",
                    ok=not problems,
                    detail=f"{len(entry.texts)} chunks; " + ("; ".join(problems) or "ok"),
                )
            )
    finally:
        sqlite_store.close()
    return checks


def verify_embedding_cache(
    rows: list[tuple[str, str, int, tuple[float, ...]]], engine: Engine
) -> Check:
    """Every source row must be present in the target with the same model, dimension and
    exact vector values (the target may hold more: query-time vectors cached after a
    cutover)."""
    with engine.connect() as connection:
        target_count = int(
            connection.execute(text("SELECT COUNT(*) FROM embedding_cache")).scalar_one()
        )
        found: dict[str, tuple[str, int, list[float]]] = {}
        for start in range(0, len(rows), KEY_BATCH):
            group = [row[0] for row in rows[start : start + KEY_BATCH]]
            statement = text(
                "SELECT key, model, dim, vector FROM embedding_cache WHERE key IN :keys"
            ).bindparams(bindparam("keys", expanding=True))
            for key, model, dim, vector in connection.execute(statement, {"keys": group}):
                found[str(key)] = (str(model), int(dim), [float(value) for value in vector])
    problems: list[str] = []
    if target_count < len(rows):
        problems.append(f"target holds {target_count} rows, source has {len(rows)}")
    missing = sum(1 for key, _model, _dim, _vector in rows if key not in found)
    if missing:
        problems.append(f"{missing} source keys missing from the target")
    mismatched = sum(
        1
        for key, model, dim, vector in rows
        if key in found and found[key] != (model, dim, list(vector))
    )
    if mismatched:
        problems.append(f"{mismatched} source rows differ in the target")
    return Check(
        f"embedding cache ({len(rows)} source rows)",
        ok=not problems,
        detail="; ".join(problems),
    )


# --- Loading --------------------------------------------------------------------------------


def load_table(connection: Connection, table: Table, rows: list[tuple[object, ...]]) -> int:
    names = [column.name for column in table.columns]
    payloads = [
        {
            name: clean_text(value) if isinstance(value, str) else value
            for name, value in zip(names, row, strict=True)
        }
        for row in rows
    ]
    for start in range(0, len(payloads), BATCH_SIZE):
        connection.execute(insert(table), payloads[start : start + BATCH_SIZE])
    return len(payloads)


def truncate_tables(connection: Connection, tables: list[Table]) -> None:
    names = ", ".join(_quote(table.name) for table in tables)
    connection.execute(text(f"TRUNCATE TABLE {names} CASCADE"))


def sync_outlet_sequence(connection: Connection) -> None:
    """The outlets primary key arrives as explicit SQLite rowids; the target sequence
    must continue past it or the next application insert collides."""
    sequence = connection.execute(
        text("SELECT pg_get_serial_sequence('outlets', 'id')")
    ).scalar_one_or_none()
    if sequence is None:
        return
    connection.execute(
        text(
            "SELECT setval(:sequence, COALESCE((SELECT MAX(id) FROM outlets), 1), "
            "COALESCE((SELECT EXISTS (SELECT 1 FROM outlets)), false))"
        ),
        {"sequence": sequence},
    )


# --- Planning -------------------------------------------------------------------------------


def existing_tables_from_url(url: str) -> set[str] | None:
    """The target's table names, or ``None`` when the URL is empty or unreachable."""
    if not url:
        return None
    engine = create_database_engine(url)
    try:
        with engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                )
            )
            return {str(row[0]) for row in rows}
    except Exception:  # noqa: BLE001 - planning continues without target knowledge
        return None
    finally:
        engine.dispose()


def sqlite_counts(path: Path, names: list[str]) -> dict[str, int]:
    connection = sqlite3.connect(path)
    try:
        return {
            name: int(connection.execute(f"SELECT COUNT(*) FROM {_quote(name)}").fetchone()[0])
            for name in names
        }
    finally:
        connection.close()


def mask_url(url: str) -> str:
    try:
        return make_url(url).render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001 - masking must never fail the run
        return "<unparseable url>"


def plan(args: argparse.Namespace) -> int:
    logger.info("dry run — nothing is written")
    logger.info("target: %s", mask_url(args.target_url))
    logger.info("index target: %s", mask_url(args.index_url))
    app_engine = create_sqlite_engine(args.sqlite)
    try:
        app_counts = {
            table.name: table_count(app_engine, table) for table in Base.metadata.sorted_tables
        }
    finally:
        app_engine.dispose()
    logger.info("app database %s:", args.sqlite)
    for name, count in app_counts.items():
        logger.info("  %s %d", name, count)
    if not args.skip_maps:
        specs = maps_specs(args.maps)
        counts = sqlite_counts(args.maps, [spec.name for spec in specs])
        logger.info("maps export %s:", args.maps)
        for name, count in counts.items():
            logger.info("  %s%s %d", MAPS_PREFIX, name, count)
    if not args.skip_rule_index:
        index = read_rule_index(args.rule_index)
        logger.info(
            "rule index %s: dimension %s, %s",
            args.rule_index,
            index.dimension,
            ", ".join(f"{entry.strategy} {len(entry.texts)}" for entry in index.strategies),
        )
    if not args.skip_cache:
        rows = read_embedding_cache(args.cache)
        logger.info("embedding cache %s: %d rows", args.cache, len(rows))
    target_tables = existing_tables_from_url(args.target_url)
    if target_tables is None:
        logger.info("target unreachable or unset — table inventory unknown")
    else:
        missing = sorted(name for name in app_counts if name not in target_tables)
        logger.info(
            "target: %d tables present; app tables still to create: %s",
            len(target_tables),
            ", ".join(missing) or "none",
        )
    return EXIT_OK


# --- Migration and verification -------------------------------------------------------------


def migrate(
    args: argparse.Namespace,
    source_engine: Engine,
    target_engine: Engine,
    index_engine: Engine,
) -> PgvectorRuleStore | None:
    """Create the target schema, truncate-and-load the application and Maps tables,
    rebuild the rule index through its port, merge the embedding cache."""
    Base.metadata.create_all(target_engine)
    pairs: list[tuple[Table, Table]] = []
    maps_engine: Engine | None = None
    if not args.skip_maps:
        pairs = [maps_table_pair(spec) for spec in maps_specs(args.maps)]
        create_maps_tables(target_engine, pairs)
        maps_engine = create_sqlite_engine(args.maps)
    rule_store = None if args.skip_rule_index else PgvectorRuleStore(args.index_url)
    if not args.skip_cache:
        PgvectorEmbeddingCache(args.index_url)
    try:
        with target_engine.begin() as connection:
            truncate_tables(connection, list(Base.metadata.sorted_tables))
            if pairs:
                truncate_tables(connection, [target for _source, target in pairs])
            for table in Base.metadata.sorted_tables:
                rows = read_table(source_engine, table)
                logger.info("loaded %s: %d rows", table.name, load_table(connection, table, rows))
            for source_table, target_table in pairs:
                rows = read_table(maps_engine, source_table)
                logger.info(
                    "loaded %s: %d rows",
                    target_table.name,
                    load_table(connection, target_table, rows),
                )
            sync_outlet_sequence(connection)
    finally:
        if maps_engine is not None:
            maps_engine.dispose()
    if rule_store is not None:
        source = read_rule_index(args.rule_index)
        counts = load_rule_index(source, rule_store)
        logger.info(
            "loaded rule index: dimension %s, %s",
            source.dimension,
            ", ".join(f"{name} {count}" for name, count in counts.items()),
        )
    if not args.skip_cache:
        rows = read_embedding_cache(args.cache)
        load_embedding_cache(rows, index_engine)
        logger.info("merged embedding cache: %d rows", len(rows))
    return rule_store


def verify(
    args: argparse.Namespace,
    source_engine: Engine,
    target_engine: Engine,
    index_engine: Engine,
    rule_store: PgvectorRuleStore | None,
) -> list[Check]:
    checks: list[Check] = []
    for table in Base.metadata.sorted_tables:
        checks.append(verify_pair(table.name, source_engine, table, target_engine, table))
    if not args.skip_maps:
        maps_engine = create_sqlite_engine(args.maps)
        try:
            for spec in maps_specs(args.maps):
                source_table, target_table = maps_table_pair(spec)
                checks.append(
                    verify_pair(
                        target_table.name, maps_engine, source_table, target_engine, target_table
                    )
                )
        finally:
            maps_engine.dispose()
    rule_tables = existing_tables_from_url(args.index_url) or set()
    if not args.skip_rule_index:
        if "rule_chunks" not in rule_tables:
            checks.append(Check("rule index", ok=False, detail="rule_chunks missing on target"))
        else:
            checks.extend(
                verify_rule_index(
                    read_rule_index(args.rule_index),
                    args.rule_index,
                    rule_store or PgvectorRuleStore(args.index_url),
                    index_engine,
                )
            )
    if not args.skip_cache:
        if "embedding_cache" not in rule_tables:
            checks.append(
                Check("embedding cache", ok=False, detail="embedding_cache missing on target")
            )
        else:
            checks.append(verify_embedding_cache(read_embedding_cache(args.cache), index_engine))
    return checks


def migrate_and_verify(args: argparse.Namespace) -> int:
    if not args.target_url:
        logger.error("no target URL: pass --target-url or set NDIS_DATABASE_URL")
        return EXIT_ERROR
    source_engine = create_sqlite_engine(args.sqlite)
    target_engine = create_database_engine(args.target_url)
    index_engine = create_database_engine(args.index_url)
    rule_store: PgvectorRuleStore | None = None
    try:
        if not args.verify_only:
            rule_store = migrate(args, source_engine, target_engine, index_engine)
        checks = verify(args, source_engine, target_engine, index_engine, rule_store)
    finally:
        if rule_store is not None:
            rule_store.close()
        source_engine.dispose()
        target_engine.dispose()
        index_engine.dispose()
    for check in checks:
        logger.info("%s", check.line())
    failures = [check for check in checks if not check.ok]
    if failures:
        logger.error("verification FAILED: %d of %d checks", len(failures), len(checks))
        return EXIT_VERIFY
    logger.info("verification passed: %d checks", len(checks))
    return EXIT_OK


# --- Entry point ----------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--target-url",
        default=database_url(),
        help="Postgres URL of the application database (default: NDIS_DATABASE_URL)",
    )
    parser.add_argument(
        "--index-url",
        default=None,
        help="Postgres URL for the rule index and embedding cache (default: the target URL)",
    )
    parser.add_argument("--sqlite", type=Path, default=DEFAULT_APP_DB, help="application database")
    parser.add_argument("--maps", type=Path, default=DEFAULT_MAPS_DB, help="Maps export")
    parser.add_argument("--rule-index", type=Path, default=DEFAULT_RULE_INDEX, help="rule index")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE_DB, help="embedding cache")
    parser.add_argument("--skip-maps", action="store_true", help="do not migrate the Maps export")
    parser.add_argument(
        "--skip-rule-index", action="store_true", help="do not migrate the rule index"
    )
    parser.add_argument(
        "--skip-cache", action="store_true", help="do not migrate the embedding cache"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="print the plan and write nothing")
    mode.add_argument("--verify-only", action="store_true", help="verify an existing migration")
    args = parser.parse_args(argv)
    if args.index_url is None:
        args.index_url = args.target_url
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for label, path in (
        ("app database", args.sqlite),
        ("maps export", None if args.skip_maps else args.maps),
        ("rule index", None if args.skip_rule_index else args.rule_index),
        ("embedding cache", None if args.skip_cache else args.cache),
    ):
        if path is not None and not path.is_file():
            logger.error("%s not found at %s", label, path)
            return EXIT_ERROR
    if args.dry_run:
        return plan(args)
    return migrate_and_verify(args)


if __name__ == "__main__":
    sys.exit(main())

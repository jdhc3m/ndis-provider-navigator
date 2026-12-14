"""The research findings cache: the no-op default and the Postgres adapter.

``NoOpFindingCache`` is the default (no ``CHAT_DATABASE_URL``): ``load`` is always empty and
``save`` writes nothing, so a research run simply always does the work — the same
"tests/dev default" shape the in-memory chat checkpointer has (ticket 38).

``PgFindingCache`` stores findings in ``ndis_chat.research_findings`` in the database behind
``CHAT_DATABASE_URL``, with row-level security enabled. Only public-safe values leave the
process: the quote (already bounded to the evidence maximum by the domain) and the URL.
Page text itself never reaches the cache — it stays under ``data/private/pages/``.

The upsert is keyed ``(abn, source, kind, value)``, so saving the same run twice leaves the
same rows: the cache is idempotent.
"""

from collections.abc import Sequence

from sqlalchemy import Engine, text

from ndis.adapters.database import create_database_engine
from ndis.domain.research import Finding, FindingSource

SCHEMA = "ndis_chat"
TABLE = "research_findings"

_SCHEMA_SQL = (
    f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}",
    f"""CREATE TABLE IF NOT EXISTS {SCHEMA}.{TABLE} (
        abn TEXT NOT NULL,
        source TEXT NOT NULL,
        kind TEXT NOT NULL,
        value TEXT NOT NULL,
        quote TEXT,
        url TEXT,
        observed_at DATE NOT NULL,
        PRIMARY KEY (abn, source, kind, value)
    )""",
    f"ALTER TABLE {SCHEMA}.{TABLE} ENABLE ROW LEVEL SECURITY",
    f"DROP POLICY IF EXISTS {TABLE}_access ON {SCHEMA}.{TABLE}",
    f"""CREATE POLICY {TABLE}_access ON {SCHEMA}.{TABLE}
        FOR ALL USING (true) WITH CHECK (true)""",
)

_UPSERT = text(
    f"""INSERT INTO {SCHEMA}.{TABLE} (abn, source, kind, value, quote, url, observed_at)
    VALUES (:abn, :source, :kind, :value, :quote, :url, :observed_at)
    ON CONFLICT (abn, source, kind, value) DO UPDATE SET
        quote = EXCLUDED.quote,
        url = EXCLUDED.url,
        observed_at = EXCLUDED.observed_at"""
)

_SELECT = text(
    f"""SELECT source, kind, value, quote, url, observed_at
    FROM {SCHEMA}.{TABLE}
    WHERE abn = :abn
    ORDER BY source, kind, value"""
)


class NoOpFindingCache:
    """The default cache: nothing is stored or served, so every run does the work."""

    def load(self, abn: str) -> tuple[Finding, ...]:
        del abn
        return ()

    def save(self, abn: str, findings: Sequence[Finding]) -> None:
        del abn, findings


def ensure_research_schema(engine: Engine) -> None:
    """Create the ``ndis_chat`` schema, the findings table and its RLS policy (idempotent)."""
    with engine.begin() as connection:
        for statement in _SCHEMA_SQL:
            connection.execute(text(statement))


class PgFindingCache:
    """``FindingCache`` over ``ndis_chat.research_findings`` in the chat database."""

    def __init__(self, url: str) -> None:
        self._engine: Engine = create_database_engine(url)
        ensure_research_schema(self._engine)

    def close(self) -> None:
        self._engine.dispose()

    def load(self, abn: str) -> tuple[Finding, ...]:
        with self._engine.connect() as connection:
            rows = connection.execute(_SELECT, {"abn": abn}).fetchall()
        return tuple(
            Finding(
                abn=abn,
                source=FindingSource(source),
                kind=kind,
                value=value,
                quote=quote,
                url=url,
                observed_at=observed_at,
            )
            for source, kind, value, quote, url, observed_at in rows
        )

    def save(self, abn: str, findings: Sequence[Finding]) -> None:
        rows = [
            {
                "abn": finding.abn,
                "source": finding.source.value,
                "kind": finding.kind,
                "value": finding.value,
                "quote": finding.quote,
                "url": finding.url,
                "observed_at": finding.observed_at,
            }
            for finding in findings
            if finding.abn == abn
        ]
        if not rows:
            return
        with self._engine.begin() as connection:
            connection.execute(_UPSERT, rows)

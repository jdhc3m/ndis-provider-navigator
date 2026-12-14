"""A ``pgvector``-backed vector store for the pricing-rule chunks (ticket 37).

The Postgres counterpart of :mod:`ndis.adapters.rule_vector_store`: the same ports
(:class:`ndis.application.pricing.RuleVectorStore` and ``RuleIndexWriter``), the same
semantics — unit-normalised vectors, cosine similarity, per-strategy replace, one
dimension fixed by the first build — served from a ``rule_chunks`` table with a
``vector`` column in the Postgres database behind ``NDIS_RULE_INDEX_URL``.

No Python pgvector client is needed: vectors travel as ``'[1,2,...]'::vector`` text
literals with an explicit cast, formatted with ``repr`` so the double values round to
the same float32 the sqlite-vec path stores.

Ranking is HNSW with one twist: HNSW indexes accept at most 2,000 dimensions and the
embeddings are 3,072, so the per-strategy partial index is an *expression* index over
``embedding::halfvec(dim)`` (half precision, up to 4,000). The index only picks
candidates — a materialized CTE ordered by the half-precision distance — and the outer
query re-ranks those candidates with the exact float4 ``embedding <=> query`` cosine
distance, so the returned scores are the same quantity the sqlite-vec adapter computes.
``hnsw.ef_search`` is raised inside the search transaction so the served corpus
(~460 chunks) is searched near-exactly, matching the exact scan the golden retrieval
eval measured against sqlite-vec.
"""

import re
from collections.abc import Sequence

from sqlalchemy import Engine, text

from ndis.adapters.database import create_database_engine
from ndis.adapters.rule_vector_store import normalize
from ndis.application.pricing import ScoredChunk
from ndis.domain.pricing import PricingChunk

_SCHEMA = (
    "CREATE EXTENSION IF NOT EXISTS vector",
    "CREATE TABLE IF NOT EXISTS rule_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS rule_chunks (
        chunk_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        strategy TEXT NOT NULL,
        page INTEGER NOT NULL,
        text TEXT NOT NULL,
        embedding vector
    )""",
)

# HNSW explores this many candidates per search. pgvector's default (40) is tuned for
# corpora far larger than the served ~460 chunks; 200 keeps the top-k essentially exact
# at this size, which is what the sqlite-vec adapter (an exact scan) serves today.
EF_SEARCH = 200

# Half-precision candidate selection: the CTE finds the nearest chunk ids through the
# halfvec expression index, the outer query re-ranks them on the exact vector column.
# The query vector is bound twice (:query_half, :query_exact) because one parameter
# cannot be cast to two types — Postgres would resolve it as halfvec and silently
# quantise the exact distance too.
_CANDIDATE_SQL = """
WITH candidates AS MATERIALIZED (
    SELECT c.chunk_id
    FROM rule_chunks c
    WHERE c.strategy = '{strategy}'
    ORDER BY (c.embedding::halfvec({dim})) <=> CAST(:query_half AS halfvec({dim}))
    LIMIT :k
)
SELECT c.page, c.text, c.embedding <=> CAST(:query_exact AS vector) AS distance
FROM rule_chunks c
JOIN candidates ON candidates.chunk_id = c.chunk_id
ORDER BY distance, c.chunk_id
"""

_STRATEGY_PATTERN = re.compile(r"^[a-z_]{1,64}$")


def vector_literal(vector: Sequence[float]) -> str:
    """The ``'[v,v,...]'`` text pgvector parses, one entry per dimension."""
    return "[" + ",".join(repr(float(value)) for value in vector) + "]"


def _checked_strategy(strategy: str) -> str:
    """The strategy name as a safe SQL literal (strategies are a fixed vocabulary)."""
    if not _STRATEGY_PATTERN.fullmatch(strategy):
        raise ValueError(f"unsupported strategy name {strategy!r}")
    return strategy


class PgvectorRuleStore:
    """Read/write port over the rule index in Postgres; one engine, one pool.

    The store owns its engine (created from the URL, disposed on ``close``) the way the
    SQLite store owns its connection. Connections come from the pool per statement, so
    concurrent requests need no lock; ``replace_strategy`` runs inside one transaction.
    """

    def __init__(self, url: str) -> None:
        self._engine: Engine = create_database_engine(url)
        with self._engine.begin() as connection:
            for statement in _SCHEMA:
                connection.execute(text(statement))

    def close(self) -> None:
        self._engine.dispose()

    def _dimension(self, connection) -> int | None:
        row = connection.execute(
            text("SELECT value FROM rule_meta WHERE key = 'dimension'")
        ).first()
        return int(row[0]) if row else None

    def dimension(self) -> int | None:
        """The embedding dimension the index was built with, or ``None`` when empty."""
        with self._engine.connect() as connection:
            return self._dimension(connection)

    def is_empty(self) -> bool:
        """Whether the index holds no chunks at all (the served "not built" state)."""
        with self._engine.connect() as connection:
            return not connection.execute(
                text("SELECT EXISTS (SELECT 1 FROM rule_chunks)")
            ).scalar()

    def replace_strategy(
        self, strategy: str, chunks: Sequence[PricingChunk], vectors: Sequence[Sequence[float]]
    ) -> None:
        """Drop the stored chunks of ``strategy`` and store these unit-normalised instead.

        The first build fixes the dimension: the ``vector`` column is typed to it (an
        ``ALTER TABLE`` rewrite) and the value is recorded in ``rule_meta``; a later
        build with a different dimension raises, exactly like the sqlite-vec store."""
        if len(chunks) != len(vectors):
            raise ValueError("one vector per chunk required")
        literal_strategy = _checked_strategy(strategy)
        with self._engine.begin() as connection:
            known = self._dimension(connection)
            if not chunks:
                self._drop_strategy(connection, literal_strategy)
                return
            dim = len(vectors[0])
            if any(len(vector) != dim for vector in vectors):
                raise ValueError("all vectors must have the same length")
            if known is not None and known != dim:
                raise ValueError(
                    f"index dimension {known} does not match embedding dimension {dim}"
                )
            self._drop_strategy(connection, literal_strategy)
            if known is None:
                connection.execute(
                    text(f"ALTER TABLE rule_chunks ALTER COLUMN embedding TYPE vector({dim})")
                )
                connection.execute(
                    text("INSERT INTO rule_meta (key, value) VALUES ('dimension', :dim)"),
                    {"dim": str(dim)},
                )
            connection.execute(
                text(
                    "INSERT INTO rule_chunks (strategy, page, text, embedding) "
                    "VALUES (:strategy, :page, :chunk_text, CAST(:embedding AS vector))"
                ),
                [
                    {
                        "strategy": strategy,
                        "page": chunk.page,
                        "chunk_text": chunk.text,
                        "embedding": vector_literal(normalize(vector)),
                    }
                    for chunk, vector in zip(chunks, vectors, strict=True)
                ],
            )
            connection.execute(
                text(
                    f"CREATE INDEX rule_vec_{literal_strategy} ON rule_chunks "
                    f"USING hnsw ((embedding::halfvec({dim})) halfvec_cosine_ops) "
                    f"WHERE strategy = '{literal_strategy}'"
                )
            )

    def _drop_strategy(self, connection, literal_strategy: str) -> None:
        connection.execute(
            text("DELETE FROM rule_chunks WHERE strategy = :strategy"),
            {"strategy": literal_strategy},
        )
        connection.execute(text(f"DROP INDEX IF EXISTS rule_vec_{literal_strategy}"))

    def count(self, strategy: str) -> int:
        with self._engine.connect() as connection:
            row = connection.execute(
                text("SELECT COUNT(*) FROM rule_chunks WHERE strategy = :strategy"),
                {"strategy": strategy},
            ).first()
            return int(row[0]) if row else 0

    def search(
        self, strategy: str, query_vector: Sequence[float], k: int
    ) -> tuple[ScoredChunk, ...]:
        """The ``k`` chunks of ``strategy`` nearest to the (normalised) query vector,
        nearest first; empty when the index holds no chunks of that strategy."""
        if not _STRATEGY_PATTERN.fullmatch(strategy):
            raise ValueError(f"unsupported strategy name {strategy!r}")
        with self._engine.begin() as connection:
            if not connection.execute(
                text("SELECT EXISTS (SELECT 1 FROM rule_chunks WHERE strategy = :strategy)"),
                {"strategy": strategy},
            ).scalar():
                return ()
            dim = self._dimension(connection)
            if dim is None:
                return ()
            if len(query_vector) != dim:
                raise ValueError(f"query vector must have the index dimension {dim}")
            connection.execute(text(f"SET LOCAL hnsw.ef_search = {EF_SEARCH}"))
            rows = connection.execute(
                text(_CANDIDATE_SQL.format(strategy=strategy, dim=dim)),
                {
                    "query_half": vector_literal(normalize(query_vector)),
                    "query_exact": vector_literal(normalize(query_vector)),
                    "k": k,
                },
            ).fetchall()
        # pgvector's cosine distance is ``1 - cosine similarity``; with unit-normalised
        # vectors that is the same quantity the sqlite-vec path recovers from L2.
        return tuple(
            ScoredChunk(
                chunk=PricingChunk(strategy, page, chunk_text),
                similarity=1.0 - distance,
            )
            for page, chunk_text, distance in rows
        )

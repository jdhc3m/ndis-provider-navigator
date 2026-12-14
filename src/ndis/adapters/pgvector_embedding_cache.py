"""A content-hash-keyed embedding cache in Postgres (ticket 37).

The served counterpart of :mod:`ndis.adapters.embedding_cache`: the same interface and
the same ``sha256(model + \\x00 + text)`` key, stored as a ``double precision[]`` column
in the same Postgres database the pgvector rule index is served from — so the query-time
cache survives process restarts on the server, where ``data/private/`` is not the build
machine. The build-time cache on the Mac stays the local SQLite file: it is written by
``scripts/build_rule_index.py`` next to the other model-call artefacts and is never
served.
"""

from collections.abc import Sequence

from sqlalchemy import Engine, bindparam, text

from ndis.adapters.database import create_database_engine
from ndis.adapters.embedding_cache import Vector, cache_key

_SCHEMA = """
CREATE TABLE IF NOT EXISTS embedding_cache (
    key TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector DOUBLE PRECISION[] NOT NULL
)
"""

_BATCH = 500


class PgvectorEmbeddingCache:
    """A Postgres store of vectors keyed by content hash; one table, reused by every
    served request. Vectors round-trip as exact ``double precision`` values."""

    def __init__(self, url: str) -> None:
        self._engine: Engine = create_database_engine(url)
        with self._engine.begin() as connection:
            connection.execute(text(_SCHEMA))

    def close(self) -> None:
        self._engine.dispose()

    def get(self, model: str, texts: Sequence[str]) -> tuple[Vector | None, ...]:
        """The cached vector per text, ``None`` where the text has not been embedded."""
        keys = [cache_key(model, text) for text in texts]
        found: dict[str, Vector] = {}
        with self._engine.connect() as connection:
            for start in range(0, len(keys), _BATCH):
                group = keys[start : start + _BATCH]
                rows = connection.execute(
                    text("SELECT key, vector FROM embedding_cache WHERE key IN :keys").bindparams(
                        bindparam("keys", expanding=True)
                    ),
                    {"keys": group},
                ).fetchall()
                for key, values in rows:
                    found[key] = tuple(float(value) for value in values)
        return tuple(found.get(key) for key in keys)

    def put(self, model: str, texts: Sequence[str], vectors: Sequence[Vector]) -> None:
        """Cache one vector per text; existing keys are left as they are."""
        if len(texts) != len(vectors):
            raise ValueError("one vector per text required")
        rows = [
            {
                "key": cache_key(model, text),
                "model": model,
                "dim": len(vector),
                "vector": list(vector),
            }
            for text, vector in zip(texts, vectors, strict=True)
        ]
        with self._engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO embedding_cache (key, model, dim, vector) "
                    "VALUES (:key, :model, :dim, :vector) "
                    "ON CONFLICT (key) DO NOTHING"
                ),
                rows,
            )

    def count(self) -> int:
        with self._engine.connect() as connection:
            row = connection.execute(text("SELECT COUNT(*) FROM embedding_cache")).first()
            return int(row[0]) if row else 0

"""Engine factory for the configured database backend (ticket 36).

The repositories in ``sqlite_repository`` are dialect-neutral SQLAlchemy — the engine
decides the dialect. SQLite stays the default everywhere (a file next to the data), and
``NDIS_DATABASE_URL`` moves the served database to Postgres 16 (Cloud SQL in production,
the ``pgvector/pgvector:pg16`` image in CI and local verification). A ``postgresql://``
or ``postgres://`` URL is served with the psycopg 3 driver; any other SQLAlchemy URL
passes through unchanged.
"""

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url

POSTGRES_SCHEMES = frozenset({"postgresql", "postgres"})


def create_database_engine(url: str) -> Engine:
    """An engine for the given SQLAlchemy database URL, psycopg 3 for Postgres schemes."""
    parsed = make_url(url.strip())
    if parsed.drivername in POSTGRES_SCHEMES:
        parsed = parsed.set(drivername="postgresql+psycopg")
    return create_engine(parsed.render_as_string(hide_password=False))

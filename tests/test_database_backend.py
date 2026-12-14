"""Ticket 36: the backend selection itself. The engine fixture must serve exactly the
dialect the environment names — the CI ``postgres`` job fails here if it silently ran
SQLite — and the composition root must honour ``NDIS_DATABASE_URL`` over the SQLite file."""

from pathlib import Path

import pytest

from ndis.adapters.database import create_database_engine
from ndis.api.dependencies import engine_for, engine_for_url
from ndis.config import database_url

EXPECTED_DIALECT = {"sqlite": "sqlite", "postgres": "postgresql"}


def test_the_engine_fixture_serves_the_selected_backend(db_backend: str, engine) -> None:
    assert engine.dialect.name == EXPECTED_DIALECT[db_backend]


def test_the_composition_root_wires_the_selected_backend(
    db_backend: str, database_env, db_path: Path
) -> None:
    assert engine_for(db_path.resolve()).dialect.name == EXPECTED_DIALECT[db_backend]


def test_the_url_engine_is_shared_across_paths(database_env, db_path: Path) -> None:
    """The ``NDIS_DATABASE_URL`` branch of the composition root: one cached engine per
    URL, shared by every per-path cache entry (dead code on the SQLite backend)."""
    url = database_url()
    if not url:
        pytest.skip("engine_for_url serves the NDIS_DATABASE_URL branch")
    assert engine_for_url(url) is engine_for(db_path)
    assert engine_for_url(url) is engine_for(db_path.parent / "elsewhere.db")


def test_database_url_config(monkeypatch) -> None:
    monkeypatch.delenv("NDIS_DATABASE_URL", raising=False)
    assert database_url() == ""
    monkeypatch.setenv("NDIS_DATABASE_URL", "  postgresql://u:p@h:5432/db  ")
    assert database_url() == "postgresql://u:p@h:5432/db"


def test_create_database_engine_rewrites_postgres_schemes() -> None:
    for scheme in ("postgresql", "postgres"):
        engine = create_database_engine(f"{scheme}://u:p@localhost:5432/db")
        assert engine.dialect.name == "postgresql"
        assert engine.dialect.driver == "psycopg"
        engine.dispose()
    passthrough = create_database_engine("sqlite://")
    assert passthrough.dialect.name == "sqlite"
    passthrough.dispose()

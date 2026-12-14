# 36 — Dialect-neutral repositories and a Postgres test backend

Ticket: issue #88 (Postgres migration epic). Goal: the suite runs green on both SQLite
and Postgres so every later ticket is verified on the target dialect.

## What changed

- **Repositories were already dialect-neutral.** `adapters/sqlite_repository.py` is pure
  SQLAlchemy 2 over one shared `Base` metadata — no PRAGMAs, no json1, no raw SQL — so the
  sweep found almost nothing in `src/`. The SQLite-only constructs were in *tests*:
  `typeof(national)` (a SQLite function) became a column-type assertion via
  `sqlalchemy.inspect(...).get_columns`, and `PRAGMA table_info(page_meta)` became
  `inspect(engine).get_columns("page_meta")`. Raw `text()` selects of plain columns were
  already portable; only a raw `DATE` column read needed `str(row[...])` normalisation
  (ISO text on SQLite, a `date` object on Postgres).
- **`config.database_url()`** reads `NDIS_DATABASE_URL` (empty default → the SQLite paths
  are untouched, so the running app and the Fly scaffold are unaffected).
  `adapters/database.py::create_database_engine` rewrites `postgresql://`/`postgres://`
  schemes to `postgresql+psycopg` (SQLAlchemy's default `postgresql://` dialect is
  psycopg2, which we do not ship). The composition root (`api/dependencies.py`) keeps its
  per-path caches; when a URL is set, every path resolves to the one cached URL engine,
  so test/app identity assertions hold unchanged.
- **Test backend selection.** `tests/conftest.py` gained `db_backend` (session-scoped,
  from `NDIS_TEST_DB_BACKEND`, default `sqlite`), `engine` (function-scoped: a fresh
  SQLite file as before, or the shared `ndis_test` Postgres database whose tables are
  dropped and recreated per test), and `database_env` (engine + the composition-root env:
  `NDIS_DB_PATH` for SQLite, `NDIS_DATABASE_URL` for Postgres, with the path always set so
  per-path cache keys match). `tests/test_database_backend.py` pins the fixture to the
  selected dialect — the CI `postgres` job fails there if it silently ran SQLite.
- **CI `postgres` job** (required for merge): the gate chain against a
  `pgvector/pgvector:pg16` service, `NDIS_TEST_DB_BACKEND=postgres`. Tests that are about
  SQLite files by design (the Maps export input, the sqlite-vec rule store → ticket 37,
  the private caches, the scripts' `--db` files) run unchanged in both jobs — they pin
  SQLite on purpose and have their own migration tickets.
- **Dependency:** `psycopg[binary]>=3.2,<4` (runtime — `NDIS_DATABASE_URL` is a served
  configuration). Justification: the only Postgres driver SQLAlchemy 2's dialect story
  supports without a C-toolchain (binary wheel), and the one the epic's later tickets
  (Cloud SQL, pgvector) build on.

## Gotchas found the hard way

- **SQLAlchemy 2.0 commit-as-you-go:** `metadata.drop_all(connection)` inside
  `with engine.connect():` rolls back unless you call `connection.commit()`. The first
  postgres run silently kept the previous test's rows — the drop was never committed
  while the repositories' own `create_all` calls kept recreating tables, so everything
  looked fine until an assertion saw another test's data.
- **Collation drift is the real dialect risk.** Ordering by `business_name` under
  SQLite's BINARY (byte-wise) collation differs from a typical `en_US` Postgres cluster
  for mixed-case names. The per-test database is created with
  `TEMPLATE template0 LC_COLLATE 'C' LC_CTYPE 'C'` so Postgres orders byte-wise exactly
  like SQLite — preserving today's served ordering byte-for-byte. A friendlier collation
  would be a deliberate, later change (and would need golden-case re-verification).
- **A session-scoped fixture yielding `None`** keeps the postgres admin fixture lazy on
  the SQLite backend (no connection attempted).
- `position` is legal as an unquoted column name in Postgres (reserved-as-function
  category), and executemany-sized batched inserts pose no parameter-limit problems.

## Measured

- Full default gate on sqlite: 971 passed / 2 skipped (~72 s); on postgres:
  972 passed / 1 skipped (~67 s) — the postgres run costs nothing extra because the
  per-test `drop_all`/`create_all` is cheap and the suite was already fast.
- The sqlite and postgres runs differ by one test: `test_the_url_engine_is_shared_across_paths`
  exercises the URL branch only where it exists (skips on SQLite).

## Not done here (owned by later tickets)

- 37 moves the rule index from sqlite-vec to pgvector; 38 the chat checkpointer;
  39 the ingestion scripts; 40 flips the default dialect.
- The `sqlite_repository` module keeps its historical name; a rename belongs with 39/40
  when a Postgres store module appears, to avoid two renames.

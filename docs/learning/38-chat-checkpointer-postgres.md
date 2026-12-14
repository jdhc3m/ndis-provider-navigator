# 38 — Chat memory checkpointer on Postgres

Ticket: issue #90 (Postgres migration epic). Goal: conversation memory becomes durable
when the app is served from Postgres — threads survive restarts, the one thing the
ticket 16 `InMemorySaver` could never do — with the in-memory saver staying the
tests/dev default. Supersedes ticket 20 (#59, closed as superseded: Cloud SQL Postgres
instead of Supabase, same intent).

## What changed

- **`adapters/pg_chat_checkpointer.py`** — `pg_chat_checkpointer(url)`: the official
  `langgraph-checkpoint-postgres` `PostgresSaver` over one dedicated psycopg
  connection, plus `close_chat_checkpointer(saver)` for tests/shutdown.
- **Choice: the official package, not a hand-written adapter over SQLAlchemy.** The
  checkpoint wire format (interrupt payloads, pending writes, version chains, the
  migration story in `checkpoint_migrations`) is exactly what a reimplementation gets
  subtly wrong on its own, and the package rides on `langgraph-checkpoint`, already
  installed with LangGraph 1.2. The connection side stays repo-owned: one dedicated
  psycopg connection built in the shape the package's own `from_conn_string` uses
  (`autocommit=True`, `prepare_threshold=0`, `dict_row`). New dependencies:
  `langgraph-checkpoint-postgres` (its own transitive adds: `psycopg-pool`,
  `meteorjson`).
- **Thread safety without a pool.** `GET /chat/{thread_id}` reads are lock-free by
  design, so a single connection must tolerate concurrent readers. The sync
  `PostgresSaver` holds every operation behind its own `threading.Lock`
  (`_cursor()`), so operations never interleave on the connection — pinned by
  `test_reads_during_a_turn_are_safe_on_the_one_connection` (4 readers × 25
  `get_tuple` calls racing a live turn). The same single-connection reasoning ticket
  13b applied to the sqlite-vec rule store, now guaranteed by the package itself.
- **Selection is config, not code** (`api/dependencies.py`): `chat_checkpointer()`
  returns the Postgres checkpointer when `NDIS_DATABASE_URL` is set — the same
  database the repositories serve from, no new env knob — and the process-cached
  `InMemorySaver` otherwise, unchanged. Both are lru-cached per URL as the other
  adapters are. `GET /meta` reports `chat_memory: "postgres"` when the served
  database is configured, `"in_memory"` on the default; the front end reads the value
  from `/meta` and displays nothing of its own, so no web change.
- **Type hints widened, endpoints untouched**: the `InMemorySaver` annotations on the
  chat endpoints and the stream worker became `BaseCheckpointSaver`; `POST /chat`,
  `/chat/{thread_id}/resume`, both stream endpoints and `GET /chat/{thread_id}` are
  byte-identical in behaviour. The JSON-plain checkpointed-state rule (ticket 16) is
  unchanged — page text still never enters a checkpoint, now proven against the
  durable saver too.

## Tests

- `tests/test_pg_chat_checkpointer.py` (postgres backend only — the in-memory default
  keeps its restart-loss limit by design, so restart survival means nothing on
  sqlite):
  - **Restart survival, the AC**: two stored turns come back through a saver rebuilt
    over the same database, and a follow-up completes on the rebuilt graph; a turn
    paused on the ambiguous-suburb question keeps its interrupt state and pre-parsed
    intent across the rebuild, and the resume completes with no model call — the
    pending writes and the pinned choice all come from the database.
  - The API level runs the endpoints on the real wiring: `POST /chat` → the cached
    saver discarded and its connection closed → `GET /chat/{thread_id}` restored → a
    follow-up answered.
  - The page-text marker scan against the Postgres saver (shape rule unchanged).
  - `setup()` twice without error (upstream migrations are versioned and idempotent).
- `test_tables_and_indexes_exist` subtracts the four upstream tables
  (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations`)
  on the postgres backend, as the rule-index tables already were; `test_meta`
  gains the `postgres` branch; the stub-checker forced an explicit selection test for
  the in-memory default (identity of the cached singleton).

## Measured

- SQLite default run: 1006 passed / 18 skipped (the 6 new tests skip).
- Postgres backend: 1034 passed / 1 skipped — including the 6 new ones.
- No web change, no OpenAPI schema drift (`chat_memory` stays a plain string).

## Follow-ups (not ticketed)

- The saver's single connection has no reconnect: a database restart mid-process
  surfaces as a failed chat request until the next process start (same class as the
  ticket 37 `pool_pre_ping` follow-up on the rule store).
- Threads are never deleted (`delete_thread` exists upstream, unused) — the 50-turn
  cap bounds each thread, not the table.

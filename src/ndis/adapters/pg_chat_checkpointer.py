"""Durable chat memory: the official LangGraph Postgres checkpointer (ticket 38).

The storage side is the official ``langgraph-checkpoint-postgres`` package, chosen over
a hand-written adapter on this repo's SQLAlchemy stack: the checkpoint wire format
(interrupt payloads, pending writes, version chains) and the migration story are exactly
the parts a reimplementation would get subtly wrong on its own, and the package rides on
``langgraph-checkpoint``, already installed with LangGraph. The connection side stays
repo-owned: one dedicated psycopg connection per process, built from the configured
database URL in the shape the package's own ``from_conn_string`` uses (autocommit, no
prepared statements, dict rows). Every saver operation runs behind the saver's own
``threading.Lock``, so the lock-free ``GET /chat/{thread_id}`` reads are safe next to a
turn writing on another thread — the same single-connection reasoning ticket 13b applied
to the sqlite-vec rule store, now guaranteed by the package itself.

The checkpointer is selected in the composition root: ``NDIS_DATABASE_URL`` serves the
chat threads from Postgres (threads survive restarts, ``GET /meta`` reports
``chat_memory: "postgres"``); the empty default keeps the in-memory saver, whose
restart-loss limit is by design. The JSON-plain checkpointed-state rule (ticket 16) is
unchanged — no page text enters a checkpoint, so nothing else about the stored state
depends on which saver holds it.
"""

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import Connection
from psycopg.rows import dict_row


def pg_chat_checkpointer(url: str) -> PostgresSaver:
    """A ready-to-use Postgres checkpointer over one dedicated connection to the given
    database URL, with its tables and migrations in place (``setup()`` is idempotent and
    versioned upstream)."""
    connection = Connection.connect(url, autocommit=True, prepare_threshold=0, row_factory=dict_row)
    saver = PostgresSaver(connection)
    saver.setup()
    return saver


def close_chat_checkpointer(saver: PostgresSaver) -> None:
    """Close the saver's dedicated connection (tests and shutdown)."""
    saver.conn.close()

"""Create the research findings schema in the chat database.

Usage: ``uv run python scripts/setup_chat_db.py``. Reads ``CHAT_DATABASE_URL`` from the
environment (``~/.config/ndis/.env``); the empty default is an error, since there is
nothing to set up. Creates the ``ndis_chat`` schema, the ``research_findings`` table and
its row-level-security policy (all idempotent), so the research graph can serve findings
from Postgres.
"""

import logging
import sys

from sqlalchemy import text

from ndis.adapters.database import create_database_engine
from ndis.adapters.research_findings import SCHEMA, TABLE, ensure_research_schema
from ndis.config import chat_database_url

logger = logging.getLogger("setup_chat_db")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    url = chat_database_url()
    if not url:
        logger.error("CHAT_DATABASE_URL is not set; nothing to set up")
        return 1
    engine = create_database_engine(url)
    try:
        ensure_research_schema(engine)
        with engine.connect() as connection:
            policy = connection.execute(
                text("SELECT 1 FROM pg_policies WHERE schemaname = :schema AND tablename = :table"),
                {"schema": SCHEMA, "table": TABLE},
            ).first()
    finally:
        engine.dispose()
    logger.info(
        "schema %s and table %s are ready; RLS policy present: %s", SCHEMA, TABLE, bool(policy)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

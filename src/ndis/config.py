"""Environment-driven settings for the model-backed adapters.

This module is the only place allowed to talk about vendors and models, and even here the
values come from the environment (``~/.config/ndis/.env`` sourced before the run): no
default points at any provider. The front end later reads model names from ``GET /meta``,
never from code.
"""

import os
from pathlib import Path

# Published paid-tier list prices per 1M tokens, USD (input, output), keyed by the model
# id string the environment names. Prices are public knowledge from the vendor's pricing
# pages (checked 2026-11-09, standard tier); the deprecation pages state which rates a
# routed model is billed at. A model the table lacks is priced nowhere rather than at a
# guess: the cost report marks it unpriced.
MODEL_PRICES_PER_1M: dict[str, tuple[float, float]] = {
    # Deprecated; the vendor's deprecation page states requests route to the newer
    # generation's endpoint and are billed at its rates.
    "gemini-3.5-flash": (0.75, 3.75),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-embedding-001": (0.15, 0.0),
}


def token_price(model: str) -> tuple[float, float] | None:
    """(USD per 1M input tokens, USD per 1M output tokens) for a model id, or ``None``
    when no price is published for it here."""
    return MODEL_PRICES_PER_1M.get(model.strip())


def llm_base_url() -> str:
    """Root of an OpenAI-compatible chat endpoint, e.g. ``https://host/v1/``."""
    return os.environ.get("LLM_BASE_URL", "").strip()


def llm_model() -> str:
    """The generation model id the endpoint should use."""
    return os.environ.get("LLM_MODEL", "").strip()


def llm_api_key() -> str:
    """The personal API key for the endpoint."""
    return os.environ.get("LLM_API_KEY", "").strip()


def llm_configured() -> bool:
    """True when base URL, model and key are all set."""
    return all((llm_base_url(), llm_model(), llm_api_key()))


def embed_model() -> str:
    """The embedding model id the endpoint should use."""
    return os.environ.get("EMBED_MODEL", "").strip()


def embed_configured() -> bool:
    """True when base URL, embedding model and key are all set."""
    return all((llm_base_url(), embed_model(), llm_api_key()))


# The refusal threshold for rule questions: a best-chunk cosine similarity below this
# refuses before any model call. Measured on the golden set in reports/retrieval.md:
# the ten on-topic questions score 0.71-0.88 top-1 similarity, off-topic questions
# 0.50-0.62, so 0.65 separates them with the judge as the second gate behind it.
DEFAULT_SIMILARITY_THRESHOLD = 0.65


def rule_similarity_threshold() -> float:
    """The minimum top-chunk cosine similarity for a rule answer (configurable)."""
    raw = os.environ.get("RULE_SIMILARITY_THRESHOLD", "").strip()
    if not raw:
        return DEFAULT_SIMILARITY_THRESHOLD
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_SIMILARITY_THRESHOLD


def rule_chunk_strategy() -> str:
    """The chunking strategy the served index answers from (``fixed`` or ``heading``)."""
    return os.environ.get("RULE_CHUNK_STRATEGY", "").strip() or "heading"


def rule_index_path() -> Path:
    """The sqlite-vec index file the API reads (the local/dev default)."""
    return Path(os.environ.get("RULE_INDEX_PATH", "").strip() or "data/rule_index.db")


def server_mode() -> bool:
    """True when the process is a server deployment (``NDIS_SERVER`` truthy): a
    server reads Postgres only, so startup refuses to run without
    ``NDIS_DATABASE_URL``. Unset — the default — keeps the local/dev SQLite paths."""
    return os.environ.get("NDIS_SERVER", "").strip().lower() in {"1", "true", "yes"}


def rule_index_database_url() -> str:
    """Postgres URL serving the rule index and the query-time embedding cache:
    ``NDIS_RULE_INDEX_URL`` when set, otherwise — on a server deployment, per the
    2026-12-14 cutover — the served database (``NDIS_DATABASE_URL``), so one fly
    secret drives every database role. Empty otherwise keeps the sqlite-vec file
    from :func:`rule_index_path` and the private SQLite embedding cache (the
    documented local/dev fallback; a ``postgresql://`` URL serves them from
    pgvector in that database)."""
    explicit = os.environ.get("NDIS_RULE_INDEX_URL", "").strip()
    if explicit:
        return explicit
    return database_url() if server_mode() else ""


def rule_top_k() -> int:
    """How many chunks are retrieved per rule question."""
    raw = os.environ.get("RULE_TOP_K", "").strip()
    if not raw:
        return 6
    try:
        return max(1, int(raw))
    except ValueError:
        return 6


def database_url() -> str:
    """SQLAlchemy URL of the served database (``NDIS_DATABASE_URL``). Empty — the
    default — keeps the SQLite paths (``NDIS_DB_PATH``, default ``data/ndis.db``); a
    ``postgresql://`` URL serves the repositories from Postgres instead."""
    return os.environ.get("NDIS_DATABASE_URL", "").strip()


def chat_database_url() -> str:
    """URL of the chat database holding the research findings cache
    (``CHAT_DATABASE_URL``). Empty — the default — keeps the no-op cache, so every
    research run does the work; a ``postgresql://`` URL serves the ``ndis_chat`` schema."""
    return os.environ.get("CHAT_DATABASE_URL", "").strip()


def research_ttl_days() -> int:
    """How many days a cached research finding is served before a new run
    (``RESEARCH_TTL_DAYS``, default 30)."""
    raw = os.environ.get("RESEARCH_TTL_DAYS", "").strip()
    if not raw:
        return 30
    try:
        return max(0, int(raw))
    except ValueError:
        return 30


def abn_lookup_guid() -> str:
    """The ABN Lookup web-service GUID (``ABN_LOOKUP_GUID``). Empty — the default — keeps
    the business-register source out of every research run without an HTTP request. The
    value is read here only and never logged, raised or written to a dossier."""
    return os.environ.get("ABN_LOOKUP_GUID", "").strip()


def abn_lookup_configured() -> bool:
    """True when an ABN Lookup web-service GUID is configured."""
    return bool(abn_lookup_guid())


def snowflake_account() -> str:
    """The Snowflake account identifier, e.g. ``abcd1234.ap-southeast-2``."""
    return os.environ.get("SNOWFLAKE_ACCOUNT", "").strip()


def snowflake_user() -> str:
    """The key-pair service user on the account."""
    return os.environ.get("SNOWFLAKE_USER", "").strip()


def snowflake_private_key_path() -> str:
    """Path to the unencrypted PEM private key for the service user."""
    return os.environ.get("SNOWFLAKE_PRIVATE_KEY", "").strip()


def snowflake_role() -> str:
    """The role the service session assumes."""
    return os.environ.get("SNOWFLAKE_ROLE", "").strip()


def snowflake_warehouse() -> str:
    """The warehouse load/index queries run on."""
    return os.environ.get("SNOWFLAKE_WAREHOUSE", "").strip()


def snowflake_database() -> str:
    """The database holding the rule chunks table and search service."""
    return os.environ.get("SNOWFLAKE_DATABASE", "").strip()


def snowflake_schema() -> str:
    """The schema inside ``snowflake_database()``."""
    return os.environ.get("SNOWFLAKE_SCHEMA", "").strip()


def snowflake_search_service() -> str:
    """The Cortex Search service name the comparison queries."""
    return os.environ.get("SNOWFLAKE_SEARCH_SERVICE", "").strip()


def snowflake_configured() -> bool:
    """True when account, user, key, role and warehouse are all set."""
    return all(
        (
            snowflake_account(),
            snowflake_user(),
            snowflake_private_key_path(),
            snowflake_role(),
            snowflake_warehouse(),
        )
    )


# The research design the API serves: ``fixed`` (code decides every step, the default) or
# ``agent`` (the model picks the next tool). An unknown value falls back to ``fixed`` so a
# typo never silently switches a deployment to the agent.
RESEARCH_MODES = ("fixed", "agent")
DEFAULT_RESEARCH_MODE = "fixed"


def research_mode() -> str:
    """The served research design (``RESEARCH_MODE``, default ``fixed``)."""
    value = os.environ.get("RESEARCH_MODE", "").strip().lower()
    return value if value in RESEARCH_MODES else DEFAULT_RESEARCH_MODE


def max_agent_steps() -> int:
    """The agent's model-turn ceiling (``MAX_AGENT_STEPS``, default 8)."""
    raw = os.environ.get("MAX_AGENT_STEPS", "").strip()
    if not raw:
        return 8
    try:
        return max(1, int(raw))
    except ValueError:
        return 8

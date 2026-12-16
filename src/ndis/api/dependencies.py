"""Composition root: environment-driven wiring of adapters into use cases."""

import os
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, HTTPException
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.state import CompiledStateGraph
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from ndis.adapters.abn_lookup import AbnLookupRegistry
from ndis.adapters.ask_evidence import ExtractionEvidenceSource
from ndis.adapters.cached_embedding import CachedEmbeddingClient
from ndis.adapters.database import create_database_engine
from ndis.adapters.embedding_cache import EmbeddingCache
from ndis.adapters.graphs.chat_graph import build_chat_graph
from ndis.adapters.graphs.research_graph import build_research_graph_for
from ndis.adapters.llm_client import OpenAICompatibleClient
from ndis.adapters.pg_chat_checkpointer import pg_chat_checkpointer
from ndis.adapters.pgvector_embedding_cache import PgvectorEmbeddingCache
from ndis.adapters.pgvector_rule_store import PgvectorRuleStore
from ndis.adapters.research_findings import NoOpFindingCache, PgFindingCache
from ndis.adapters.research_pages import FileResearchPageStore
from ndis.adapters.rule_vector_store import SqliteVecRuleStore
from ndis.adapters.sqlite_repository import (
    SqlAlchemyOutletReader,
    SqlAlchemyPostcodeCentroids,
    SqlAlchemyProviderRepository,
    SqlAlchemySupportItemRepository,
    create_sqlite_engine,
)
from ndis.adapters.tracing import traced, traced_tool
from ndis.adapters.web_pages import HttpxPageFetcher, TrafilaturaExtractor
from ndis.api.schemas import AskOut, DossierOut
from ndis.application.ask import (
    Ask,
    AskDeps,
    ClaimEvidenceSource,
    CombinedAnswer,
    MissingIndexRuleAnswerer,
    RuleAnswerer,
)
from ndis.application.catalogue import GetPriceLimit, SearchSupportItems, SupportItemRepository
from ndis.application.chat import ChatDeps
from ndis.application.extraction import TokenBudget
from ndis.application.pricing import AskRule, EmbeddingClient, RuleVectorStore
from ndis.application.providers import (
    ListProviders,
    LocalityResolver,
    PostcodeCentroids,
    ProviderRepository,
)
from ndis.application.research import FindingCache, OutletReader, ResearchDeps
from ndis.config import (
    abn_lookup_configured,
    abn_lookup_guid,
    chat_database_url,
    database_url,
    embed_model,
    llm_api_key,
    llm_base_url,
    llm_model,
    max_agent_steps,
    research_mode,
    research_ttl_days,
    rule_chunk_strategy,
    rule_index_database_url,
    rule_index_path,
    rule_similarity_threshold,
    rule_top_k,
    token_price,
)
from ndis.domain.research import Dossier

REPO_ROOT = Path(__file__).resolve().parents[3]
DB_PATH_ENV = "NDIS_DB_PATH"
DEFAULT_DB_PATH = Path("data/ndis.db")
# When set, the repositories are served from this SQLAlchemy URL (Postgres in the
# migration epic) and NDIS_DB_PATH is ignored for the engine.
DATABASE_URL_ENV = "NDIS_DATABASE_URL"
# Set (truthy) on a server deployment: Postgres only, enforced at startup (ticket 40).
SERVER_ENV = "NDIS_SERVER"
REGISTER_CSV_ENV = "REGISTER_CSV_PATH"
# Relative to the database file's directory: the register download lives in
# ``data/public/`` next to ``data/ndis.db`` wherever ``NDIS_DB_PATH`` points.
REGISTER_CSV_RELATIVE = Path("public/register.csv")
WEB_DIST_ENV = "WEB_DIST_DIR"
DEFAULT_WEB_DIST = REPO_ROOT / "web" / "dist"
CORS_ORIGINS_ENV = "CORS_ORIGINS"
# The Vite dev server's origins; the built page is same-origin and needs no CORS.
DEFAULT_CORS_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")
RULE_INDEX_PATH_ENV = "RULE_INDEX_PATH"
RULE_INDEX_URL_ENV = "NDIS_RULE_INDEX_URL"
# Token budget for one question: one embedding call plus one judge call over a handful
# of 600-token chunks never comes near this.
QUESTION_BUDGET = 200_000
EMBEDDING_CACHE_ENV = "EMBEDDING_CACHE_PATH"
DEFAULT_EMBEDDING_CACHE = Path("data/private/embedding_cache.db")
EXTRACTION_DIR_ENV = "EXTRACTION_DIR"
DEFAULT_EXTRACTION_DIR = Path("data/private/extraction")
PAGES_DIR_ENV = "PAGES_DIR"
DEFAULT_PAGES_DIR = Path("data/private/pages")


def database_path() -> Path:
    """SQLite file from ``NDIS_DB_PATH``, defaulting to ``data/ndis.db``. Unused for the
    engine while ``NDIS_DATABASE_URL`` is set, but it still keys the repository caches
    and defaults the register CSV's location."""
    return Path(os.environ.get(DB_PATH_ENV) or DEFAULT_DB_PATH)


def register_csv_path() -> Path:
    """The register download from ``REGISTER_CSV_PATH``, defaulting to
    ``public/register.csv`` beside the database file (``data/public/register.csv`` for
    the default database path)."""
    return Path(os.environ.get(REGISTER_CSV_ENV) or database_path().parent / REGISTER_CSV_RELATIVE)


def register_snapshot_date() -> date | None:
    """The day the register snapshot was downloaded: the modification date of the register
    CSV (in the server's local time, the time the download happened in), or ``None`` when
    the file is absent. The database file is deliberately not a fallback: SQLite rewrites
    its mtime on every write, so after later ingestion steps it only says when the
    database was last touched, not when the register was taken."""
    path = register_csv_path()
    if not path.is_file():
        return None
    return datetime.fromtimestamp(path.stat().st_mtime).astimezone().date()


def cors_origins() -> tuple[str, ...]:
    """Browser origins allowed to call the API: the comma-separated ``CORS_ORIGINS``
    (for a dev server on another port), defaulting to the Vite dev server's."""
    raw = os.environ.get(CORS_ORIGINS_ENV)
    if not raw:
        return DEFAULT_CORS_ORIGINS
    return tuple(origin.strip() for origin in raw.split(",") if origin.strip())


def web_dist_dir() -> Path:
    """The built front end from ``WEB_DIST_DIR``, defaulting to ``web/dist`` under the
    repository root (resolved from this file, never from the working directory)."""
    return Path(os.environ.get(WEB_DIST_ENV) or DEFAULT_WEB_DIST)


@lru_cache(maxsize=8)
def engine_for(path: Path) -> Engine:
    """One engine per database for the life of the process, shared by all repositories.
    ``NDIS_DATABASE_URL`` overrides the SQLite file: every path then resolves to the
    one cached URL engine, so all repositories land on the configured Postgres
    database. The path still keys the caches (and names the register CSV's default
    location), so tests and the app agree on identity."""
    url = database_url()
    if url:
        return engine_for_url(url)
    return create_sqlite_engine(path)


@lru_cache(maxsize=8)
def engine_for_url(url: str) -> Engine:
    """One engine per configured database URL (psycopg 3 for Postgres schemes)."""
    return create_database_engine(url)


@lru_cache(maxsize=8)
def provider_repository_for(path: Path) -> SqlAlchemyProviderRepository:
    return SqlAlchemyProviderRepository(engine_for(path))


@lru_cache(maxsize=8)
def support_item_repository_for(path: Path) -> SqlAlchemySupportItemRepository:
    return SqlAlchemySupportItemRepository(engine_for(path))


@lru_cache(maxsize=8)
def postcode_centroids_for(path: Path) -> SqlAlchemyPostcodeCentroids:
    return SqlAlchemyPostcodeCentroids(engine_for(path))


def provider_repository() -> ProviderRepository:
    return provider_repository_for(database_path().resolve())


def postcode_centroids() -> PostcodeCentroids:
    return postcode_centroids_for(database_path().resolve())


def support_item_repository() -> SupportItemRepository:
    return support_item_repository_for(database_path().resolve())


def list_providers_use_case(
    repository: Annotated[ProviderRepository, Depends(provider_repository)],
    centroids: Annotated[PostcodeCentroids, Depends(postcode_centroids)],
) -> ListProviders:
    return ListProviders(repository, centroids)


def locality_resolver() -> LocalityResolver:
    """The suburb resolver over the loaded gazetteer (same database as the register)."""
    return LocalityResolver(postcode_centroids_for(database_path().resolve()))


def get_price_limit_use_case(
    repository: Annotated[SupportItemRepository, Depends(support_item_repository)],
) -> GetPriceLimit:
    return GetPriceLimit(repository)


def search_support_items_use_case(
    repository: Annotated[SupportItemRepository, Depends(support_item_repository)],
) -> SearchSupportItems:
    """The service-phrase search over the same loaded catalogue; pure code, no model."""
    return SearchSupportItems(repository)


# --- Pricing rules RAG ----------------------------------------------------------------------


def rule_index_database_path() -> Path:
    """The sqlite-vec index file from ``RULE_INDEX_PATH``, defaulting to
    ``data/rule_index.db``. Only meaningful while no rule-index Postgres URL is
    configured (see :func:`rule_index_on_postgres`)."""
    return Path(os.environ.get(RULE_INDEX_PATH_ENV) or rule_index_path())


@lru_cache(maxsize=8)
def rule_store_for(path: Path) -> SqliteVecRuleStore:
    return SqliteVecRuleStore(path)


@lru_cache(maxsize=2)
def pgvector_rule_store_for(url: str) -> PgvectorRuleStore:
    return PgvectorRuleStore(url)


def rule_index_on_postgres() -> str:
    """The configured rule-index Postgres URL — ``NDIS_RULE_INDEX_URL``, or the served
    database on a server deployment (ticket 40 cutover) — or the empty string (the
    sqlite-vec default)."""
    return rule_index_database_url()


def rule_store() -> RuleVectorStore:
    """The configured rule index: pgvector when a rule-index Postgres URL is configured
    (``NDIS_RULE_INDEX_URL``, or the served database on a server deployment — 503 while
    its table holds no chunks), the sqlite-vec file otherwise (503 while the file is
    missing)."""
    url = rule_index_on_postgres()
    if url:
        store = pgvector_rule_store_for(url)
        if store.is_empty():
            raise HTTPException(
                status_code=503,
                detail="rule index not built yet; run scripts/build_rule_index.py",
            )
        return store
    path = rule_index_database_path()
    if not path.exists():
        raise HTTPException(
            status_code=503,
            detail="rule index not built yet; run scripts/build_rule_index.py",
        )
    return rule_store_for(path)


@lru_cache(maxsize=8)
def embedding_cache_for(path: Path) -> EmbeddingCache:
    return EmbeddingCache(path)


@lru_cache(maxsize=2)
def pgvector_embedding_cache_for(url: str) -> PgvectorEmbeddingCache:
    return PgvectorEmbeddingCache(url)


def rule_embedding_cache() -> EmbeddingCache | PgvectorEmbeddingCache:
    """The query-time embedding cache: a content-hash table in the rule index's
    Postgres database when a rule-index Postgres URL is configured (see
    :func:`rule_index_on_postgres`), the private SQLite file otherwise. The
    build-time cache stays SQLite either way (documented split)."""
    url = rule_index_on_postgres()
    if url:
        return pgvector_embedding_cache_for(url)
    return embedding_cache_for(Path(os.environ.get(EMBEDDING_CACHE_ENV) or DEFAULT_EMBEDDING_CACHE))


def question_embedding_client() -> EmbeddingClient:
    """The bounded embedding client for one question's own embedding call."""
    if not embed_model():
        raise HTTPException(status_code=503, detail="embedding model not configured")
    return OpenAICompatibleClient(
        base_url=llm_base_url(),
        api_key=llm_api_key(),
        model=llm_model(),
        embed_model=embed_model(),
        budget=TokenBudget(QUESTION_BUDGET),
    )


def question_llm_client() -> OpenAICompatibleClient:
    """The bounded completion client for one question's judge call."""
    if not llm_model():
        raise HTTPException(status_code=503, detail="LLM not configured")
    return OpenAICompatibleClient(
        base_url=llm_base_url(),
        api_key=llm_api_key(),
        model=llm_model(),
        budget=TokenBudget(QUESTION_BUDGET),
    )


def ask_rule_use_case(
    store: Annotated[RuleVectorStore, Depends(rule_store)],
) -> AskRule:
    """One use case per question; the embedding cache is shared, the LLM clients and
    their token budgets are fresh per request."""
    return rule_answerer_for(store)


# --- Combined answers (POST /ask) ------------------------------------------------------------


def extraction_dir() -> Path:
    """The private extraction-cache directory from ``EXTRACTION_DIR``."""
    return Path(os.environ.get(EXTRACTION_DIR_ENV) or DEFAULT_EXTRACTION_DIR)


def pages_dir() -> Path:
    """The private pages directory from ``PAGES_DIR``."""
    return Path(os.environ.get(PAGES_DIR_ENV) or DEFAULT_PAGES_DIR)


def claim_evidence_source() -> ClaimEvidenceSource:
    """Evidence over the extraction cache and stored pages of the main database."""
    return ExtractionEvidenceSource(
        engine_for(database_path().resolve()), extraction_dir(), pages_dir()
    )


def rule_answerer_for(store: RuleVectorStore | None) -> RuleAnswerer:
    """The ticket 06 pipeline over the given store, or a refusing stand-in when the
    index is missing (a combined answer degrades, it does not fail)."""
    if store is None:
        return MissingIndexRuleAnswerer()
    embedder: EmbeddingClient = traced(
        CachedEmbeddingClient(question_embedding_client(), rule_embedding_cache(), embed_model()),
        "rule_embedding",
    )
    return AskRule(
        embedder,
        store,
        traced(question_llm_client(), "rule_judge"),
        strategy=rule_chunk_strategy(),
        threshold=rule_similarity_threshold(),
        top_k=rule_top_k(),
    )


def ask_use_case(
    providers: Annotated[ListProviders, Depends(list_providers_use_case)],
    catalogue: Annotated[GetPriceLimit, Depends(get_price_limit_use_case)],
    evidence: Annotated[ClaimEvidenceSource, Depends(claim_evidence_source)],
    localities: Annotated[LocalityResolver, Depends(locality_resolver)],
    service_search: Annotated[SearchSupportItems, Depends(search_support_items_use_case)],
) -> Ask:
    """One use case per question; the intent-parse client and its token budget are
    fresh per request, the rule answerer degrades to refusals without an index."""
    return Ask(
        traced(question_llm_client(), "intent_parse"),
        providers,
        catalogue,
        rule_answerer_for(rule_store_maybe()),
        evidence,
        locality_resolver=localities,
        service_search=service_search,
        token_prices=token_price(llm_model()),
    )


def rule_store_maybe() -> RuleVectorStore | None:
    """The rule index when built and reachable, else ``None`` — unlike ``rule_store``,
    this never raises, because a /ask question that needs no rules must still be
    answerable. On the Postgres backend an unreachable database or a missing pgvector
    extension counts as "not built" (the same degrade-to-refusal the missing file gets)."""
    url = rule_index_on_postgres()
    if url:
        try:
            store = pgvector_rule_store_for(url)
        except SQLAlchemyError:
            return None
        try:
            return None if store.is_empty() else store
        except SQLAlchemyError:
            return None
    path = rule_index_database_path()
    return rule_store_for(path) if path.exists() else None


# --- Conversation memory (POST /chat, ticket 16) ---------------------------------------------


@lru_cache(maxsize=1)
def in_memory_checkpointer() -> InMemorySaver:
    """One in-memory checkpointer for the life of the process, shared by every request
    and every thread: the thread id in the request config is the only key into it. The
    server's RAM is the whole storage — restarting the process loses every conversation.
    This is the tests/dev default (ticket 38); the served database replaces it."""
    return InMemorySaver()


@lru_cache(maxsize=2)
def pg_chat_checkpointer_for(url: str) -> BaseCheckpointSaver:
    """One Postgres checkpointer per configured database URL for the life of the
    process: threads survive restarts, keyed by the thread id alone."""
    return pg_chat_checkpointer(url)


def chat_checkpointer() -> BaseCheckpointSaver:
    """The configured chat memory (ticket 38): the durable Postgres checkpointer when
    ``NDIS_DATABASE_URL`` is set — the same database the repositories serve from — and
    the in-memory saver on the empty default (tests/dev), whose restart limit is by
    design and visible in ``GET /meta``."""
    url = database_url()
    if url:
        return pg_chat_checkpointer_for(url)
    return in_memory_checkpointer()


# --- Provider research (POST /research, ticket 21) ------------------------------------------

# One research run's token budget: a handful of page extractions never come near this.
RESEARCH_BUDGET = 400_000


@lru_cache(maxsize=8)
def outlet_reader_for(path: Path) -> SqlAlchemyOutletReader:
    return SqlAlchemyOutletReader(engine_for(path))


def outlet_reader() -> OutletReader:
    """The provider outlets reader over the same database as the register."""
    return outlet_reader_for(database_path().resolve())


def research_llm_client() -> OpenAICompatibleClient:
    """The bounded completion client for one research run's per-page extractions."""
    if not llm_model():
        raise HTTPException(status_code=503, detail="LLM not configured")
    return OpenAICompatibleClient(
        base_url=llm_base_url(),
        api_key=llm_api_key(),
        model=llm_model(),
        budget=TokenBudget(RESEARCH_BUDGET),
    )


@lru_cache(maxsize=8)
def research_page_fetcher() -> HttpxPageFetcher:
    """One polite fetcher per process: its robots cache and per-host pacing are shared, as
    the collect-pages script shares one fetcher across a run."""
    return HttpxPageFetcher()


def research_page_store() -> FileResearchPageStore:
    """The stored-page + live-fetch store over the served database and private pages dir."""
    return FileResearchPageStore(
        engine_for(database_path().resolve()),
        pages_dir(),
        research_page_fetcher(),
        TrafilaturaExtractor(),
    )


@lru_cache(maxsize=2)
def pg_finding_cache_for(url: str) -> PgFindingCache:
    return PgFindingCache(url)


def research_findings_cache() -> FindingCache:
    """The findings cache: the ``ndis_chat`` Postgres table when ``CHAT_DATABASE_URL`` is
    set, the no-op cache otherwise."""
    url = chat_database_url()
    if url:
        return pg_finding_cache_for(url)
    return NoOpFindingCache()


@lru_cache(maxsize=2)
def abn_lookup_registry_for(guid: str) -> AbnLookupRegistry:
    """One ABN Lookup adapter per configured GUID for the life of the process."""
    return AbnLookupRegistry(guid=guid)


def research_abn_registry() -> AbnLookupRegistry | None:
    """The business-register adapter when ``ABN_LOOKUP_GUID`` is set, else ``None`` — so an
    unconfigured run records ``abr_not_configured`` and makes no request."""
    if abn_lookup_configured():
        return abn_lookup_registry_for(abn_lookup_guid())
    return None


def research_deps(
    providers: Annotated[ProviderRepository, Depends(provider_repository)],
    outlets: Annotated[OutletReader, Depends(outlet_reader)],
    service_search: Annotated[SearchSupportItems, Depends(search_support_items_use_case)],
) -> ResearchDeps:
    """One research run's dependencies; the LLM client and its budget are fresh per run."""
    return ResearchDeps(
        client=traced(research_llm_client(), "research_extract"),
        providers=providers,
        outlets=outlets,
        pages=research_page_store(),
        service_search=service_search,
        cache=research_findings_cache(),
        abn_registry=research_abn_registry(),
        ttl_days=research_ttl_days(),
        mode=research_mode(),
        max_agent_steps=max_agent_steps(),
        tool_client=traced_tool(research_llm_client(), "research_agent"),
        token_prices=token_price(llm_model()),
    )


def research_graph(deps: Annotated[ResearchDeps, Depends(research_deps)]) -> CompiledStateGraph:
    """The research graph for the configured mode over this request's dependencies,
    rebuilt per request so the per-run fetch-attempt counter and token budget never leak
    between runs."""
    return build_research_graph_for(deps)


def chat_answer_json(answer: CombinedAnswer) -> dict[str, Any]:
    """The composed answer in exactly the shape ``POST /ask`` returns; the chat stores
    every turn in this shape, so a restored conversation reads like the ask answers it
    came from. Owned here, where the response models live."""
    return AskOut.from_result(answer).model_dump(mode="json")


def chat_deps(
    providers: Annotated[ListProviders, Depends(list_providers_use_case)],
    catalogue: Annotated[GetPriceLimit, Depends(get_price_limit_use_case)],
    evidence: Annotated[ClaimEvidenceSource, Depends(claim_evidence_source)],
    localities: Annotated[LocalityResolver, Depends(locality_resolver)],
    service_search: Annotated[SearchSupportItems, Depends(search_support_items_use_case)],
    research: Annotated[ResearchDeps, Depends(research_deps)],
) -> ChatDeps:
    """The chat dependencies: the rewrite client, the ask pipeline's dependencies (the
    same wiring ``ask_use_case`` uses), the research graph's dependencies (the same
    wiring ``research`` uses — the lookup branch runs it as a subgraph), and the
    answer-to-JSON converters."""
    return ChatDeps(
        client=traced(question_llm_client(), "contextualise"),
        ask_deps=AskDeps(
            client=traced(question_llm_client(), "intent_parse"),
            providers=providers,
            catalogue=catalogue,
            rule_answerer=rule_answerer_for(rule_store_maybe()),
            evidence=evidence,
            locality_resolver=localities,
            service_search=service_search,
            token_prices=token_price(llm_model()),
        ),
        answer_to_json=chat_answer_json,
        research_deps=research,
        dossier_to_json=dossier_json,
    )


def dossier_json(dossier: Dossier) -> dict[str, Any]:
    """The composed dossier in exactly the shape the chat endpoints return; the chat
    stores it in this JSON form, so a restored conversation reads like the answer that
    carried it. Owned here, where the response models live."""
    return DossierOut.from_dossier(dossier).model_dump(mode="json")


def chat_graph(deps: Annotated[ChatDeps, Depends(chat_deps)]) -> CompiledStateGraph:
    """The chat graph over this request's dependencies, checkpointing into the one
    shared in-memory saver. Rebuilt per request (the LLM clients and their budgets are
    fresh per request, as for /ask); the checkpointer outlives every request."""
    return build_chat_graph(deps, checkpointer=chat_checkpointer())

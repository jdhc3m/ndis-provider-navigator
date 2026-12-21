"""FastAPI application exposing the provider register, price limits, rule answers, the
combined /ask endpoint, the multi-turn /chat endpoints and the /meta facts the web page
labels itself with; when the front end has been built it is served from ``/`` as static
files."""

import threading
import uuid
from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from ndis.adapters.chat_stream import (
    EventStreamResponse,
    stream_turn,
)
from ndis.adapters.chat_stream import (
    chat_turn_outcome as _chat_turn_outcome,
)
from ndis.adapters.tracing import langfuse_enabled, tracing_url
from ndis.api.dependencies import (
    ask_rule_use_case,
    ask_use_case,
    chat_checkpointer,
    chat_graph,
    cors_origins,
    get_price_limit_use_case,
    list_providers_use_case,
    locality_resolver,
    register_snapshot_date,
    research_graph,
    search_support_items_use_case,
    web_dist_dir,
)
from ndis.api.schemas import (
    AskIn,
    AskOut,
    AskRuleIn,
    AskRuleOut,
    ChatIn,
    ChatOut,
    ChatResumeIn,
    ChatStreamEvent,
    ChatThreadOut,
    ChatTurnOut,
    LocalityCandidateOut,
    LocalityOut,
    MetaOut,
    PendingOut,
    PriceLimitOut,
    ProviderOut,
    ProviderPageOut,
    ResearchIn,
    ResearchOut,
    SupportItemSearchOut,
    TracingOut,
)
from ndis.application.ask import Ask as AskCombined
from ndis.application.catalogue import (
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    GetPriceLimit,
    PriceLimitQuery,
    SearchSupportItems,
    UnknownSupportItemError,
)
from ndis.application.chat import (
    NOTHING_PENDING,
    THREAD_FULL,
    THREAD_NOT_FOUND,
    pending_question_of,
    thread_is_full,
    thread_turns,
)
from ndis.application.extraction import BudgetExhausted, LlmError
from ndis.application.pricing import AskRule, EmbeddingError
from ndis.application.providers import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    InvalidQueryError,
    ListProviders,
    LocalityResolver,
    ProviderQuery,
)
from ndis.application.research import RESEARCH_RUN_CONFIG, compose_result
from ndis.config import (
    abn_lookup_configured,
    database_url,
    embed_model,
    llm_configured,
    llm_model,
    research_mode,
    rule_chunk_strategy,
    server_mode,
)
from ndis.domain.catalogue import CATALOGUE_TITLE, FINANCIAL_YEAR
from ndis.domain.locality import (
    REJECTION_LOCALITY_POSTCODE_MISMATCH,
    LocalityOutcome,
    LocalityResolution,
)
from ndis.domain.pricing import PRICING_DOCUMENT_TITLE


def _locality_422(
    resolution: LocalityResolution, reason: str, postcode: str | None = None
) -> HTTPException:
    """The 422 an unresolved locality name answers with: the machine reason, the full
    candidate list (empty for an unknown name) and a readable message."""
    candidates = [
        LocalityCandidateOut(name=item.name, state=item.state, postcode=item.postcode)
        for item in resolution.candidates
    ]
    if (
        reason == REJECTION_LOCALITY_POSTCODE_MISMATCH
        and resolution.locality is not None
        and postcode is not None
    ):
        point = resolution.locality
        message = (
            f"the locality {resolution.name!r} is {point.state} {point.postcode}, "
            f"not the stated postcode {postcode}"
        )
    elif reason == LocalityOutcome.AMBIGUOUS.value:
        message = (
            f"the locality {resolution.name!r} matches several postcodes; "
            "name the state or ask again with one candidate's postcode"
        )
    elif resolution.locality is not None:
        # A resolved locality never deserves the "not in the gazetteer" message, however
        # the reason got here.
        point = resolution.locality
        message = (
            f"the locality {resolution.name!r} is {point.state} {point.postcode}; "
            "ask again with that postcode"
        )
    else:
        message = f"the locality {resolution.name!r} is not in the loaded gazetteer"
    return HTTPException(
        status_code=422,
        detail={
            "reason": reason,
            "message": message,
            "candidates": [candidate.model_dump() for candidate in candidates],
        },
    )


def create_app() -> FastAPI:
    """The composition root of the API. A server deployment (``NDIS_SERVER`` set,
    ticket 40's cutover) reads Postgres only: it fails fast here, before serving a
    request, when ``NDIS_DATABASE_URL`` is missing — the SQLite paths stay the
    documented local/dev fallback."""
    if server_mode() and not database_url():
        raise RuntimeError(
            "NDIS_SERVER=1 requires NDIS_DATABASE_URL: a server deployment serves "
            "Postgres only, and the SQLite paths are the local/dev fallback"
        )
    app = FastAPI(title="NDIS Provider Navigator", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(cors_origins()),
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )
    # Registered by call rather than decorator so the handler is a plain module-level
    # function that tests import and reference by name (scripts/check_no_stubs.py).
    app.get("/providers", response_model=ProviderPageOut)(list_providers)
    app.get("/price-limits", response_model=PriceLimitOut)(get_price_limit)
    app.get("/support-items", response_model=SupportItemSearchOut)(search_support_items)
    app.post("/ask-rule", response_model=AskRuleOut)(ask_rule)
    app.post("/ask", response_model=AskOut)(ask)
    app.post("/research", response_model=ResearchOut)(research)
    app.post("/chat", response_model=ChatOut)(chat)
    app.post("/chat/{thread_id}/resume", response_model=ChatOut)(chat_resume)
    app.post(
        "/chat/stream",
        response_class=EventStreamResponse,
        responses={200: {"model": ChatStreamEvent}},
    )(chat_stream)
    app.post(
        "/chat/{thread_id}/resume/stream",
        response_class=EventStreamResponse,
        responses={200: {"model": ChatStreamEvent}},
    )(chat_resume_stream)
    app.get("/chat/{thread_id}", response_model=ChatThreadOut)(chat_thread)
    app.get("/meta", response_model=MetaOut)(meta)
    # The built front end, mounted last so every API route above wins; absent until
    # `pnpm --dir web build` has run, in which case `/` stays 404.
    dist = web_dist_dir()
    if dist.is_dir():
        app.mount("/", StaticFiles(directory=dist, html=True), name="web")
    return app


def list_providers(
    use_case: Annotated[ListProviders, Depends(list_providers_use_case)],
    localities: Annotated[LocalityResolver, Depends(locality_resolver)],
    state: str | None = None,
    postcode: str | None = None,
    locality: str | None = None,
    group: str | None = None,
    status: str | None = None,
    brisbane_area: bool | None = None,
    near: str | None = None,
    max_km: Annotated[float | None, Query(gt=0)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ProviderPageOut:
    """List registered providers nationally, filtered and paginated. With ``near`` (a
    postcode) the whole matched set is ranked by straight-line distance from that
    postcode's centroid before the page is cut; ``max_km`` (inclusive) requires ``near``.
    ``locality`` (a suburb name) is resolved to a ``(state, postcode)`` in code; an
    unknown or ambiguous name is a 422 with the reason and the candidates."""
    resolution: LocalityOut | None = None
    if locality is not None:
        resolved = localities(locality, state=state, brisbane_area=brisbane_area)
        if resolved.outcome is not LocalityOutcome.RESOLVED or resolved.locality is None:
            raise _locality_422(resolved, resolved.outcome.value)
        if postcode is not None and postcode != resolved.locality.postcode:
            raise _locality_422(resolved, REJECTION_LOCALITY_POSTCODE_MISMATCH, postcode)
        postcode = resolved.locality.postcode
        resolution = LocalityOut.from_resolution(resolved)
    query = ProviderQuery(
        state=state,
        postcode=postcode,
        group=group,
        status=status,
        brisbane_area=brisbane_area,
        near=near,
        max_km=max_km,
        limit=limit,
        offset=offset,
    )
    try:
        page = use_case(query)
    except InvalidQueryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ProviderPageOut(
        items=[ProviderOut.from_ranked(ranked) for ranked in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
        distance_origin=page.distance_origin,
        locality=resolution,
    )


def get_price_limit(
    use_case: Annotated[GetPriceLimit, Depends(get_price_limit_use_case)],
    item: str,
    state: str,
    remoteness: str | None = None,
) -> PriceLimitOut:
    """Deterministic 2026-27 price limit of one support item; remoteness defaults to national."""
    try:
        result = use_case(PriceLimitQuery(item=item, state=state, remoteness=remoteness))
    except InvalidQueryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except UnknownSupportItemError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return PriceLimitOut.from_result(result)


def search_support_items(
    use_case: Annotated[SearchSupportItems, Depends(search_support_items_use_case)],
    q: str,
    limit: Annotated[int, Query(ge=1, le=MAX_SEARCH_LIMIT)] = DEFAULT_SEARCH_LIMIT,
) -> SupportItemSearchOut:
    """Match a service phrase ("occupational therapy", "OT") against the support
    catalogue in code — no model, so no key is needed — and return the deterministic
    match list (base items before claim-type variants, current before legacy, then item
    number) with its total match count."""
    try:
        result = use_case(q)
    except InvalidQueryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return SupportItemSearchOut.from_result(result, limit)


def ask_rule(
    use_case: Annotated[AskRule, Depends(ask_rule_use_case)],
    payload: AskRuleIn,
) -> AskRuleOut:
    """Answer a question about the pricing rules with page-verified citations, or refuse."""
    try:
        result = use_case(payload.question)
    except (LlmError, EmbeddingError, BudgetExhausted) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return AskRuleOut.from_result(result)


def ask(
    use_case: Annotated[AskCombined, Depends(ask_use_case)],
    payload: AskIn,
) -> AskOut:
    """Parse one question into an intent, execute it deterministically, and return the
    combined answer — or a refusal with its reason."""
    try:
        result = use_case(payload.question)
    except (LlmError, EmbeddingError, BudgetExhausted) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return AskOut.from_result(result)


def research(
    payload: ResearchIn,
    graph: Annotated[CompiledStateGraph, Depends(research_graph)],
) -> ResearchOut:
    """Research one registered provider by ABN or name: gather the register facts and the
    website evidence, cross-check and price the services, and return a dossier — or a
    shortlist when the name is ambiguous, or a not-on-register answer. A fresh cache hit is
    served without fetching or calling the model; ``refresh`` forces a new run."""
    try:
        final = graph.invoke(
            {
                "query": payload.abn or payload.name or "",
                "abn": payload.abn,
                "name": payload.name,
                "refresh": payload.refresh,
            },
            RESEARCH_RUN_CONFIG,
        )
    except (LlmError, BudgetExhausted) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ResearchOut.from_result(compose_result(final))


def _thread_config(thread_id: str) -> dict[str, Any]:
    """The run config a thread is addressed by. The canonical spelling is the storage
    key, so any valid spelling of the same UUID addresses the same thread; a non-UUID is
    a 422, whatever the client sent — the server only ever issues UUID4 thread ids."""
    try:
        canonical = str(uuid.UUID(thread_id))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="thread_id must be a UUID") from exc
    return {"configurable": {"thread_id": canonical}}


# Serializes POST /chat and the resume (the thread-exists and cap checks plus the
# invoke). Both checks are read-then-act on state the invoke then changes, and the
# handler runs in FastAPI's threadpool, so without the lock two concurrent POSTs on one
# thread can both pass the cap check and append — the 50-turn rule would not hold. Chat
# turns are sequential by design, so serializing them costs nothing real; GET stays
# lock-free.
_chat_turn_lock = threading.Lock()


def _pending_of(interrupts: Sequence[Any]) -> PendingOut | None:
    """The pending question the run's interrupts carry, or ``None``: the payload the
    graph handed over when it paused, verbatim."""
    value = pending_question_of(interrupts)
    return None if value is None else PendingOut.model_validate(value)


def _invoke_turn(
    graph: CompiledStateGraph, config: dict[str, Any], request: object
) -> dict[str, Any]:
    """One graph invocation, with the model-call failures the endpoint maps to 502."""
    try:
        return graph.invoke(request, config)  # type: ignore[arg-type]
    except (LlmError, EmbeddingError, BudgetExhausted) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def chat(
    payload: ChatIn,
    graph: Annotated[CompiledStateGraph, Depends(chat_graph)],
    saver: Annotated[BaseCheckpointSaver, Depends(chat_checkpointer)],
) -> ChatOut:
    """Answer one message in a conversation. A first turn (no ``thread_id``) starts a
    new thread and costs one model call; a follow-up turn is rewritten into a standalone
    question from the thread's recent turns first, so it costs two — and the answer
    names the standalone question so the page can show how the follow-up was understood.
    A question that cannot run without knowing which place the user meant stops with
    ``needs_input`` instead, and the thread stays paused until the resume.

    A new message on a paused thread drops the pending question: the message is handled
    as a normal turn from the start. The thread lives in the configured memory (ticket
    38): durable Postgres when ``NDIS_DATABASE_URL`` is set, the server's RAM otherwise —
    a restart loses conversations only on the in-memory default."""
    config = _thread_config(payload.thread_id or str(uuid.uuid4()))
    thread_id = config["configurable"]["thread_id"]
    with _chat_turn_lock:
        if payload.thread_id is not None and saver.get_tuple(config) is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "reason": THREAD_NOT_FOUND,
                    "message": "that conversation is not in the server's memory; it may "
                    "have been lost in a restart — start a new one",
                },
            )
        state = graph.get_state(config).values
        if thread_is_full(thread_turns(state)):
            raise HTTPException(
                status_code=409,
                detail={
                    "reason": THREAD_FULL,
                    "message": f"this conversation holds its maximum of "
                    f"{len(thread_turns(state))} turns; start a new one",
                },
            )
        final = _invoke_turn(
            graph, config, {"message": payload.message, "refresh": payload.refresh}
        )
    return _chat_turn_outcome(thread_id, final, final)


def chat_resume(
    thread_id: str,
    payload: ChatResumeIn,
    graph: Annotated[CompiledStateGraph, Depends(chat_graph)],
    saver: Annotated[BaseCheckpointSaver, Depends(chat_checkpointer)],
) -> ChatOut:
    """Answer a paused turn's pending question with the chosen option id and let the
    same turn carry on from where it stopped — the graph re-enters the paused node on
    the same checkpoint, so the question's earlier work is never redone. An answer that
    names none of the offered options re-asks the same question with a reason; anything
    else waiting on nothing is a 409.

    The nothing-pending check runs under the same lock as the invoke, exactly as the
    turn cap does in ``chat``: ``Command(resume=...)`` on a thread whose turn already
    completed is a silent no-op that returns the previous turn unchanged, so a check
    taken outside the lock would let a second overlapping resume (a double-click, a
    second tab) replay the first one's answer — or, racing a new message, return that
    message's turn as the resume's own. Under the lock the check and the invoke are one
    atomic step: whichever resume gets there first answers, the other finds nothing
    pending and is refused."""
    config = _thread_config(thread_id)
    with _chat_turn_lock:
        snapshot = graph.get_state(config)
        if snapshot.tasks is None or not any(task.interrupts for task in snapshot.tasks):
            raise HTTPException(
                status_code=409,
                detail={
                    "reason": NOTHING_PENDING,
                    "message": "this conversation is not waiting for an answer",
                },
            )
        final = _invoke_turn(graph, config, Command(resume=payload.option_id))
    return _chat_turn_outcome(thread_id, final, final)


def chat_stream(
    payload: ChatIn,
    graph: Annotated[CompiledStateGraph, Depends(chat_graph)],
    saver: Annotated[BaseCheckpointSaver, Depends(chat_checkpointer)],
) -> EventStreamResponse:
    """Answer one message as Server-Sent Events: each finished graph step as a ``step``
    event, then the same reply ``POST /chat`` returns as the terminal ``answer`` or
    ``needs_input`` event — or one ``error`` event when the run fails. The turn runs under
    the same chat lock as the plain endpoint, so the cap check and the run stay atomic."""
    config = _thread_config(payload.thread_id or str(uuid.uuid4()))
    thread_id = config["configurable"]["thread_id"]
    body = stream_turn(
        graph,
        saver,
        config,
        {"message": payload.message, "refresh": payload.refresh},
        thread_id,
        existing_thread=payload.thread_id is not None,
        resume=False,
        lock=_chat_turn_lock,
    )
    return EventStreamResponse(body, headers={"Cache-Control": "no-cache"})


def chat_resume_stream(
    thread_id: str,
    payload: ChatResumeIn,
    graph: Annotated[CompiledStateGraph, Depends(chat_graph)],
    saver: Annotated[BaseCheckpointSaver, Depends(chat_checkpointer)],
) -> EventStreamResponse:
    """Finish a paused turn as Server-Sent Events, re-entering the same way the plain
    resume does (``Command(resume=...)`` on the same checkpoint). Its nothing-pending check
    runs under the same lock as the run, inside the worker, so the check and the run are
    one atomic step exactly as on the plain endpoint."""
    config = _thread_config(thread_id)
    canonical = config["configurable"]["thread_id"]
    body = stream_turn(
        graph,
        saver,
        config,
        Command(resume=payload.option_id),
        canonical,
        existing_thread=True,
        resume=True,
        lock=_chat_turn_lock,
    )
    return EventStreamResponse(body, headers={"Cache-Control": "no-cache"})


def chat_thread(
    thread_id: str,
    graph: Annotated[CompiledStateGraph, Depends(chat_graph)],
    saver: Annotated[BaseCheckpointSaver, Depends(chat_checkpointer)],
) -> ChatThreadOut:
    """The turns of one stored conversation, in order, so a page can restore it — plus
    the pending question when a turn is paused, so a reloaded page shows the options
    again."""
    config = _thread_config(thread_id)
    if saver.get_tuple(config) is None:
        raise HTTPException(
            status_code=404,
            detail={
                "reason": THREAD_NOT_FOUND,
                "message": "that conversation is not in the server's memory; it may have "
                "been lost in a restart — start a new one",
            },
        )
    snapshot = graph.get_state(config)
    pending = _pending_of(
        [item for task in snapshot.tasks or () for item in (task.interrupts or ())]  # type: ignore[union-attr]
    )
    return ChatThreadOut(
        thread_id=thread_id,
        turns=[ChatTurnOut.model_validate(turn) for turn in thread_turns(snapshot.values)],
        pending=pending,
    )


def meta() -> MetaOut:
    """The facts the page labels itself with: model ids and data snapshots from the
    configuration and the filesystem, the served database backend, never from the
    front end's code."""
    return MetaOut(
        llm_model=llm_model(),
        embed_model=embed_model(),
        llm_configured=llm_configured(),
        register_snapshot_date=register_snapshot_date(),
        catalogue_title=CATALOGUE_TITLE,
        financial_year=FINANCIAL_YEAR,
        pricing_document=PRICING_DOCUMENT_TITLE,
        rule_chunk_strategy=rule_chunk_strategy(),
        tracing=TracingOut(configured=langfuse_enabled(), url=tracing_url()),
        chat_memory="postgres" if database_url() else "in_memory",
        database="postgres" if database_url() else "sqlite",
        abn_lookup_configured=abn_lookup_configured(),
        research_mode=research_mode(),
    )


app = create_app()

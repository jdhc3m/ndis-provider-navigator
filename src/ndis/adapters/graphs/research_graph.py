"""The provider research graph: the shape of ``docs/graphs/research_graph.md``.

``build_research_graph`` closes over the use-case dependencies and wires one thin node per
stage of ``ndis.application.research``. No business rule lives here: every node calls a
stage function and returns its result as a state update.

Shape: ``resolve_provider`` routes a not-on-register query and an ambiguous shortlist
straight to ``END`` (nothing is fetched), a fresh cache hit to ``price_context`` (no fetch,
no model call), and a research query to ``register_facts``, ``abn_lookup`` and ``list_pages``
in parallel. ``list_pages`` fans out one ``extract_page`` per page through ``Send``; the
pages join at ``assess``, which either stops or sends the run through ``pick_more_pages`` for
another bounded round. The tail is ``price_context`` → ``cross_check`` → ``save_findings`` →
``compose_dossier``.

Three concurrency choices are deliberate:

- The fan-out runs with ``max_concurrency=1`` (set on the run config by the caller): the
  shared ``OpenAICompatibleClient`` keeps pacing and budget state that is not thread-safe,
  and the polite fetcher paces one request per second per host, so real parallelism would
  gain nothing but risk. ``Send`` still models the per-page work as separate tasks.
- The fetch nodes (``list_pages``, ``pick_more_pages``) carry a ``RetryPolicy`` for
  transient network errors. Each attempt raises ``TransientFetchError`` and the policy
  retries; on the final attempt the node returns a degraded update (website unavailable)
  instead of raising, so a persistently unreachable site never fails the whole run. The
  attempt counter is per graph instance and reset by ``resolve_provider`` / ``assess``,
  which run once before each fetch, so a run reuses nothing from the last.
- ``abn_lookup`` joins the sources super-step with its own ``RetryPolicy`` and its own
  attempt counter: a transient business-register failure retries, then degrades to
  ``abr_unavailable`` while the register and website findings are untouched; with no GUID
  configured it writes ``abr_not_configured`` and makes no request. The two failing
  branches are independent, so one can never sink the run or the other.
"""

from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import RetryPolicy, Send, interrupt

from ndis.application.chat import INVALID_LOCALITY_OPTION, provider_pending_question
from ndis.application.research import (
    FETCH_MAX_ATTEMPTS,
    AbnLookupError,
    AbnNotConfiguredError,
    ExtractPageStage,
    ResearchDeps,
    ResearchState,
    TransientFetchError,
    abn_lookup_stage,
    abn_not_configured_stage,
    abn_unavailable_stage,
    assess_stage,
    compose_dossier_stage,
    cross_check_stage,
    extract_page_stage,
    list_pages_stage,
    no_more_pages,
    pick_more_pages_stage,
    price_context_stage,
    register_facts_stage,
    resolve_stage,
    save_findings_stage,
    website_unavailable_pages,
)
from ndis.domain.research import (
    LIMIT_TOKEN_BUDGET,
    RESEARCH_MODE_AGENT,
    ResearchStatus,
    provider_choice_of,
    website_services,
)


def build_research_graph(
    deps: ResearchDeps, checkpointer: BaseCheckpointSaver | bool | None = None
) -> CompiledStateGraph:
    """The compiled research graph over the given use-case dependencies.

    ``checkpointer`` follows the ask graph's rule (ticket 22): ``False`` refuses any
    checkpointer, because the state carries stored page text and raw HTML, which must
    never be checkpointed. The chat graph embeds this graph inside a node with ``False``
    and pauses through the *parent's* checkpoint: an ambiguous name interrupts here, the
    interrupt bubbles out of the inner invoke, and a resume re-enters the node — the
    subgraph runs again from its start, everything before the ``interrupt()`` re-runs
    deterministically (a register read), and the resume value reaches the same call
    site. The chat graph's checkpoints under the conversation's thread are therefore the
    only saved state a paused research turn leaves behind.

    Every node also emits one custom ``progress`` event through the stream writer, so a
    streamed research turn shows what it is doing while it works. Events carry counts
    and URLs only — never page text."""
    fetch_attempts = {"n": 0}
    abn_attempts = {"n": 0}

    def resolve_provider_node(state: ResearchState) -> dict[str, Any]:
        fetch_attempts["n"] = 0
        abn_attempts["n"] = 0
        writer = get_stream_writer()
        query = state.get("abn") or state.get("name") or ""
        writer({"message": f"Resolving {query}"})
        result = resolve_stage(
            deps, abn=state.get("abn"), name=state.get("name"), refresh=state.get("refresh", False)
        )
        if result.status is ResearchStatus.AMBIGUOUS:
            # Several register matches: pause for the user's choice (ticket 22). The
            # interrupt bubbles out of the chat graph's node and the run pauses on the
            # conversation's checkpoint; a resume re-runs this node from its first
            # line, the same register read returns the same candidates, and the resume
            # value arrives at this same ``interrupt()`` call. An answer naming none of
            # the options is recorded in ``provider_error`` and the conditional edge
            # routes back here, where the re-ask interrupts with that reason — one
            # ``interrupt()`` call per node run, never a loop.
            payload = provider_pending_question(result.candidates)
            error = state.get("provider_error")
            if error is not None:
                payload = {**payload, "reason": error}
            choice = interrupt(payload)
            chosen = provider_choice_of(choice, result.candidates)
            if chosen is None:
                return {"provider_error": INVALID_LOCALITY_OPTION}
            writer({"message": f"Resolving ABN {chosen.abn}"})
            result = resolve_stage(
                deps, abn=chosen.abn, name=None, refresh=state.get("refresh", False)
            )
        return {
            "status": result.status,
            "provider": result.provider,
            "candidates": result.candidates,
            "cached": result.cached,
            "findings": list(result.findings),
            "provider_error": None,
            "steps": [result.step],
        }

    def start_research_node(state: ResearchState) -> dict[str, Any]:
        del state
        return {}

    def register_facts_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "register_facts runs only for a resolved provider"
        get_stream_writer()({"message": f"Reading register facts for ABN {provider.abn}"})
        result = register_facts_stage(deps, provider)
        return {"findings": list(result.findings), "steps": [result.step]}

    def abn_lookup_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "abn_lookup runs only for a resolved provider"
        get_stream_writer()({"message": "Checking the business register"})
        registry = deps.abn_registry
        if registry is None:
            result = abn_not_configured_stage(deps, provider.abn)
            return {"findings": list(result.findings), "steps": [result.step]}
        try:
            result = abn_lookup_stage(deps, provider.abn, registry)
        except AbnNotConfiguredError:
            result = abn_not_configured_stage(deps, provider.abn)
        except AbnLookupError:
            result = abn_unavailable_stage(deps, provider.abn)
        except Exception as exc:
            if not _retry_transient(exc, abn_attempts):
                raise
            result = abn_unavailable_stage(deps, provider.abn)
        return {"findings": list(result.findings), "steps": [result.step]}

    def list_pages_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "list_pages runs only for a resolved provider"
        try:
            result = list_pages_stage(deps, provider)
        except Exception as exc:
            if not _retry_transient(exc, fetch_attempts):
                raise
            result = website_unavailable_pages(deps, provider)
        writer = get_stream_writer()
        if result.pages:
            if result.html_by_url:
                url = next(iter(result.html_by_url))
                writer({"message": f"Fetched page 1 of {deps.max_pages}: {url}"})
            else:
                writer({"message": f"Reading {len(result.pages)} stored pages"})
        elif result.website_available:
            writer({"message": f"No readable page at the register website for ABN {provider.abn}"})
        else:
            writer({"message": f"Website unavailable for ABN {provider.abn}"})
        return {
            "pages": result.pages,
            "html_by_url": result.html_by_url,
            "website_available": result.website_available,
            "steps": [result.step],
        }

    def extract_page_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "extract_page runs only for a resolved provider"
        page = state["page"]
        get_stream_writer()(
            {
                "message": (
                    f"Reading page {state.get('page_index', 1)} of "
                    f"{state.get('page_total', 1)}: {page.url}"
                )
            }
        )
        result: ExtractPageStage = extract_page_stage(deps, provider, page)
        update: dict[str, Any] = {"findings": list(result.findings), "steps": [result.step]}
        if result.budget_exhausted:
            update["limits_hit"] = LIMIT_TOKEN_BUDGET
        return update

    def assess_node(state: ResearchState) -> dict[str, Any]:
        get_stream_writer()(
            {"message": f"Checking evidence ({len(state.get('findings', ()))} findings)"}
        )
        result = assess_stage(
            deps,
            findings=state.get("findings", ()),
            website_available=state.get("website_available", False),
            pages_fetched=len(state.get("pages", ())),
            loop_rounds=state.get("loop_rounds", 0),
        )
        # A spent token budget ends the run first; the limit it named is kept.
        if state.get("limits_hit") == LIMIT_TOKEN_BUDGET:
            return {"action": "stop", "steps": [result.step]}
        if result.assessment.fetch_more:
            fetch_attempts["n"] = 0
        return {
            "action": "fetch_more" if result.assessment.fetch_more else "stop",
            "limits_hit": result.assessment.limit_hit,
            "steps": [result.step],
        }

    def pick_more_pages_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "pick_more_pages runs only for a resolved provider"
        remaining = max(0, deps.max_pages - len(state.get("pages", ())))
        get_stream_writer()({"message": f"Fetching up to {remaining} more pages"})
        try:
            result = pick_more_pages_stage(
                deps,
                provider,
                pages=state.get("pages", ()),
                html_by_url=state.get("html_by_url", {}),
            )
        except Exception as exc:
            if not _retry_transient(exc, fetch_attempts):
                raise
            result = no_more_pages(deps, state.get("pages", ()), state.get("html_by_url", {}))
        return {
            "pages": tuple(state.get("pages", ())) + result.pages,
            "new_pages": result.pages,
            "html_by_url": result.html_by_url,
            "loop_rounds": state.get("loop_rounds", 0) + 1,
            "steps": [result.step],
        }

    def price_context_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "price_context runs only for a resolved provider"
        services = website_services(state.get("findings", ()))
        get_stream_writer()({"message": f"Pricing {len(services)} services from the catalogue"})
        result = price_context_stage(deps, provider.abn, services)
        return {"prices": result.prices, "findings": list(result.findings), "steps": [result.step]}

    def cross_check_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "cross_check runs only for a resolved provider"
        get_stream_writer()(
            {"message": f"Cross-checking {len(state.get('findings', ()))} findings"}
        )
        result = cross_check_stage(deps, provider, state.get("findings", ()))
        return {"flags": result.flags, "services": result.services, "steps": [result.step]}

    def save_findings_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "save_findings runs only for a resolved provider"
        get_stream_writer()({"message": f"Saving {len(state.get('findings', ()))} findings"})
        result = save_findings_stage(deps, provider.abn, state.get("findings", ()))
        return {"steps": [result.step]}

    def compose_dossier_node(state: ResearchState) -> dict[str, Any]:
        dossier, step = compose_dossier_stage(deps, state)
        return {"dossier": dossier, "steps": [step]}

    def route_resolve(state: ResearchState) -> str:
        if state.get("provider_error"):
            return "reask"
        status = state.get("status")
        if status is ResearchStatus.NOT_ON_REGISTER:
            return "not_on_register"
        if status is ResearchStatus.AMBIGUOUS:
            return "ambiguous"
        return "cached" if state.get("cached") else "research"

    def route_pages(state: ResearchState) -> str | list[Send]:
        pages = state.get("pages", ())
        if not pages:
            return "assess"
        provider = state["provider"]
        total = len(pages)
        return [
            Send(
                "extract_page",
                {"page": page, "provider": provider, "page_index": index, "page_total": total},
            )
            for index, page in enumerate(pages, start=1)
        ]

    def route_assess(state: ResearchState) -> str:
        return "fetch_more" if state.get("action") == "fetch_more" else "stop"

    def route_more(state: ResearchState) -> str | list[Send]:
        new_pages = state.get("new_pages", ())
        if not new_pages:
            return "assess"
        provider = state["provider"]
        base = len(state.get("pages", ())) - len(new_pages)
        total = len(state.get("pages", ()))
        return [
            Send(
                "extract_page",
                {
                    "page": page,
                    "provider": provider,
                    "page_index": base + offset,
                    "page_total": total,
                },
            )
            for offset, page in enumerate(new_pages, start=1)
        ]

    def route_save(state: ResearchState) -> str:
        return "cached" if state.get("cached") else "research"

    builder = StateGraph(ResearchState)
    builder.add_node("resolve_provider", resolve_provider_node)
    builder.add_node("start_research", start_research_node)
    builder.add_node("register_facts", register_facts_node)
    builder.add_node("abn_lookup", abn_lookup_node, retry_policy=_fetch_retry())
    builder.add_node("list_pages", list_pages_node, retry_policy=_fetch_retry())
    builder.add_node("extract_page", extract_page_node)
    builder.add_node("assess", assess_node)
    builder.add_node("pick_more_pages", pick_more_pages_node, retry_policy=_fetch_retry())
    builder.add_node("price_context", price_context_node)
    builder.add_node("cross_check", cross_check_node)
    builder.add_node("save_findings", save_findings_node)
    builder.add_node("compose_dossier", compose_dossier_node)

    builder.add_edge(START, "resolve_provider")
    builder.add_conditional_edges(
        "resolve_provider",
        route_resolve,
        {
            "reask": "resolve_provider",
            "not_on_register": END,
            "cached": "price_context",
            "research": "start_research",
        },
    )
    builder.add_edge("start_research", "register_facts")
    builder.add_edge("start_research", "abn_lookup")
    builder.add_edge("start_research", "list_pages")
    builder.add_conditional_edges(
        "list_pages", route_pages, {"extract_page": "extract_page", "assess": "assess"}
    )
    builder.add_edge("extract_page", "assess")
    builder.add_conditional_edges(
        "assess", route_assess, {"fetch_more": "pick_more_pages", "stop": "price_context"}
    )
    builder.add_conditional_edges(
        "pick_more_pages",
        route_more,
        {"extract_page": "extract_page", "assess": "assess"},
    )
    builder.add_edge("price_context", "cross_check")
    builder.add_conditional_edges(
        "cross_check", route_save, {"cached": "compose_dossier", "research": "save_findings"}
    )
    builder.add_edge("save_findings", "compose_dossier")
    builder.add_edge("compose_dossier", END)
    return builder.compile(checkpointer=checkpointer)


def _fetch_retry() -> RetryPolicy:
    """The fetch nodes' retry: transient network errors only, up to ``FETCH_MAX_ATTEMPTS``
    attempts (the last one degrades instead of raising)."""
    return RetryPolicy(
        retry_on=TransientFetchError,
        max_attempts=FETCH_MAX_ATTEMPTS,
        initial_interval=0.5,
        backoff_factor=2.0,
        jitter=False,
    )


def _retry_transient(exc: Exception, fetch_attempts: dict[str, int]) -> bool:
    """Count a transient failure and answer whether the node may degrade instead of
    re-raising. The final attempt (the counter reaches the cap) degrades."""
    if not isinstance(exc, TransientFetchError):
        return False
    fetch_attempts["n"] += 1
    return fetch_attempts["n"] >= FETCH_MAX_ATTEMPTS


def build_research_graph_for(
    deps: ResearchDeps, checkpointer: BaseCheckpointSaver | bool | None = None
) -> CompiledStateGraph:
    """The research graph for the configured mode: the fixed graph by default, the
    model-driven agent graph when ``RESEARCH_MODE=agent``. Both read the same port and
    produce a dossier with the same pure composer."""
    from ndis.adapters.graphs.research_agent_graph import build_research_agent_graph

    if deps.mode == RESEARCH_MODE_AGENT:
        return build_research_agent_graph(deps, checkpointer)
    return build_research_graph(deps, checkpointer)

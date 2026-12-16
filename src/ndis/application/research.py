"""Ports and the stages of the provider research use case: resolve a provider on the
register, gather register facts and website evidence, cross-check, price the services,
record findings and compose a dossier.

Every stage is a thin, testable function over the ports; the LangGraph graph in
``adapters/graphs/research_graph.py`` wires them one node each, with the per-page extraction
fanned out through ``Send``. Nothing here imports a graph library or a framework, and the
only model call is the per-page extraction, which runs through the ``LlmClient`` port.
"""

import operator
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Annotated, Protocol, TypedDict

from ndis.application.ask import Step, TokenPrices, token_cost
from ndis.application.catalogue import SearchSupportItems
from ndis.application.extraction import (
    BudgetExhausted,
    LlmClient,
    LlmError,
    PageExtractionFailed,
    extract_page_claims,
)
from ndis.application.providers import InvalidQueryError, ProviderRepository
from ndis.application.tool_calling import AgentMessage, ToolCallingLlm
from ndis.domain.entities import Outlet, Provider
from ndis.domain.entity_resolution import normalise_name
from ndis.domain.extraction import StoredPage
from ndis.domain.pages import choose_website
from ndis.domain.research import (
    MAX_PAGES,
    MAX_ROUNDS,
    RESEARCH_MODE_FIXED,
    RESEARCH_TTL_DAYS,
    AbnDetails,
    Assessment,
    Dossier,
    Finding,
    ResearchCandidate,
    ResearchStatus,
    ServicePriceGroup,
    ToolCallRecord,
    abr_findings,
    abr_not_configured_finding,
    abr_unavailable_finding,
    assess,
    candidate_links,
    catalogue_finding,
    compose_dossier,
    cross_check_flags,
    findings_fresh,
    merge_findings,
    register_findings,
    website_finding,
    website_services,
)
from ndis.domain.service_search import MAX_SHOWN_SERVICE_MATCHES
from ndis.domain.taxonomy import Service, entry_of

# How many fetch attempts the fetch node makes before it gives up and degrades to
# "website unavailable". The node raises ``TransientFetchError`` on each failed attempt and
# the graph's RetryPolicy retries it; the final attempt returns the degraded update instead
# of raising, so a persistently unreachable site never fails the whole run.
FETCH_MAX_ATTEMPTS = 3

# The agent's default step ceiling: one step is one model turn that may ask for tools.
# Reaching it ends the run normally with what was found.
DEFAULT_MAX_AGENT_STEPS = 8

# The hard ceiling on graph super-steps for one run: the page and round limits end the run
# first, so this is only a safety net against a wiring mistake.
RESEARCH_RECURSION_LIMIT = 40

# The run config every research invocation passes: one fetch/extract task at a time (the
# shared LLM client's pacing and budget state is not thread-safe, and the polite fetcher
# paces one request per second per host anyway), and the recursion ceiling.
RESEARCH_RUN_CONFIG: dict[str, object] = {
    "max_concurrency": 1,
    "recursion_limit": RESEARCH_RECURSION_LIMIT,
}


class TransientFetchError(RuntimeError):
    """A page fetch failed for a reason that may clear: a timeout, a dropped connection or
    a 5xx answer. The fetch node raises it so the graph's RetryPolicy retries."""


class AbnLookupError(RuntimeError):
    """The ABN Lookup answer could not be read: a malformed body, or a body that is not a
    business-entity record (an unknown ABN or a rejected GUID). Never retried, and never
    carrying the GUID or the raw body in its message."""


class AbnNotConfiguredError(RuntimeError):
    """No ABN Lookup GUID is configured, so no request is made and the run records the
    not-configured finding instead."""


@dataclass(frozen=True)
class FetchedPage:
    """One live-fetched page: its stored form (metadata plus cleaned text) and the raw HTML,
    kept so the graph can choose same-site links for a second look."""

    page: StoredPage
    html: str


class OutletReader(Protocol):
    """Read port over a provider's outlets, for the register facts."""

    def outlets_for(self, abns: Sequence[str]) -> Mapping[str, tuple[Outlet, ...]]:
        """The outlets of each given ABN, keyed by ABN (empty when none)."""
        ...


class ResearchPageStore(Protocol):
    """Read/fetch port for a provider's website pages."""

    def stored_pages(self, provider_key: str) -> tuple[StoredPage, ...]:
        """The provider's stored ``ok`` pages with text, ordered by URL."""
        ...

    def fetch_page(self, provider_key: str, url: str) -> FetchedPage | None:
        """Fetch, extract and store one page; ``None`` when the site answered but held no
        text. Raises ``TransientFetchError`` on a transient network failure."""
        ...


class FindingCache(Protocol):
    """Read/write port for the research findings cache."""

    def load(self, abn: str) -> tuple[Finding, ...]:
        """Every cached finding for the ABN, ordered deterministically."""
        ...

    def save(self, abn: str, findings: Sequence[Finding]) -> None:
        """Upsert the findings for the ABN, keyed ``(abn, source, kind, value)``."""
        ...


class AbnRegistry(Protocol):
    """The business-register port: the ABN Lookup facts for one ABN.

    Raises ``AbnNotConfiguredError`` when no GUID is configured, ``TransientFetchError``
    when the service may be reached again, and ``AbnLookupError`` when the answer cannot be
    read. Implemented by ``adapters/abn_lookup.py``.
    """

    def details(self, abn: str) -> AbnDetails:
        """The ABR facts for one ABN. Never carries the GUID in a raised error."""
        ...


@dataclass(frozen=True)
class ResearchDeps:
    """The research use-case dependencies every stage and graph node receives."""

    client: LlmClient
    providers: ProviderRepository
    outlets: OutletReader
    pages: ResearchPageStore
    service_search: SearchSupportItems
    cache: FindingCache
    abn_registry: AbnRegistry | None = None
    ttl_days: int = RESEARCH_TTL_DAYS
    max_pages: int = MAX_PAGES
    max_rounds: int = MAX_ROUNDS
    mode: str = RESEARCH_MODE_FIXED
    max_agent_steps: int = DEFAULT_MAX_AGENT_STEPS
    tool_client: ToolCallingLlm | None = None
    today: Callable[[], date] = lambda: datetime.now(UTC).date()
    clock: Callable[[], float] = time.perf_counter
    token_prices: TokenPrices = None


def _merge_limit(existing: str | None, incoming: str | None) -> str | None:
    """The state reducer over ``limits_hit``: the first named limit wins, so a token budget
    hit during the parallel extraction is not overwritten by a later page/round limit."""
    return existing if existing is not None else incoming


def _merge_prices(
    existing: Sequence[ServicePriceGroup], incoming: Sequence[ServicePriceGroup]
) -> tuple[ServicePriceGroup, ...]:
    """The state reducer over ``prices``: one group per service, in service-key order, so
    an agent that prices a service twice (or a cached run adds none) keeps one group."""
    merged: dict[Service, ServicePriceGroup] = {}
    for group in [*existing, *incoming]:
        merged.setdefault(group.service, group)
    return tuple(merged[key] for key in sorted(merged, key=lambda service: service.value))


class ResearchState(TypedDict, total=False):
    """The state one research run travels with. Every value is JSON-plain enough for a
    checkpoint except ``page``, which the ``Send`` payload carries per task; the graph is
    never checkpointed, so holding the domain objects the stages return is safe."""

    query: str
    abn: str | None
    name: str | None
    refresh: bool
    status: str
    provider: Provider | None
    candidates: tuple[ResearchCandidate, ...]
    cached: bool
    findings: Annotated[list[Finding], merge_findings]
    pages: tuple[StoredPage, ...]
    new_pages: tuple[StoredPage, ...]
    html_by_url: Mapping[str, str]
    website_available: bool
    loop_rounds: int
    action: str
    flags: tuple[str, ...]
    services: tuple[Service, ...]
    prices: Annotated[tuple[ServicePriceGroup, ...], _merge_prices]
    limits_hit: Annotated[str | None, _merge_limit]
    dossier: Dossier | None
    page: StoredPage
    page_index: int
    """The 1-based position of ``page`` in the run's page list, sent with the ``Send``
    payload so the extract node's progress event can say "reading page n of m"."""
    page_total: int
    """How many pages the run is extracting this round, sent with the ``Send`` payload."""
    provider_error: str | None
    """Why the last choose-provider answer was refused (an option the question never
    offered); the conditional edge loops back to the resolve node on it, and the re-ask
    interrupt carries it as the payload's reason."""
    steps: Annotated[list[Step], operator.add]
    agent_messages: tuple[AgentMessage, ...]
    """The tool-calling transcript so far: compact tool results only, never page text."""
    agent_steps: int
    """How many agent model turns the run has taken."""
    agent_finished: bool
    """True once the model stopped asking for tools or the step ceiling was reached."""
    rejected_calls: Annotated[int, operator.add]
    """How many tool calls the guard rejected; they were never executed."""
    tool_calls: Annotated[list[ToolCallRecord], operator.add]
    """One dossier row per attempted tool call, accepted or rejected."""
    allowed_urls: tuple[str, ...]
    """The URLs the guard now admits: the pages a tool listed and the same-site links a
    read page returned."""


@dataclass(frozen=True)
class ResearchResult:
    """The outcome of one research request: a dossier, an ambiguous shortlist, or a
    not-on-register answer."""

    query: str
    status: str
    dossier: Dossier | None = None
    candidates: tuple[ResearchCandidate, ...] = ()


def _stage_step(
    deps: ResearchDeps,
    kind: str,
    started: float,
    input_summary: str,
    output_summary: str,
    *,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> Step:
    ms = max(0, round((deps.clock() - started) * 1000))
    return Step(
        kind,
        input_summary,
        output_summary,
        ms,
        input_tokens,
        output_tokens,
        token_cost(deps.token_prices, input_tokens or 0, output_tokens or 0)
        if input_tokens is not None or output_tokens is not None
        else None,
    )


@dataclass(frozen=True)
class ResolveStage:
    """The resolved provider (or shortlist), the cached findings when fresh, and the step."""

    status: str
    provider: Provider | None
    candidates: tuple[ResearchCandidate, ...]
    findings: tuple[Finding, ...]
    cached: bool
    step: Step


def resolve_stage(
    deps: ResearchDeps, *, abn: str | None, name: str | None, refresh: bool
) -> ResolveStage:
    """Resolve the query to one register provider, a shortlist, or nothing.

    Only the register is consulted: an ABN that is not on it, or a name that matches no
    register provider, is ``not_on_register``; several name matches are ``ambiguous`` with
    up to five candidates. Nothing is fetched for either. A fresh cache hit returns the
    cached findings and marks the run ``cached``.
    """
    started = deps.clock()
    text = (abn or name or "").strip()
    matches: tuple[Provider, ...]
    if abn is not None:
        matches = deps.providers.find_by_abns([abn.strip()])
    else:
        matches = deps.providers.find_by_normalised_name(normalise_name(text))
    if not matches:
        step = _stage_step(deps, "resolve_provider", started, f"query={text}", "not on register")
        return ResolveStage(ResearchStatus.NOT_ON_REGISTER, None, (), (), False, step)
    if len(matches) > 1:
        candidates = tuple(
            ResearchCandidate(
                provider.abn,
                provider.business_name,
                suburb=provider.head_office.suburb,
                state=provider.head_office.state,
            )
            for provider in matches[:5]
        )
        step = _stage_step(
            deps,
            "resolve_provider",
            started,
            f"query={text}",
            f"ambiguous: {len(candidates)} candidates",
        )
        return ResolveStage(ResearchStatus.AMBIGUOUS, None, candidates, (), False, step)
    provider = matches[0]
    cached = deps.cache.load(provider.abn)
    fresh = not refresh and findings_fresh(cached, deps.today(), deps.ttl_days)
    if fresh:
        step = _stage_step(
            deps, "resolve_provider", started, f"query={text}", f"cached: {len(cached)} findings"
        )
        return ResolveStage(ResearchStatus.RESEARCHED, provider, (), cached, True, step)
    step = _stage_step(
        deps, "resolve_provider", started, f"query={text}", f"resolved ABN {provider.abn}"
    )
    return ResolveStage(ResearchStatus.RESEARCHED, provider, (), (), False, step)


@dataclass(frozen=True)
class RegisterFactsStage:
    findings: tuple[Finding, ...]
    step: Step


def register_facts_stage(deps: ResearchDeps, provider: Provider) -> RegisterFactsStage:
    """Read the provider's outlets and turn the register rows into findings."""
    started = deps.clock()
    outlets = deps.outlets.outlets_for([provider.abn]).get(provider.abn, ())
    findings = register_findings(provider, outlets, deps.today())
    step = _stage_step(
        deps,
        "register_facts",
        started,
        f"ABN {provider.abn}",
        f"{len(findings)} register findings",
    )
    return RegisterFactsStage(findings, step)


@dataclass(frozen=True)
class AbnLookupStage:
    findings: tuple[Finding, ...]
    step: Step


def abn_lookup_stage(deps: ResearchDeps, abn: str, registry: AbnRegistry) -> AbnLookupStage:
    """The business-register facts for one ABN through the ``AbnRegistry`` port. A transient
    failure raises so the graph's RetryPolicy retries; the final attempt degrades to
    ``abn_unavailable_stage`` in the node instead of failing the whole run."""
    started = deps.clock()
    details = registry.details(abn)
    findings = abr_findings(details, deps.today())
    step = _stage_step(
        deps, "abn_lookup", started, f"ABN {abn}", f"{len(findings)} business-register findings"
    )
    return AbnLookupStage(findings, step)


def abn_not_configured_stage(deps: ResearchDeps, abn: str) -> AbnLookupStage:
    """The degraded result when no ABN Lookup GUID is configured: one not-configured
    finding, no request, everything else in the dossier untouched."""
    started = deps.clock()
    findings = (abr_not_configured_finding(abn, deps.today()),)
    step = _stage_step(
        deps, "abn_lookup", started, f"ABN {abn}", "business register not configured"
    )
    return AbnLookupStage(findings, step)


def abn_unavailable_stage(deps: ResearchDeps, abn: str) -> AbnLookupStage:
    """The degraded result after the business-register retries are spent (or its answer could
    not be read): one unavailable finding, everything else in the dossier untouched."""
    started = deps.clock()
    findings = (abr_unavailable_finding(abn, deps.today()),)
    step = _stage_step(deps, "abn_lookup", started, f"ABN {abn}", "business register unavailable")
    return AbnLookupStage(findings, step)


@dataclass(frozen=True)
class ListPagesStage:
    pages: tuple[StoredPage, ...]
    html_by_url: Mapping[str, str]
    website_available: bool
    step: Step


def list_pages_stage(deps: ResearchDeps, provider: Provider) -> ListPagesStage:
    """The provider's stored ``ok`` pages, or the live home page when none are stored.

    A provider with stored pages uses them as-is (no fetch). Otherwise the register website
    is fetched once through the polite fetcher; a transient failure raises so the fetch node
    can retry, a terminal failure leaves the website unavailable.
    """
    started = deps.clock()
    stored = deps.pages.stored_pages(provider.abn)
    if stored:
        pages = stored[: deps.max_pages]
        step = _stage_step(
            deps, "list_pages", started, f"ABN {provider.abn}", f"{len(pages)} stored pages"
        )
        return ListPagesStage(pages, {}, True, step)
    url = choose_website(provider.website, None)
    if url is None:
        step = _stage_step(deps, "list_pages", started, f"ABN {provider.abn}", "no website")
        return ListPagesStage((), {}, False, step)
    fetched = deps.pages.fetch_page(provider.abn, url)
    if fetched is None:
        step = _stage_step(
            deps, "list_pages", started, f"ABN {provider.abn}", "home page held no text"
        )
        return ListPagesStage((), {}, False, step)
    step = _stage_step(deps, "list_pages", started, f"ABN {provider.abn}", "fetched home page")
    return ListPagesStage((fetched.page,), {fetched.page.url: fetched.html}, True, step)


@dataclass(frozen=True)
class ExtractPageStage:
    findings: tuple[Finding, ...]
    step: Step
    budget_exhausted: bool = False
    failed: bool = False


def extract_page_stage(
    deps: ResearchDeps, provider: Provider, page: StoredPage
) -> ExtractPageStage:
    """Extract one page's services through the existing extraction pipeline, keeping only
    the claims whose quotes the stored page text supports as website findings."""
    started = deps.clock()
    try:
        extraction = extract_page_claims(deps.client, page)
    except BudgetExhausted:
        step = _stage_step(deps, "extract_page", started, page.url, "budget exhausted")
        return ExtractPageStage((), step, budget_exhausted=True)
    except (LlmError, PageExtractionFailed):
        step = _stage_step(deps, "extract_page", started, page.url, "page failed")
        return ExtractPageStage((), step, failed=True)
    observed_at = deps.today()
    findings = tuple(
        finding
        for page_claim in extraction.claims
        if (
            finding := website_finding(
                provider.abn,
                page_claim.url,
                page_claim.claim.service,
                page_claim.claim.evidence_quote,
                page.text,
                observed_at,
            )
        )
        is not None
    )
    step = _stage_step(
        deps,
        "extract_page",
        started,
        page.url,
        f"{len(findings)} website findings",
        input_tokens=extraction.input_tokens,
        output_tokens=extraction.output_tokens,
    )
    return ExtractPageStage(findings, step)


@dataclass(frozen=True)
class AssessStage:
    assessment: Assessment
    services_found: bool
    step: Step


def assess_stage(
    deps: ResearchDeps,
    *,
    findings: Sequence[Finding],
    website_available: bool,
    pages_fetched: int,
    loop_rounds: int,
) -> AssessStage:
    """Decide whether the evidence is enough or another round of pages is needed."""
    started = deps.clock()
    services = website_services(findings)
    decision = assess(
        services_found=bool(services),
        website_available=website_available,
        pages_fetched=pages_fetched,
        loop_rounds=loop_rounds,
        max_pages=deps.max_pages,
        max_rounds=deps.max_rounds,
    )
    output = (
        "fetch more pages" if decision.fetch_more else f"stop ({decision.limit_hit or 'enough'})"
    )
    step = _stage_step(
        deps, "assess", started, f"{pages_fetched} pages, {len(services)} services", output
    )
    return AssessStage(decision, bool(services), step)


@dataclass(frozen=True)
class PickMorePagesStage:
    pages: tuple[StoredPage, ...]
    html_by_url: Mapping[str, str]
    step: Step


def pick_more_pages_stage(
    deps: ResearchDeps,
    provider: Provider,
    *,
    pages: Sequence[StoredPage],
    html_by_url: Mapping[str, str],
) -> PickMorePagesStage:
    """Fetch up to the remaining page budget from the same-site links of the fetched HTML,
    preferring service-ish paths. A transient failure raises for the fetch node to retry."""
    started = deps.clock()
    existing = {page.url for page in pages}
    remaining = max(0, deps.max_pages - len(pages))
    chosen: list[str] = []
    for base_url, html in html_by_url.items():
        for link in candidate_links(html, base_url):
            if link not in existing and link not in chosen:
                chosen.append(link)
    fetched_pages: list[StoredPage] = []
    merged_html = dict(html_by_url)
    for url in chosen[:remaining]:
        fetched = deps.pages.fetch_page(provider.abn, url)
        if fetched is None:
            continue
        fetched_pages.append(fetched.page)
        merged_html[fetched.page.url] = fetched.html
    step = _stage_step(
        deps, "pick_more_pages", started, f"{len(chosen)} links", f"{len(fetched_pages)} fetched"
    )
    return PickMorePagesStage(tuple(fetched_pages), merged_html, step)


@dataclass(frozen=True)
class PriceContextStage:
    findings: tuple[Finding, ...]
    prices: tuple[ServicePriceGroup, ...]
    step: Step


def price_context_stage(
    deps: ResearchDeps, abn: str, services: Sequence[Service]
) -> PriceContextStage:
    """For each accepted service, the catalogue items the ticket-14 search matches, capped;
    the item numbers are recorded as catalogue findings."""
    started = deps.clock()
    observed_at = deps.today()
    groups: list[ServicePriceGroup] = []
    findings: list[Finding] = []
    for service in services:
        try:
            search = deps.service_search(entry_of(service).label)
        except InvalidQueryError:
            continue
        items = search.items[:MAX_SHOWN_SERVICE_MATCHES]
        groups.append(ServicePriceGroup(service, search.phrase, items, search.total))
        findings.extend(catalogue_finding(abn, item.item_number, observed_at) for item in items)
    step = _stage_step(
        deps,
        "price_context",
        started,
        f"{len(services)} services",
        f"{len(groups)} priced services, {len(findings)} catalogue items",
    )
    return PriceContextStage(tuple(findings), tuple(groups), step)


@dataclass(frozen=True)
class CrossCheckStage:
    flags: tuple[str, ...]
    services: tuple[Service, ...]
    step: Step


def cross_check_stage(
    deps: ResearchDeps, provider: Provider, findings: Sequence[Finding]
) -> CrossCheckStage:
    """Compute the neutral flags and the website-described services from the findings."""
    started = deps.clock()
    flags = cross_check_flags(provider, findings, deps.today())
    services = website_services(findings)
    step = _stage_step(
        deps, "cross_check", started, f"{len(findings)} findings", f"{len(flags)} flags"
    )
    return CrossCheckStage(flags, services, step)


@dataclass(frozen=True)
class SaveFindingsStage:
    saved: int
    step: Step


def save_findings_stage(
    deps: ResearchDeps, abn: str, findings: Sequence[Finding]
) -> SaveFindingsStage:
    """Upsert the run's findings into the cache. Idempotent: the same findings saved twice
    leave the same rows."""
    started = deps.clock()
    cacheable = [finding for finding in findings if finding.quote_is_cacheable()]
    deps.cache.save(abn, cacheable)
    step = _stage_step(
        deps, "save_findings", started, f"{len(findings)} findings", f"saved {len(cacheable)}"
    )
    return SaveFindingsStage(len(cacheable), step)


def compose_dossier_stage(deps: ResearchDeps, state: ResearchState) -> tuple[Dossier, Step]:
    """Assemble the dossier from the run's state."""
    started = deps.clock()
    provider = state["provider"]
    assert provider is not None, "compose runs only after a provider is resolved"
    dossier = compose_dossier(
        provider=provider,
        findings=state.get("findings", ()),
        flags=state.get("flags", ()),
        prices=state.get("prices", ()),
        limits_hit=state.get("limits_hit"),
        observed_at=deps.today(),
        mode=deps.mode,
        tool_calls=state.get("tool_calls", ()),
    )
    step = _stage_step(
        deps,
        "compose_dossier",
        started,
        f"{len(dossier.findings)} findings",
        f"{len(dossier.flags)} flags, {len(dossier.prices)} priced services",
    )
    return dossier, step


def compose_result(state: ResearchState) -> ResearchResult:
    """The API-facing result of one run, from the graph's final state."""
    return ResearchResult(
        query=state.get("query", ""),
        status=state.get("status", ResearchStatus.RESEARCHED),
        dossier=state.get("dossier"),
        candidates=state.get("candidates", ()),
    )


def website_unavailable_pages(deps: ResearchDeps, provider: Provider) -> ListPagesStage:
    """The degraded list-pages result after the fetch node's retries are exhausted: the
    website is unavailable, so no pages are extracted but the register facts still are."""
    started = deps.clock()
    step = _stage_step(deps, "list_pages", started, f"ABN {provider.abn}", "website unavailable")
    return ListPagesStage((), {}, False, step)


def no_more_pages(
    deps: ResearchDeps, pages: Sequence[StoredPage], html_by_url: Mapping[str, str]
) -> PickMorePagesStage:
    """The degraded pick-more-pages result after the fetch node's retries are exhausted:
    the pages gathered so far are kept and no new ones are fetched."""
    started = deps.clock()
    step = _stage_step(deps, "pick_more_pages", started, "fetch failed", "0 fetched")
    return PickMorePagesStage((), dict(html_by_url), step)

"""The research graph with fakes: the straight-through run, the bounded page loop, the
cache hit and refresh, the ``Send`` fan-out with its reducer, the fetch retry, the guard,
and the not-on-register / ambiguous short-circuits."""

import json
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path

import httpx
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from ndis.adapters.abn_lookup import AbnLookupRegistry
from ndis.adapters.graphs.research_graph import build_research_graph
from ndis.application.catalogue import ServiceSearchResult
from ndis.application.extraction import BudgetExhausted, LlmRequest, LlmResult
from ndis.application.research import (
    RESEARCH_RUN_CONFIG,
    FetchedPage,
    ResearchDeps,
    TransientFetchError,
    compose_result,
)
from ndis.domain.entities import AddressParts, Provider, RegistrationGroup
from ndis.domain.extraction import StoredPage, TokenBudget
from ndis.domain.research import (
    FLAG_ABN_NOT_ACTIVE,
    FLAG_NO_WEBSITE_EVIDENCE,
    LIMIT_MAX_ROUNDS,
    AbnDetails,
    Finding,
    FindingSource,
    ResearchStatus,
)
from tests.conftest import SEED_SUPPORT_ITEMS

TODAY = date(2026, 12, 14)
OT_QUOTE = "We provide occupational therapy to NDIS participants every day."
SPEECH_QUOTE = "Our speech pathology team supports children and adults."
NURSING_QUOTE = "Registered nurses deliver community nursing care at home."


def make_provider(abn: str = "10000000001", name: str = "Acme Care") -> Provider:
    return Provider(
        abn=abn,
        business_name=name,
        legal_name=name.upper(),
        head_office=AddressParts("WEST END", "QLD", "4101"),
        website="https://acme.example/",
        website_domain="acme.example",
        registration_status="Approved",
        registration_expires_on=date(2028, 1, 1),
        registration_groups=(RegistrationGroup("Therapeutic Supports"),),
        brisbane_area=True,
    )


def stored_page(provider_key: str, url: str, text: str) -> StoredPage:
    return StoredPage(provider_key, url, None, text)


class FakeProviders:
    def __init__(self, by_abn: Mapping[str, Provider], by_name: Mapping[str, tuple[Provider, ...]]):
        self._by_abn = dict(by_abn)
        self._by_name = dict(by_name)

    def find_by_abns(self, abns: Sequence[str]) -> tuple[Provider, ...]:
        return tuple(self._by_abn[abn] for abn in abns if abn in self._by_abn)

    def find_by_normalised_name(self, name: str) -> tuple[Provider, ...]:
        return self._by_name.get(name, ())


class FakeOutlets:
    def outlets_for(self, abns: Sequence[str]) -> Mapping[str, tuple[object, ...]]:
        return {abn: () for abn in abns}


class FakePages:
    """Stored pages plus a URL→page map for live fetches; ``fail_transient`` urls raise."""

    def __init__(
        self,
        stored: Mapping[str, tuple[StoredPage, ...]] | None = None,
        live: Mapping[str, tuple[str, str]] | None = None,
        fail_transient: set[str] | None = None,
        fail_times: int = 0,
    ) -> None:
        self._stored = dict(stored or {})
        self._live = dict(live or {})
        self._fail_transient = set(fail_transient or ())
        self._fail_times = fail_times
        self.fetch_calls = 0
        self.fetched: list[str] = []

    def stored_pages(self, provider_key: str) -> tuple[StoredPage, ...]:
        return self._stored.get(provider_key, ())

    def fetch_page(self, provider_key: str, url: str) -> FetchedPage | None:
        self.fetch_calls += 1
        self.fetched.append(url)
        if url in self._fail_transient and self.fetch_calls <= self._fail_times:
            raise TransientFetchError(f"{url} transient")
        if url in self._fail_transient and self._fail_times == 0:
            raise TransientFetchError(f"{url} transient")
        if url not in self._live:
            return None
        text, html = self._live[url]
        return FetchedPage(page=stored_page(provider_key, url, text), html=html)


class FakeCache:
    def __init__(self, loaded: Mapping[str, tuple[Finding, ...]] | None = None) -> None:
        self._loaded = dict(loaded or {})
        self.saved: dict[str, tuple[Finding, ...]] = {}

    def load(self, abn: str) -> tuple[Finding, ...]:
        return self._loaded.get(abn, ())

    def save(self, abn: str, findings: Sequence[Finding]) -> None:
        self.saved[abn] = tuple(findings)


class ScriptedClient:
    """Returns the claims whose page marker appears in the request; counts calls."""

    def __init__(
        self,
        claims_by_marker: Mapping[str, list[dict[str, object]]],
        error: Exception | None = None,
    ) -> None:
        self._claims = dict(claims_by_marker)
        self._error = error
        self.calls: list[LlmRequest] = []

    def complete(self, request: LlmRequest) -> LlmResult:
        self.calls.append(request)
        if self._error is not None:
            raise self._error
        for marker, claims in self._claims.items():
            if marker in request.user:
                return LlmResult(json.dumps({"claims": claims}), 20, 10)
        return LlmResult(json.dumps({"claims": []}), 20, 10)

    @property
    def budget(self) -> TokenBudget:
        return TokenBudget(0)


class FakeSearch:
    def __call__(self, phrase: str) -> ServiceSearchResult:
        return ServiceSearchResult(phrase, tuple(SEED_SUPPORT_ITEMS))


def active_details(
    abn: str = "10000000001", *, entity_name: str = "ACME CARE PTY LTD"
) -> AbnDetails:
    return AbnDetails(
        abn=abn,
        status="Active",
        status_effective_from=date(2000, 7, 1),
        entity_name=entity_name,
        entity_type="Australian Private Company",
        gst_from=date(2000, 7, 1),
        state="QLD",
        postcode="4010",
    )


class FakeAbnRegistry:
    """A business-register double: returns canned details, or raises on request.

    ``fail_times`` makes the first calls raise ``TransientFetchError`` (a flaky service);
    ``calls`` counts every ``details`` invocation so the retry cap and the not-configured
    short-circuit can be asserted.
    """

    def __init__(
        self,
        details: AbnDetails | None = None,
        *,
        error: Exception | None = None,
        fail_times: int = 0,
    ) -> None:
        self._details = details if details is not None else active_details()
        self._error = error
        self._fail_times = fail_times
        self.calls = 0

    def details(self, abn: str) -> AbnDetails:
        self.calls += 1
        if self._fail_times and self.calls <= self._fail_times:
            raise TransientFetchError("business register transient")
        if self._error is not None:
            raise self._error
        return self._details


def claim(service: str, quote: str, confidence: float = 1.0) -> dict[str, object]:
    return {"service": service, "evidence_quote": quote, "confidence": confidence}


def make_deps(
    providers: FakeProviders,
    pages: FakePages,
    client: ScriptedClient,
    cache: FakeCache | None = None,
    abn_registry: object | None = None,
) -> ResearchDeps:
    return ResearchDeps(
        client=client,
        providers=providers,  # type: ignore[arg-type]
        outlets=FakeOutlets(),  # type: ignore[arg-type]
        pages=pages,  # type: ignore[arg-type]
        service_search=FakeSearch(),  # type: ignore[arg-type]
        cache=cache or FakeCache(),  # type: ignore[arg-type]
        abn_registry=abn_registry,  # type: ignore[arg-type]
        today=lambda: TODAY,
    )


def run(deps: ResearchDeps, *, abn: str | None = None, name: str | None = None, refresh=False):
    graph = build_research_graph(deps)
    final = graph.invoke(
        {"query": abn or name or "", "abn": abn, "name": name, "refresh": refresh},
        RESEARCH_RUN_CONFIG,
    )
    return compose_result(final), final


def test_one_page_with_services_straight_through() -> None:
    provider = make_provider()
    page = stored_page(provider.abn, "https://acme.example/", OT_QUOTE)
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(stored={provider.abn: (page,)})
    client = ScriptedClient({OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)]})
    result, final = run(make_deps(providers, pages, client), abn=provider.abn)
    assert result.status == ResearchStatus.RESEARCHED
    dossier = result.dossier
    assert dossier is not None
    assert [service.value for service in dossier.services] == ["occupational_therapy"]
    assert dossier.caveat is not None
    assert pages.fetch_calls == 0  # stored pages, no live fetch
    assert [step.kind for step in final["steps"]].count("extract_page") == 1


def test_home_page_with_no_services_runs_one_loop_round_then_succeeds() -> None:
    provider = make_provider()
    home = "https://acme.example/"
    services = "https://acme.example/services"
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(
        live={
            home: ("Welcome to Acme Care.", '<a href="/services">Services</a>'),
            services: (OT_QUOTE, "<p>services</p>"),
        }
    )
    client = ScriptedClient({OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)]})
    result, final = run(make_deps(providers, pages, client), abn=provider.abn)
    assert result.dossier is not None
    assert result.dossier.services
    assert result.dossier.limits_hit is None
    assert final["loop_rounds"] == 1
    assert pages.fetch_calls == 2


def test_site_with_no_services_stops_after_two_rounds_naming_the_limit() -> None:
    provider = make_provider()
    home = "https://acme.example/"
    links = {
        "https://acme.example/services": "<p>our services page</p>",
        "https://acme.example/about": "<p>about us</p>",
        "https://acme.example/contact": "<p>contact us</p>",
    }
    html = "".join(f'<a href="{url}">{url}</a>' for url in links)
    live = {home: ("Welcome.", html), **{url: (text, text) for url, text in links.items()}}
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(live=live)
    client = ScriptedClient({})  # no page ever yields a service
    result, final = run(make_deps(providers, pages, client), abn=provider.abn)
    assert result.dossier is not None
    assert result.dossier.services == ()
    assert result.dossier.limits_hit == LIMIT_MAX_ROUNDS
    assert final["loop_rounds"] == 2


def test_cached_provider_fetches_nothing_and_calls_no_model() -> None:
    provider = make_provider()
    cached = (
        Finding(
            provider.abn,
            FindingSource.WEBSITE,
            "service",
            "occupational_therapy",
            TODAY,
            quote=OT_QUOTE,
            url="https://acme.example/",
        ),
    )
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages()
    client = ScriptedClient({})
    cache = FakeCache({provider.abn: cached})
    result, final = run(make_deps(providers, pages, client, cache), abn=provider.abn)
    assert result.dossier is not None
    assert [s.value for s in result.dossier.services] == ["occupational_therapy"]
    assert pages.fetch_calls == 0
    assert client.calls == []
    assert cache.saved == {}  # a cached run is not written back


def test_refresh_bypasses_a_fresh_cache() -> None:
    provider = make_provider()
    page = stored_page(provider.abn, "https://acme.example/", OT_QUOTE)
    cached = (Finding(provider.abn, FindingSource.REGISTER, "status", "Approved", TODAY),)
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(stored={provider.abn: (page,)})
    client = ScriptedClient({OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)]})
    cache = FakeCache({provider.abn: cached})
    result, _ = run(make_deps(providers, pages, client, cache), abn=provider.abn, refresh=True)
    assert client.calls  # the model ran
    assert cache.saved  # and the findings were written back


def test_send_fans_out_one_extract_per_page_and_merges_duplicates() -> None:
    provider = make_provider()
    pages_by_url = {
        "https://acme.example/": OT_QUOTE,
        "https://acme.example/services": OT_QUOTE,
        "https://acme.example/about": SPEECH_QUOTE,
        "https://acme.example/team": NURSING_QUOTE,
    }
    stored = tuple(stored_page(provider.abn, url, text) for url, text in pages_by_url.items())
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(stored={provider.abn: stored})
    client = ScriptedClient(
        {
            OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)],
            SPEECH_QUOTE: [claim("speech_pathology", SPEECH_QUOTE)],
            NURSING_QUOTE: [claim("nursing", NURSING_QUOTE)],
        }
    )
    result, final = run(make_deps(providers, pages, client), abn=provider.abn)
    assert [step.kind for step in final["steps"]].count("extract_page") == 4
    assert len(client.calls) == 4
    assert result.dossier is not None
    assert sorted(s.value for s in result.dossier.services) == [
        "nursing",
        "occupational_therapy",
        "speech_pathology",
    ]


def test_fetch_fails_once_then_succeeds_is_retried() -> None:
    provider = make_provider()
    home = "https://acme.example/"
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(
        live={home: (OT_QUOTE, "<p>services</p>")},
        fail_transient={home},
        fail_times=1,
    )
    client = ScriptedClient({OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)]})
    result, _ = run(make_deps(providers, pages, client), abn=provider.abn)
    assert pages.fetch_calls == 2  # one transient failure, one retry
    assert result.dossier is not None
    assert result.dossier.services


def test_token_budget_exhaustion_names_the_limit() -> None:
    provider = make_provider()
    page = stored_page(provider.abn, "https://acme.example/", OT_QUOTE)
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(stored={provider.abn: (page,)})
    client = ScriptedClient({}, error=BudgetExhausted("spent"))
    result, _ = run(make_deps(providers, pages, client), abn=provider.abn)
    assert result.dossier is not None
    assert result.dossier.limits_hit == "token_budget"
    assert any(f.kind == "status" for f in result.dossier.findings)


def test_persistent_fetch_failure_degrades_with_register_facts() -> None:
    provider = make_provider()
    home = "https://acme.example/"
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(fail_transient={home}, fail_times=0)
    client = ScriptedClient({})
    result, _ = run(make_deps(providers, pages, client), abn=provider.abn)
    assert pages.fetch_calls == 3  # the retry cap, then the degrade
    dossier = result.dossier
    assert dossier is not None
    assert FLAG_NO_WEBSITE_EVIDENCE in dossier.flags
    # The register facts still came back.
    assert any(f.kind == "status" and f.value == "Approved" for f in dossier.findings)
    assert any(f.kind == "registration_group" for f in dossier.findings)


def test_a_fabricated_quote_never_reaches_the_dossier_or_cache() -> None:
    provider = make_provider()
    page = stored_page(provider.abn, "https://acme.example/", "A short page with no claims.")
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(stored={provider.abn: (page,)})
    client = ScriptedClient(
        {
            "A short page": [
                claim("nursing", "Registered nurses deliver community nursing care at home.")
            ]
        }
    )
    cache = FakeCache()
    result, _ = run(make_deps(providers, pages, client, cache), abn=provider.abn)
    assert result.dossier is not None
    assert result.dossier.services == ()
    assert all(f.source is not FindingSource.WEBSITE for f in cache.saved.get(provider.abn, ()))


def test_not_on_register_fetches_nothing() -> None:
    providers = FakeProviders({}, {})
    pages = FakePages()
    client = ScriptedClient({})
    result, _ = run(make_deps(providers, pages, client), abn="99999999999")
    assert result.status == ResearchStatus.NOT_ON_REGISTER
    assert result.dossier is None
    assert pages.fetch_calls == 0
    assert client.calls == []


def test_an_ambiguous_name_pauses_inside_the_graph_and_the_choice_resumes_it() -> None:
    a = make_provider("10000000001", "Acme Care")
    b = make_provider("10000000002", "Acme Care Support")
    providers = FakeProviders({a.abn: a, b.abn: b}, {"acme care": (a, b)})
    pages = FakePages(stored={a.abn: (stored_page(a.abn, "https://acme.example/", OT_QUOTE),)})
    client = ScriptedClient({OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)]})
    # A standalone pause needs its own checkpointer to resume against; the chat graph
    # embeds this graph with ``checkpointer=False`` and resumes it through the parent's
    # (covered by the chat-graph tests).
    graph = build_research_graph(make_deps(providers, pages, client), checkpointer=InMemorySaver())
    config = RESEARCH_RUN_CONFIG | {"configurable": {"thread_id": "t1"}}
    first = graph.invoke({"query": "acme care", "name": "acme care"}, config)
    assert "__interrupt__" in first
    payload = first["__interrupt__"][0].value
    assert payload["kind"] == "choose_provider"
    assert payload["options"] == [
        {"id": "10000000001", "label": "Acme Care (10000000001) — WEST END, QLD"},
        {"id": "10000000002", "label": "Acme Care Support (10000000002) — WEST END, QLD"},
    ]
    assert pages.fetch_calls == 0 and client.calls == []
    final = graph.invoke(Command(resume="10000000001"), config)
    result = compose_result(final)
    assert result.status == ResearchStatus.RESEARCHED
    assert result.dossier is not None and result.dossier.abn == a.abn
    assert pages.fetch_calls == 0  # the chosen provider's stored pages, no live fetch


def test_an_invalid_choice_reasks_and_a_valid_one_succeeds() -> None:
    a = make_provider("10000000001", "Acme Care")
    b = make_provider("10000000002", "Acme Care Support")
    providers = FakeProviders({a.abn: a, b.abn: b}, {"acme care": (a, b)})
    page = stored_page(b.abn, "https://acme.example/", SPEECH_QUOTE)
    pages = FakePages(stored={b.abn: (page,)})
    client = ScriptedClient({SPEECH_QUOTE: [claim("speech_therapy", SPEECH_QUOTE)]})
    graph = build_research_graph(make_deps(providers, pages, client), checkpointer=InMemorySaver())
    config = RESEARCH_RUN_CONFIG | {"configurable": {"thread_id": "t1"}}
    graph.invoke({"query": "acme care", "name": "acme care"}, config)
    second = graph.invoke(Command(resume="99999999999"), config)
    payload = second["__interrupt__"][0].value
    assert payload["reason"] == "invalid_option"
    final = graph.invoke(Command(resume=b.abn), config)
    result = compose_result(final)
    assert result.status == ResearchStatus.RESEARCHED
    assert result.dossier is not None and result.dossier.abn == b.abn
    assert pages.fetch_calls == 0 and len(client.calls) == 1


def test_cache_receives_no_quote_over_400_chars_and_no_page_text() -> None:
    provider = make_provider()
    long_text = OT_QUOTE + " " + ("filler sentence about our services. " * 40)
    page = stored_page(provider.abn, "https://acme.example/", long_text)
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(stored={provider.abn: (page,)})
    client = ScriptedClient({OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)]})
    cache = FakeCache()
    run(make_deps(providers, pages, client, cache), abn=provider.abn)
    saved = cache.saved[provider.abn]
    for finding in saved:
        assert finding.quote is None or len(finding.quote) <= 400
        for field in (finding.value, finding.quote or "", finding.url or ""):
            assert "filler sentence about our services" not in field


class _CountingAbnTransport:
    """A MockTransport handler that records every request; the not-configured path sends none."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, text="callback({})")


def test_all_three_sources_run_and_their_findings_are_present() -> None:
    provider = make_provider()
    page = stored_page(provider.abn, "https://acme.example/", OT_QUOTE)
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(stored={provider.abn: (page,)})
    client = ScriptedClient({OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)]})
    registry = FakeAbnRegistry(active_details())
    result, final = run(
        make_deps(providers, pages, client, abn_registry=registry), abn=provider.abn
    )
    dossier = result.dossier
    assert dossier is not None
    sources = {finding.source for finding in dossier.findings}
    assert {FindingSource.REGISTER, FindingSource.WEBSITE, FindingSource.ABR} <= sources
    kinds = [step.kind for step in final["steps"]]
    # The three sources run once each, in the one sources super-step.
    assert kinds.count("register_facts") == 1
    assert kinds.count("abn_lookup") == 1
    assert kinds.count("list_pages") == 1
    assert registry.calls == 1  # one call per research run


def test_a_business_register_timeout_degrades_without_touching_the_other_sources() -> None:
    provider = make_provider()
    page = stored_page(provider.abn, "https://acme.example/", OT_QUOTE)
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(stored={provider.abn: (page,)})
    client = ScriptedClient({OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)]})
    registry = FakeAbnRegistry(error=TransientFetchError("business register down"))
    result, _ = run(make_deps(providers, pages, client, abn_registry=registry), abn=provider.abn)
    dossier = result.dossier
    assert dossier is not None
    assert registry.calls == 3  # the retry cap, then the degrade
    assert any(
        finding.source is FindingSource.ABR and finding.kind == "abr_unavailable"
        for finding in dossier.findings
    )
    # The register and website findings are untouched, and no misleading flag appears.
    assert [service.value for service in dossier.services] == ["occupational_therapy"]
    assert any(
        finding.kind == "status" and finding.value == "Approved" for finding in dossier.findings
    )
    assert FLAG_NO_WEBSITE_EVIDENCE not in dossier.flags
    assert FLAG_ABN_NOT_ACTIVE not in dossier.flags


def test_the_business_register_retries_a_transient_failure_once_then_succeeds() -> None:
    provider = make_provider()
    page = stored_page(provider.abn, "https://acme.example/", OT_QUOTE)
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(stored={provider.abn: (page,)})
    client = ScriptedClient({OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)]})
    registry = FakeAbnRegistry(active_details(), fail_times=1)
    result, _ = run(make_deps(providers, pages, client, abn_registry=registry), abn=provider.abn)
    dossier = result.dossier
    assert dossier is not None
    assert registry.calls == 2  # one transient failure, one retry
    assert any(
        finding.source is FindingSource.ABR and finding.kind == "abn_status"
        for finding in dossier.findings
    )


def test_without_the_guid_no_request_is_made_and_not_configured_is_written() -> None:
    provider = make_provider()
    page = stored_page(provider.abn, "https://acme.example/", OT_QUOTE)
    providers = FakeProviders({provider.abn: provider}, {})
    pages = FakePages(stored={provider.abn: (page,)})
    client = ScriptedClient({OT_QUOTE: [claim("occupational_therapy", OT_QUOTE)]})
    transport = _CountingAbnTransport()
    registry = AbnLookupRegistry(guid="", transport=httpx.MockTransport(transport))
    result, _ = run(make_deps(providers, pages, client, abn_registry=registry), abn=provider.abn)
    dossier = result.dossier
    assert dossier is not None
    assert transport.requests == []  # the empty GUID short-circuits before any HTTP call
    assert any(
        finding.source is FindingSource.ABR and finding.kind == "abr_not_configured"
        for finding in dossier.findings
    )
    assert any(
        finding.kind == "status" and finding.value == "Approved" for finding in dossier.findings
    )


def test_the_committed_diagram_matches_the_graph() -> None:
    """The diagram committed at docs/graphs/research_graph.md is the one the code builds."""
    committed = Path(__file__).resolve().parents[1] / "docs" / "graphs" / "research_graph.md"
    text = committed.read_text(encoding="utf-8")
    start = text.index("```mermaid\n") + len("```mermaid\n")
    end = text.index("\n```", start)
    deps = ResearchDeps(
        client=_NoCalls(),
        providers=_NoCalls(),
        outlets=_NoCalls(),
        pages=_NoCalls(),
        service_search=_NoCalls(),
        cache=_NoCalls(),
    )
    assert text[start:end] == build_research_graph(deps).get_graph().draw_mermaid()


class _NoCalls:
    """A dependency stand-in for building the diagram: no node runs, so a call is a bug."""

    def __call__(self, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("building the diagram runs no node")

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"building the diagram runs no node ({name!r} was read)")

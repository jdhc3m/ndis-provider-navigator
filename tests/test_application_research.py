"""The research stages directly: resolution, page listing, per-page extraction and its
failure modes, price context, cross-check, saving and composition."""

import json
from collections.abc import Mapping, Sequence
from datetime import date

from ndis.application.catalogue import InvalidQueryError, ServiceSearchResult
from ndis.application.extraction import BudgetExhausted, LlmError, LlmRequest, LlmResult
from ndis.application.research import (
    ResearchDeps,
    assess_stage,
    compose_result,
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
from ndis.domain.entities import AddressParts, Outlet, Provider, RegistrationGroup
from ndis.domain.extraction import StoredPage, TokenBudget
from ndis.domain.research import (
    LIMIT_MAX_ROUNDS,
    MAX_ROUNDS,
    Finding,
    FindingSource,
    ResearchStatus,
    ServicePriceGroup,
)
from ndis.domain.taxonomy import Service
from tests.conftest import SEED_SUPPORT_ITEMS

TODAY = date(2026, 12, 14)
OT_QUOTE = "We provide occupational therapy to NDIS participants every day."


def provider(abn: str = "10000000001", name: str = "Acme Care") -> Provider:
    return Provider(
        abn,
        name,
        name.upper(),
        AddressParts("WEST END", "QLD", "4101"),
        "https://acme.example/",
        "acme.example",
        "Approved",
        date(2028, 1, 1),
        (RegistrationGroup("Therapeutic Supports"),),
        True,
    )


class FakeProviders:
    def __init__(self, by_abn: Mapping[str, Provider], by_name: Mapping[str, tuple[Provider, ...]]):
        self._by_abn = dict(by_abn)
        self._by_name = dict(by_name)

    def find_by_abns(self, abns: Sequence[str]) -> tuple[Provider, ...]:
        return tuple(self._by_abn[abn] for abn in abns if abn in self._by_abn)

    def find_by_normalised_name(self, name: str) -> tuple[Provider, ...]:
        return self._by_name.get(name, ())


class FakeOutlets:
    def __init__(self, outlets: Mapping[str, tuple[Outlet, ...]] | None = None) -> None:
        self._outlets = dict(outlets or {})

    def outlets_for(self, abns: Sequence[str]) -> Mapping[str, tuple[Outlet, ...]]:
        return {abn: self._outlets.get(abn, ()) for abn in abns}


class FakePages:
    def __init__(self, stored=(), live=None) -> None:
        self._stored = tuple(stored)
        self._live = dict(live or {})
        self.fetch_calls = 0

    def stored_pages(self, provider_key: str) -> tuple[StoredPage, ...]:
        return self._stored

    def fetch_page(self, provider_key: str, url: str):
        self.fetch_calls += 1
        if url not in self._live:
            return None
        from ndis.application.research import FetchedPage

        text, html = self._live[url]
        return FetchedPage(StoredPage(provider_key, url, None, text), html)


class FakeCache:
    def __init__(self) -> None:
        self.saved: tuple[Finding, ...] = ()

    def load(self, abn: str) -> tuple[Finding, ...]:
        return ()

    def save(self, abn: str, findings: Sequence[Finding]) -> None:
        self.saved = tuple(findings)


class ScriptedClient:
    def __init__(self, payload: str | None = None, error: Exception | None = None) -> None:
        self._payload = payload
        self._error = error
        self.calls = 0

    def complete(self, request: LlmRequest) -> LlmResult:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return LlmResult(self._payload or json.dumps({"claims": []}), 5, 5)

    @property
    def budget(self) -> TokenBudget:
        return TokenBudget(0)


class FakeSearch:
    def __init__(self, items=None, error: Exception | None = None) -> None:
        self._items = items if items is not None else tuple(SEED_SUPPORT_ITEMS)
        self._error = error
        self.phrases: list[str] = []

    def __call__(self, phrase: str) -> ServiceSearchResult:
        self.phrases.append(phrase)
        if self._error is not None:
            raise self._error
        return ServiceSearchResult(phrase, tuple(self._items))


def deps(**overrides: object) -> ResearchDeps:
    base: dict[str, object] = {
        "client": ScriptedClient(),
        "providers": FakeProviders({}, {}),
        "outlets": FakeOutlets(),
        "pages": FakePages(),
        "service_search": FakeSearch(),
        "cache": FakeCache(),
        "today": lambda: TODAY,
    }
    base.update(overrides)
    return ResearchDeps(**base)  # type: ignore[arg-type]


# --- resolve ---------------------------------------------------------------------------------


def test_resolve_not_on_register() -> None:
    stage = resolve_stage(deps(), abn="99999999999", name=None, refresh=False)
    assert stage.status == ResearchStatus.NOT_ON_REGISTER
    assert stage.provider is None and stage.candidates == ()


def test_resolve_ambiguous_limits_candidates() -> None:
    matches = tuple(provider(f"1000000000{i}", f"Acme {i}") for i in range(1, 8))
    stage = resolve_stage(
        deps(providers=FakeProviders({}, {"acme": matches})), abn=None, name="acme", refresh=False
    )
    assert stage.status == ResearchStatus.AMBIGUOUS
    assert len(stage.candidates) == 5


def test_resolve_cached_when_fresh() -> None:
    cached = (Finding("10000000001", FindingSource.REGISTER, "status", "Approved", TODAY),)

    class Cache(FakeCache):
        def load(self, abn: str) -> tuple[Finding, ...]:
            return cached

    stage = resolve_stage(
        deps(providers=FakeProviders({"10000000001": provider()}, {}), cache=Cache()),
        abn="10000000001",
        name=None,
        refresh=False,
    )
    assert stage.cached and stage.findings == cached


def test_resolve_refresh_ignores_cache() -> None:
    class Cache(FakeCache):
        def load(self, abn: str) -> tuple[Finding, ...]:
            return (Finding("10000000001", FindingSource.REGISTER, "status", "Approved", TODAY),)

    stage = resolve_stage(
        deps(providers=FakeProviders({"10000000001": provider()}, {}), cache=Cache()),
        abn="10000000001",
        name=None,
        refresh=True,
    )
    assert not stage.cached and stage.findings == ()


# --- register facts / list pages -------------------------------------------------------------


def test_register_facts_stage_reads_outlets() -> None:
    outlets = (
        Outlet(
            "10000000001",
            None,
            "1 Boundary St, WEST END, QLD, 4101, AU",
            AddressParts("WEST END", "QLD", "4101"),
            None,
            True,
        ),
    )
    stage = register_facts_stage(deps(outlets=FakeOutlets({"10000000001": outlets})), provider())
    assert any(finding.kind == "outlet" for finding in stage.findings)


def test_list_pages_prefers_stored_pages() -> None:
    page = StoredPage("10000000001", "https://acme.example/", None, "text")
    stage = list_pages_stage(deps(pages=FakePages(stored=(page,))), provider())
    assert stage.pages == (page,) and stage.website_available
    assert stage.html_by_url == {}


def test_list_pages_without_a_website() -> None:
    p = Provider(
        "10000000001",
        "Acme",
        "ACME",
        AddressParts(),
        None,
        None,
        "Approved",
        date(2028, 1, 1),
        (),
        True,
    )
    stage = list_pages_stage(deps(), p)
    assert stage.pages == () and not stage.website_available


def test_list_pages_fetches_the_home_page() -> None:
    pages = FakePages(live={"https://acme.example/": ("Welcome.", "<p>home</p>")})
    stage = list_pages_stage(deps(pages=pages), provider())
    assert stage.website_available and len(stage.pages) == 1
    assert stage.html_by_url == {"https://acme.example/": "<p>home</p>"}


# --- extract page ----------------------------------------------------------------------------


def test_extract_page_keeps_only_supported_quotes() -> None:
    page = StoredPage("10000000001", "https://acme.example/", None, OT_QUOTE)
    payload = json.dumps(
        {
            "claims": [
                {"service": "occupational_therapy", "evidence_quote": OT_QUOTE, "confidence": 1.0}
            ]
        }
    )
    stage = extract_page_stage(deps(client=ScriptedClient(payload)), provider(), page)
    assert [finding.value for finding in stage.findings] == ["occupational_therapy"]
    assert stage.step.input_tokens == 5


def test_extract_page_budget_exhausted() -> None:
    page = StoredPage("10000000001", "u", None, OT_QUOTE)
    stage = extract_page_stage(
        deps(client=ScriptedClient(error=BudgetExhausted("spent"))), provider(), page
    )
    assert stage.budget_exhausted and not stage.findings


def test_extract_page_llm_error() -> None:
    page = StoredPage("10000000001", "u", None, OT_QUOTE)
    stage = extract_page_stage(
        deps(client=ScriptedClient(error=LlmError("down"))), provider(), page
    )
    assert stage.failed and not stage.findings


def test_extract_page_unusable_answer() -> None:
    page = StoredPage("10000000001", "u", None, OT_QUOTE)
    stage = extract_page_stage(deps(client=ScriptedClient("not json")), provider(), page)
    assert stage.failed and not stage.findings


# --- price context / cross check / save ------------------------------------------------------


def test_price_context_records_items_and_caps() -> None:
    stage = price_context_stage(deps(), "10000000001", [Service.OCCUPATIONAL_THERAPY])
    assert len(stage.prices) == 1
    group = stage.prices[0]
    assert isinstance(group, ServicePriceGroup)
    assert group.phrase == "Occupational therapy"
    assert len(stage.findings) == len(group.items)


def test_price_context_skips_an_invalid_phrase() -> None:
    stage = price_context_stage(
        deps(service_search=FakeSearch(error=InvalidQueryError("bad"))),
        "10000000001",
        [Service.NURSING],
    )
    assert stage.prices == () and stage.findings == ()


def test_cross_check_stage_computes_flags() -> None:
    findings = (
        Finding(
            "10000000001",
            FindingSource.WEBSITE,
            "service",
            "plan_management",
            TODAY,
            quote=OT_QUOTE,
            url="https://acme.example/",
        ),
    )
    stage = cross_check_stage(deps(), provider(), findings)
    assert any("Plan management" in flag for flag in stage.flags)
    assert stage.services == (Service.PLAN_MANAGEMENT,)


def test_save_findings_filters_uncacheable_quotes() -> None:
    cache = FakeCache()
    good = Finding(
        "10000000001",
        FindingSource.WEBSITE,
        "service",
        "nursing",
        TODAY,
        quote="Registered nurses deliver community nursing care at home.",
        url="u",
    )
    bad = Finding(
        "10000000001",
        FindingSource.WEBSITE,
        "service",
        "transport",
        TODAY,
        quote="x" * 500,
        url="u",
    )
    stage = save_findings_stage(deps(cache=cache), "10000000001", [good, bad])
    assert stage.saved == 1
    assert cache.saved == (good,)


# --- degraded helpers / assess / compose -----------------------------------------------------


def test_website_unavailable_pages_helper() -> None:
    stage = website_unavailable_pages(deps(), provider())
    assert stage.pages == () and not stage.website_available


def test_no_more_pages_helper() -> None:
    stage = no_more_pages(deps(), (), {"u": "<html></html>"})
    assert stage.pages == () and stage.html_by_url == {"u": "<html></html>"}


def test_pick_more_pages_fetches_from_html() -> None:
    pages = FakePages(live={"https://acme.example/services": ("OT", "<p>ot</p>")})
    stage = pick_more_pages_stage(
        deps(pages=pages),
        provider(),
        pages=(),
        html_by_url={"https://acme.example/": '<a href="/services">S</a>'},
    )
    assert [page.url for page in stage.pages] == ["https://acme.example/services"]


def test_assess_stage_reports_the_limit() -> None:
    stage = assess_stage(
        deps(), findings=(), website_available=True, pages_fetched=1, loop_rounds=MAX_ROUNDS
    )
    assert not stage.assessment.fetch_more
    assert stage.assessment.limit_hit == LIMIT_MAX_ROUNDS


def test_compose_result_reads_the_state() -> None:
    result = compose_result({"query": "x", "status": ResearchStatus.NOT_ON_REGISTER})
    assert result.status == ResearchStatus.NOT_ON_REGISTER
    assert result.dossier is None and result.candidates == ()

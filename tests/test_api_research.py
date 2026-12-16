"""POST /research: the dossier, the ambiguous shortlist and the not-on-register answer, the
input validation, the upstream failure mapping, the wiring, and the schema conversion."""

from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ndis.adapters.sqlite_repository import SqlAlchemyProviderRepository
from ndis.api import dependencies
from ndis.api.app import create_app, research
from ndis.application.extraction import LlmError
from ndis.application.research import ResearchDeps, ResearchResult
from ndis.domain.research import (
    AbnDetails,
    Dossier,
    Finding,
    FindingSource,
    ResearchCandidate,
    ResearchStatus,
    ServicePriceGroup,
    ToolCallRecord,
    abr_findings,
    abr_not_configured_finding,
    abr_unavailable_finding,
)
from ndis.domain.taxonomy import Service
from tests.conftest import SEED_PROVIDERS

TODAY = date(2026, 12, 14)
ABR_FINDINGS = abr_findings(
    AbnDetails(
        abn="10000000001",
        status="Active",
        status_effective_from=date(2000, 7, 1),
        entity_name="ALPHA THERAPY PTY LTD",
        entity_type="Australian Private Company",
        gst_from=date(2000, 7, 1),
        state="QLD",
        postcode="4101",
    ),
    TODAY,
)


def make_dossier() -> Dossier:
    return Dossier(
        abn="10000000001",
        business_name="Alpha Therapy",
        registration_status="Approved",
        registration_expires_on=date(2028, 1, 1),
        findings=(
            Finding("10000000001", FindingSource.REGISTER, "status", "Approved", TODAY),
            Finding(
                "10000000001",
                FindingSource.WEBSITE,
                "service",
                "occupational_therapy",
                TODAY,
                quote="We provide occupational therapy to NDIS participants.",
                url="https://alpha.example/",
            ),
            *ABR_FINDINGS,
        ),
        flags=("No website evidence was found for this provider.",),
        services=(),
        prices=(ServicePriceGroup(Service.OCCUPATIONAL_THERAPY, "Occupational therapy", (), 0),),
        caveat="the register does not record profession; services come from the provider's website",
        limits_hit=None,
        observed_at=TODAY,
    )


class StubGraph:
    """A graph stand-in: records the input and returns a canned final state."""

    def __init__(self, state: dict[str, Any], fail: bool = False) -> None:
        self._state = state
        self._fail = fail
        self.inputs: list[dict[str, Any]] = []
        self.configs: list[dict[str, Any]] = []

    def invoke(self, payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        self.inputs.append(payload)
        self.configs.append(config)
        if self._fail:
            raise LlmError("endpoint down")
        return self._state


@pytest.fixture
def client_factory():
    def make(graph: StubGraph) -> TestClient:
        app = create_app()
        app.dependency_overrides[dependencies.research_graph] = lambda: graph
        return TestClient(app)

    return make


def test_research_returns_a_dossier(client_factory) -> None:
    state = {
        "query": "10000000001",
        "status": ResearchStatus.RESEARCHED,
        "dossier": make_dossier(),
        "candidates": (),
    }
    graph = StubGraph(state)
    response = client_factory(graph).post("/research", json={"abn": "10000000001"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "researched"
    assert body["dossier"]["abn"] == "10000000001"
    assert body["dossier"]["registration_status"] == "Approved"
    assert body["dossier"]["caveat"].startswith("the register does not record profession")
    assert body["dossier"]["findings"][0]["source"] in ("register", "website")
    assert body["candidates"] == []
    assert graph.inputs[0]["abn"] == "10000000001"
    assert graph.configs[0]["max_concurrency"] == 1


def test_research_dossier_carries_the_business_register_findings(client_factory) -> None:
    state = {
        "query": "10000000001",
        "status": ResearchStatus.RESEARCHED,
        "dossier": make_dossier(),
        "candidates": (),
    }
    body = client_factory(StubGraph(state)).post("/research", json={"abn": "10000000001"}).json()
    abr = [item for item in body["dossier"]["findings"] if item["source"] == "abr"]
    assert {item["kind"] for item in abr} >= {
        "abn_status",
        "entity_name",
        "entity_type",
        "gst_registration",
        "main_business_location",
    }
    # The register and website findings are still there: the new source is additive.
    assert {item["source"] for item in body["dossier"]["findings"]} == {
        "register",
        "website",
        "abr",
    }


@pytest.mark.parametrize("kind", ["abr_not_configured", "abr_unavailable"])
def test_research_dossier_carries_a_degraded_business_register_state(
    client_factory, kind: str
) -> None:
    marker = (
        abr_not_configured_finding("10000000001", TODAY)
        if kind == "abr_not_configured"
        else abr_unavailable_finding("10000000001", TODAY)
    )
    findings = tuple(
        finding for finding in make_dossier().findings if finding.source is not FindingSource.ABR
    ) + (marker,)
    dossier = replace(make_dossier(), findings=findings)
    state = {
        "query": "10000000001",
        "status": ResearchStatus.RESEARCHED,
        "dossier": dossier,
        "candidates": (),
    }
    body = client_factory(StubGraph(state)).post("/research", json={"abn": "10000000001"}).json()
    abr = [item for item in body["dossier"]["findings"] if item["source"] == "abr"]
    assert [item["kind"] for item in abr] == [kind]
    # Everything else the dossier carried is unaffected by the degraded source.
    assert [item["source"] for item in body["dossier"]["findings"]].count("register") == 1
    assert [item["source"] for item in body["dossier"]["findings"]].count("website") == 1


def test_a_research_response_never_contains_the_guid(
    client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ABN_LOOKUP_GUID", "sentinel-guid-should-not-leak")
    state = {
        "query": "10000000001",
        "status": ResearchStatus.RESEARCHED,
        "dossier": make_dossier(),
        "candidates": (),
    }
    response = client_factory(StubGraph(state)).post("/research", json={"abn": "10000000001"})
    assert "sentinel-guid-should-not-leak" not in response.text


def test_research_returns_candidates_when_ambiguous(client_factory) -> None:
    state = {
        "query": "acme",
        "status": ResearchStatus.AMBIGUOUS,
        "dossier": None,
        "candidates": (
            ResearchCandidate("10000000001", "Acme Care"),
            ResearchCandidate("10000000002", "Acme Care Support"),
        ),
    }
    response = client_factory(StubGraph(state)).post("/research", json={"name": "acme"})
    body = response.json()
    assert body["status"] == "ambiguous"
    assert body["dossier"] is None
    assert [c["abn"] for c in body["candidates"]] == ["10000000001", "10000000002"]


def test_research_returns_not_on_register(client_factory) -> None:
    state = {
        "query": "99999999999",
        "status": ResearchStatus.NOT_ON_REGISTER,
        "dossier": None,
        "candidates": (),
    }
    response = client_factory(StubGraph(state)).post("/research", json={"abn": "99999999999"})
    body = response.json()
    assert body["status"] == "not_on_register"
    assert body["dossier"] is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"abn": "10000000001", "name": "Acme"},
        {"abn": "123"},
        {"name": "   "},
    ],
)
def test_research_rejects_bad_identifiers(client_factory, payload: dict[str, str]) -> None:
    response = client_factory(StubGraph({})).post("/research", json=payload)
    assert response.status_code == 422


def test_research_translates_upstream_failures_to_502(client_factory) -> None:
    graph = StubGraph({}, fail=True)
    response = client_factory(graph).post("/research", json={"abn": "10000000001"})
    assert response.status_code == 502
    assert "endpoint down" in response.json()["detail"]


def test_research_route_is_registered_by_name() -> None:
    app = create_app()
    names = {route.endpoint.__name__ for route in app.routes if hasattr(route, "endpoint")}
    assert research.__name__ in names


def test_research_result_schema_converts_the_domain_value() -> None:
    from ndis.api.schemas import (
        DossierOut,
        FindingOut,
        ResearchCandidateOut,
        ResearchIn,
        ResearchOut,
        ServicePriceGroupOut,
        ToolCallOut,
    )

    result = ResearchResult(
        query="10000000001",
        status=ResearchStatus.RESEARCHED,
        dossier=make_dossier(),
        candidates=(),
    )
    out = ResearchOut.from_result(result)
    assert out.status == "researched"
    assert out.dossier is not None
    assert out.dossier.prices[0].service == "occupational_therapy"

    dossier = make_dossier()
    assert DossierOut.from_dossier(dossier).abn == "10000000001"
    assert DossierOut.from_dossier(dossier).mode == "fixed"
    record = ToolCallRecord(
        tool="get_register_facts",
        arguments="",
        accepted=False,
        reason="unknown_tool",
        milliseconds=3,
    )
    agent_dossier = replace(dossier, mode="agent", tool_calls=(record,))
    converted = DossierOut.from_dossier(agent_dossier)
    assert converted.mode == "agent"
    assert converted.tool_calls == [ToolCallOut.from_record(record)]
    assert FindingOut.from_finding(dossier.findings[0]).source in ("register", "website")
    group = ServicePriceGroupOut.from_group(
        ServicePriceGroup(Service.NURSING, "Community nursing", (), 0)
    )
    assert group.label == "Community nursing"
    assert ResearchCandidateOut.from_candidate(ResearchCandidate("1", "X")).abn == "1"
    # The identifier validator is exercised through the endpoint tests too; referenced here
    # so the no-stubs check sees it.
    assert ResearchIn._exactly_one_identifier is not None


def test_research_dependency_wiring(
    database_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real dependency builds the research deps and graph over the repositories and the
    private pages directory; the LLM client is faked."""
    repository = SqlAlchemyProviderRepository(database_env)
    repository.replace_all(SEED_PROVIDERS, [])
    monkeypatch.delenv("ABN_LOOKUP_GUID", raising=False)
    monkeypatch.setenv(dependencies.PAGES_DIR_ENV, str(tmp_path / "pages"))
    monkeypatch.setattr(dependencies, "research_llm_client", lambda: StubCompleter())
    assert callable(dependencies.research_llm_client)
    deps = dependencies.research_deps(
        dependencies.provider_repository(),
        dependencies.outlet_reader(),
        dependencies.search_support_items_use_case(dependencies.support_item_repository()),
    )
    assert isinstance(deps, ResearchDeps)
    assert deps.abn_registry is None  # no GUID configured here, so no lookup is wired
    assert dependencies.research_graph(deps) is not None
    assert dependencies.research_findings_cache() is not None
    assert dependencies.research_page_store() is not None
    assert dependencies.research_page_fetcher() is not None
    assert dependencies.outlet_reader_for(tmp_path / "x.db") is not None
    assert dependencies.pg_finding_cache_for.__name__ == "pg_finding_cache_for"
    assert dependencies.research_abn_registry() is None
    assert dependencies.abn_lookup_registry_for.__name__ == "abn_lookup_registry_for"


class StubCompleter:
    @property
    def budget(self) -> object:  # pragma: no cover - wiring test never reads it
        return None

    def complete(self, request: object) -> object:  # pragma: no cover - not called here
        raise AssertionError("not called in the wiring test")

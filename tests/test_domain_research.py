"""The pure research domain: the evidence gate, the neutral flags (exact wording), the
finding merge, the TTL, the link chooser, the assess decisions and the dossier composition."""

from datetime import date, timedelta

from ndis.domain.entities import AddressParts, Outlet, Provider, RegistrationGroup
from ndis.domain.research import (
    FLAG_NO_WEBSITE_EVIDENCE,
    FLAG_REGISTRATION_EXPIRING,
    FLAG_REGISTRATION_REVOKED,
    LIMIT_MAX_PAGES,
    LIMIT_MAX_ROUNDS,
    Finding,
    FindingSource,
    ResearchStatus,
    assess,
    candidate_links,
    catalogue_finding,
    compose_dossier,
    cross_check_flags,
    findings_fresh,
    has_website_evidence,
    merge_findings,
    no_matching_group_flag,
    register_findings,
    service_recall,
    unmatched_service_flags,
    website_finding,
    website_services,
)
from ndis.domain.taxonomy import Service

TODAY = date(2026, 12, 14)
PAGE_TEXT = (
    "Acme Care provides occupational therapy and speech pathology for NDIS participants "
    "across Brisbane."
)
QUOTE = "provides occupational therapy and speech pathology for NDIS participants"


def make_provider(
    *,
    status: str = "Approved",
    expires: date = date(2028, 1, 1),
    groups: tuple[str, ...] = ("Therapeutic Supports",),
) -> Provider:
    return Provider(
        abn="10000000001",
        business_name="Acme Care",
        legal_name="ACME CARE PTY LTD",
        head_office=AddressParts("WEST END", "QLD", "4101"),
        website="https://acme.example/",
        website_domain="acme.example",
        registration_status=status,
        registration_expires_on=expires,
        registration_groups=tuple(RegistrationGroup(group) for group in groups),
        brisbane_area=True,
    )


def website_finding_for(service: Service = Service.OCCUPATIONAL_THERAPY) -> Finding:
    finding = website_finding(
        "10000000001", "https://acme.example/", service, QUOTE, PAGE_TEXT, TODAY
    )
    assert finding is not None
    return finding


# --- Evidence gate ---------------------------------------------------------------------------


def test_website_finding_keeps_a_verbatim_quote() -> None:
    finding = website_finding_for()
    assert finding.source is FindingSource.WEBSITE
    assert finding.value == "occupational_therapy"
    assert finding.quote == QUOTE
    assert finding.url == "https://acme.example/"


def test_website_finding_rejects_a_fabricated_quote() -> None:
    assert (
        website_finding(
            "10000000001",
            "https://acme.example/",
            Service.OCCUPATIONAL_THERAPY,
            "Acme Care is the best occupational therapy provider in the country.",
            PAGE_TEXT,
            TODAY,
        )
        is None
    )


def test_website_finding_rejects_a_short_or_long_quote() -> None:
    assert website_finding("1", "u", Service.NURSING, "too short", PAGE_TEXT, TODAY) is None
    assert website_finding("1", "u", Service.NURSING, "x" * 500, PAGE_TEXT, TODAY) is None


def test_quote_is_cacheable_bounds() -> None:
    assert website_finding_for().quote_is_cacheable()
    assert catalogue_finding("1", "01_002_0107_1_1", TODAY).quote_is_cacheable()
    too_long = Finding(
        "1", FindingSource.WEBSITE, "service", "nursing", TODAY, quote="x" * 401, url="u"
    )
    assert not too_long.quote_is_cacheable()


# --- Register findings -----------------------------------------------------------------------


def test_register_findings_record_status_expiry_groups_and_outlets() -> None:
    outlets = (
        Outlet(
            "10000000001",
            "Acme West End",
            "1 Boundary St, WEST END, QLD, 4101, AU",
            AddressParts("WEST END", "QLD", "4101"),
            None,
            True,
        ),
    )
    findings = register_findings(make_provider(), outlets, TODAY)
    values = {(finding.kind, finding.value) for finding in findings}
    assert ("status", "Approved") in values
    assert ("expiry", "2028-01-01") in values
    assert ("registration_group", "Therapeutic Supports") in values
    assert ("outlet", "1 Boundary St, WEST END, QLD, 4101, AU") in values


# --- Flags -----------------------------------------------------------------------------------


def test_registration_flags_exact_wording() -> None:
    flags = cross_check_flags(
        make_provider(status="Revoked", expires=TODAY + timedelta(days=30)),
        [website_finding_for()],
        TODAY,
    )
    assert FLAG_REGISTRATION_REVOKED in flags
    assert FLAG_REGISTRATION_EXPIRING in flags
    assert FLAG_REGISTRATION_REVOKED == (
        "The register lists this provider's registration as revoked."
    )
    assert FLAG_REGISTRATION_EXPIRING == "The provider's registration expires within 90 days."


def test_expiring_flag_boundaries() -> None:
    found = [website_finding_for()]
    at_edge = cross_check_flags(make_provider(expires=TODAY + timedelta(days=90)), found, TODAY)
    past_edge = cross_check_flags(make_provider(expires=TODAY + timedelta(days=91)), found, TODAY)
    expired = cross_check_flags(make_provider(expires=TODAY - timedelta(days=1)), found, TODAY)
    assert FLAG_REGISTRATION_EXPIRING in at_edge
    assert FLAG_REGISTRATION_EXPIRING not in past_edge
    assert FLAG_REGISTRATION_EXPIRING not in expired


def test_no_website_evidence_flag() -> None:
    register = register_findings(make_provider(), (), TODAY)
    flags = cross_check_flags(make_provider(), register, TODAY)
    assert FLAG_NO_WEBSITE_EVIDENCE in flags
    assert FLAG_NO_WEBSITE_EVIDENCE == "No website evidence was found for this provider."
    assert has_website_evidence(register) is False
    assert has_website_evidence([website_finding_for()]) is True


def test_no_matching_group_flag_exact_wording() -> None:
    provider = make_provider(groups=("Plan Management",))
    flags = unmatched_service_flags([Service.OCCUPATIONAL_THERAPY], provider)
    assert flags == (
        "The website describes Occupational therapy. The register does not list a matching "
        "registration group for this ABN. Registration is not required for every participant, "
        "so this is something to ask the provider about, not a finding of wrongdoing.",
    )
    assert flags[0] == no_matching_group_flag(Service.OCCUPATIONAL_THERAPY)


def test_matching_group_has_no_flag() -> None:
    provider = make_provider(groups=("Therapeutic Supports",))
    assert unmatched_service_flags([Service.OCCUPATIONAL_THERAPY], provider) == ()


# --- Merge, services, TTL --------------------------------------------------------------------


def test_merge_findings_dedupes_same_service() -> None:
    first = website_finding_for()
    second = Finding(
        "10000000001",
        FindingSource.WEBSITE,
        "service",
        "occupational_therapy",
        TODAY,
        quote=QUOTE,
        url="https://acme.example/services",
    )
    merged = merge_findings([first], [second])
    assert len(merged) == 1
    assert merged[0].url == "https://acme.example/"


def test_website_services_are_distinct_and_sorted() -> None:
    findings = [
        website_finding_for(Service.SPEECH_PATHOLOGY),
        website_finding_for(Service.OCCUPATIONAL_THERAPY),
        website_finding_for(Service.OCCUPATIONAL_THERAPY),
    ]
    assert website_services(findings) == (Service.OCCUPATIONAL_THERAPY, Service.SPEECH_PATHOLOGY)


def test_findings_fresh_uses_the_newest_and_the_ttl() -> None:
    old = Finding("1", FindingSource.REGISTER, "status", "Approved", TODAY - timedelta(days=40))
    fresh = Finding("1", FindingSource.REGISTER, "status", "Approved", TODAY - timedelta(days=5))
    assert not findings_fresh([old], TODAY, 30)
    assert findings_fresh([old, fresh], TODAY, 30)
    assert not findings_fresh([], TODAY, 30)


# --- Assess ----------------------------------------------------------------------------------


def test_assess_stops_when_a_service_was_found() -> None:
    decision = assess(services_found=True, website_available=True, pages_fetched=1, loop_rounds=0)
    assert not decision.fetch_more and decision.limit_hit is None


def test_assess_stops_when_the_website_is_unavailable() -> None:
    decision = assess(services_found=False, website_available=False, pages_fetched=0, loop_rounds=0)
    assert not decision.fetch_more and decision.limit_hit is None


def test_assess_names_the_page_limit() -> None:
    decision = assess(services_found=False, website_available=True, pages_fetched=6, loop_rounds=0)
    assert not decision.fetch_more and decision.limit_hit == LIMIT_MAX_PAGES


def test_assess_names_the_round_limit() -> None:
    decision = assess(services_found=False, website_available=True, pages_fetched=2, loop_rounds=2)
    assert not decision.fetch_more and decision.limit_hit == LIMIT_MAX_ROUNDS


def test_assess_fetches_more_when_undecided() -> None:
    decision = assess(services_found=False, website_available=True, pages_fetched=1, loop_rounds=0)
    assert decision.fetch_more and decision.limit_hit is None


# --- Candidate links -------------------------------------------------------------------------


def test_candidate_links_keep_same_site_and_prefer_hints() -> None:
    html = """
    <a href="/contact">Contact</a>
    <a href="https://elsewhere.example/services">Off site</a>
    <a href="/about-us">About</a>
    <a href="/our-services">Services</a>
    <a href="#fragment">Same page</a>
    <a href="/about-us">About again</a>
    """
    links = candidate_links(html, "https://acme.example/")
    assert links == (
        "https://acme.example/about-us",
        "https://acme.example/our-services",
        "https://acme.example/contact",
    )


def test_candidate_links_exclude_the_base_page() -> None:
    html = '<a href="/">Home</a><a href="/services">Services</a>'
    assert candidate_links(html, "https://acme.example/") == ("https://acme.example/services",)


# --- Compose + recall ------------------------------------------------------------------------


def test_compose_dossier_carries_the_caveat_and_sorts_findings() -> None:
    findings = (website_finding_for(), *register_findings(make_provider(), (), TODAY))
    dossier = compose_dossier(
        provider=make_provider(),
        findings=findings,
        flags=(FLAG_NO_WEBSITE_EVIDENCE,),
        prices=(),
        limits_hit=LIMIT_MAX_ROUNDS,
        observed_at=TODAY,
    )
    assert dossier.services == (Service.OCCUPATIONAL_THERAPY,)
    assert dossier.caveat is not None and "website" in dossier.caveat
    assert dossier.limits_hit == LIMIT_MAX_ROUNDS
    assert list(dossier.findings) == sorted(findings, key=lambda finding: finding.key)


def test_compose_dossier_without_services_has_no_caveat() -> None:
    dossier = compose_dossier(
        provider=make_provider(),
        findings=register_findings(make_provider(), (), TODAY),
        flags=(FLAG_NO_WEBSITE_EVIDENCE,),
        prices=(),
        limits_hit=None,
        observed_at=TODAY,
    )
    assert dossier.caveat is None


def test_service_recall_macro_over_labelled_sites() -> None:
    predicted = {"a": frozenset({Service.NURSING}), "b": frozenset()}
    truth = {
        "a": frozenset({Service.NURSING, Service.TRANSPORT}),
        "b": frozenset({Service.EMPLOYMENT}),
    }
    assert service_recall(predicted, truth) == 0.25
    assert service_recall(predicted, {"a": frozenset()}) is None


def test_research_status_values() -> None:
    assert ResearchStatus.RESEARCHED == "researched"
    assert ResearchStatus.AMBIGUOUS == "ambiguous"
    assert ResearchStatus.NOT_ON_REGISTER == "not_on_register"

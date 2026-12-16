"""Pure rules for the provider research graph: what a finding is, the neutral flags a
dossier may carry, how website-described services are cross-checked against the register,
how same-site links are chosen for a second look, and how the dossier is composed.

Everything here is deterministic and side-effect free. A website finding is only a finding
when its quote is a verbatim span of the page text (the existing evidence gate,
``ndis.domain.extraction.quote_supported``); the register and catalogue findings are read
straight from the database, never invented. Flags are neutral statements of fact — no
scoring, ranking or recommending — and the no-matching-registration-group sentence is pinned
word for word so every layer shares one spelling of it.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

from ndis.domain.answer import CAVEAT_SERVICES
from ndis.domain.entities import Outlet, Provider, SupportItem
from ndis.domain.entity_resolution import normalise_name
from ndis.domain.extraction import (
    MAX_EVIDENCE_CHARS,
    MIN_EVIDENCE_CHARS,
    collapse_whitespace,
    quote_supported,
)
from ndis.domain.taxonomy import Service, entry_of

# A cached finding is served for this many days before a new run is made (``refresh``
# overrides it). The cache holds findings, not page text: only quotes (at most
# ``MAX_QUOTE_CHARS`` characters) and URLs ever leave the private store.
RESEARCH_TTL_DAYS = 30

# A registration is flagged as expiring when its expiry falls within this window.
EXPIRING_WINDOW_DAYS = 90

# The longest quote a finding may carry into the cache. The same ceiling the extraction
# evidence gate enforces, restated here so the cache contract is visible in one place.
MAX_QUOTE_CHARS = MAX_EVIDENCE_CHARS

# Run limits. Hitting one ends the run normally; the dossier names which one.
MAX_PAGES = 6
MAX_ROUNDS = 2
LIMIT_MAX_PAGES = "max_pages"
LIMIT_MAX_ROUNDS = "max_rounds"
LIMIT_MAX_AGENT_STEPS = "max_agent_steps"
LIMIT_TOKEN_BUDGET = "token_budget"

# The two research designs: the fixed graph code drives every step, the agent lets the
# model choose the next tool.
RESEARCH_MODE_FIXED = "fixed"
RESEARCH_MODE_AGENT = "agent"

# Path fragments that make a same-site link worth a second look, before deeper pages.
LINK_PATH_HINTS = ("services", "ndis", "supports", "about")

# The exact neutral flag sentences. Pinned by tests so the wording cannot drift.
FLAG_REGISTRATION_REVOKED = "The register lists this provider's registration as revoked."
FLAG_REGISTRATION_EXPIRING = "The provider's registration expires within 90 days."
FLAG_NO_WEBSITE_EVIDENCE = "No website evidence was found for this provider."
FLAG_ABN_NOT_ACTIVE = "The Australian Business Register does not list this ABN as active."
FLAG_ABR_NAME_MISMATCH = (
    "The Australian Business Register lists a different entity name from the business and "
    "legal names on the NDIS register."
)
NO_MATCHING_GROUP_TEMPLATE = (
    "The website describes {service}. The register does not list a matching registration "
    "group for this ABN. Registration is not required for every participant, so this is "
    "something to ask the provider about, not a finding of wrongdoing."
)


class ResearchStatus(StrEnum):
    """How a research request ended: a dossier, a shortlist, or nothing on the register."""

    RESEARCHED = "researched"
    AMBIGUOUS = "ambiguous"
    NOT_ON_REGISTER = "not_on_register"


class FindingSource(StrEnum):
    """Where a finding came from: the NDIS register, the provider's website, the catalogue,
    or the Australian Business Register (ABR)."""

    REGISTER = "register"
    WEBSITE = "website"
    CATALOGUE = "catalogue"
    ABR = "abr"


# The business-register finding kinds (source ``ABR``): the facts the dossier records, and
# the two degraded kinds a run leaves when the register is not configured or unreachable.
ABR_KIND_STATUS = "abn_status"
ABR_KIND_STATUS_EFFECTIVE_FROM = "abn_status_effective_from"
ABR_KIND_ENTITY_NAME = "entity_name"
ABR_KIND_ENTITY_TYPE = "entity_type"
ABR_KIND_GST = "gst_registration"
ABR_KIND_LOCATION = "main_business_location"
ABR_KIND_NOT_CONFIGURED = "abr_not_configured"
ABR_KIND_UNAVAILABLE = "abr_unavailable"
ABR_NOT_REGISTERED = "Not registered"


@dataclass(frozen=True)
class Finding:
    """One fact recorded about a provider.

    A website finding carries the verbatim quote and the URL it came from, and is only ever
    built from a claim that passed the evidence gate; a register or catalogue finding is a
    value read from the database. ``observed_at`` is the day the value was seen.
    """

    abn: str
    source: FindingSource
    kind: str
    value: str
    observed_at: date
    quote: str | None = None
    url: str | None = None

    @property
    def key(self) -> tuple[str, str, str, str]:
        """The cache and merge identity: ABN, source, kind and value."""
        return (self.abn, self.source.value, self.kind, self.value)

    def quote_is_cacheable(self) -> bool:
        """True when the finding carries no quote, or a quote the cache may store: within
        the evidence bounds after whitespace collapsing. A longer quote is a page dump and
        never leaves the private store."""
        if self.quote is None:
            return True
        length = len(collapse_whitespace(self.quote))
        return MIN_EVIDENCE_CHARS <= length <= MAX_QUOTE_CHARS


@dataclass(frozen=True)
class ResearchCandidate:
    """One register match when a name resolves to several providers: the identity the
    resume choice pins (the ABN) and the label that tells the candidates apart (the
    business name and the head office's suburb and state, ``None`` when the register
    row carries none)."""

    abn: str
    business_name: str
    suburb: str | None = None
    state: str | None = None

    def label(self) -> str:
        """The option label the choose-provider question offers: the name and ABN, with
        the head office's place when the register row carries one."""
        place = ", ".join(part for part in (self.suburb, self.state) if part)
        base = f"{self.business_name} ({self.abn})"
        return f"{base} — {place}" if place else base


@dataclass(frozen=True)
class AbnDetails:
    """The Australian Business Register's facts for one ABN, as the ABN Lookup JSON service
    returns them. Every field but the status may be blank (a suppressed ABN)."""

    abn: str
    status: str
    status_effective_from: date | None
    entity_name: str
    entity_type: str
    gst_from: date | None
    state: str | None
    postcode: str | None


@dataclass(frozen=True)
class ServicePriceGroup:
    """The catalogue items one website-described service matches, with its total."""

    service: Service
    phrase: str
    items: tuple[SupportItem, ...]
    total: int


@dataclass(frozen=True)
class ToolCallRecord:
    """One tool call an agent run made, for the dossier's "how this was built" list: the
    tool, a compact argument summary, whether the guard accepted it (and why not when it
    did not), and how long execution took. It carries no model text and no page text."""

    tool: str
    arguments: str
    accepted: bool
    reason: str | None
    milliseconds: int


@dataclass(frozen=True)
class Dossier:
    """The composed research dossier: the register facts, the findings, the neutral flags,
    the website-described services, their catalogue price context and the caveat."""

    abn: str
    business_name: str
    registration_status: str
    registration_expires_on: date
    findings: tuple[Finding, ...]
    flags: tuple[str, ...]
    services: tuple[Service, ...]
    prices: tuple[ServicePriceGroup, ...]
    caveat: str | None
    limits_hit: str | None
    observed_at: date
    mode: str = RESEARCH_MODE_FIXED
    tool_calls: tuple[ToolCallRecord, ...] = ()


@dataclass(frozen=True)
class Assessment:
    """The assess stage's decision: stop (with the limit that stopped it, if any) or look
    at more pages."""

    fetch_more: bool
    limit_hit: str | None


def website_finding(
    abn: str,
    url: str,
    service: Service,
    quote: str,
    text: str,
    observed_at: date,
) -> Finding | None:
    """A website finding for one accepted claim, or ``None`` when the quote is not a
    verbatim span of the stored page text. The evidence gate is the only way a model's
    claim becomes a finding."""
    if not quote_supported(text, quote):
        return None
    return Finding(
        abn=abn,
        source=FindingSource.WEBSITE,
        kind="service",
        value=service.value,
        observed_at=observed_at,
        quote=quote,
        url=url,
    )


def register_findings(
    provider: Provider, outlets: Sequence[Outlet], observed_at: date
) -> tuple[Finding, ...]:
    """The register facts a dossier records: status, expiry, registration groups and the
    outlet locations, read straight from the database rows."""
    findings: list[Finding] = [
        Finding(
            provider.abn,
            FindingSource.REGISTER,
            "status",
            provider.registration_status,
            observed_at,
        ),
        Finding(
            provider.abn,
            FindingSource.REGISTER,
            "expiry",
            provider.registration_expires_on.isoformat(),
            observed_at,
        ),
    ]
    findings.extend(
        Finding(provider.abn, FindingSource.REGISTER, "registration_group", group.name, observed_at)
        for group in provider.registration_groups
    )
    findings.extend(
        Finding(provider.abn, FindingSource.REGISTER, "outlet", outlet.address_raw, observed_at)
        for outlet in outlets
        if outlet.address_raw
    )
    return tuple(findings)


def catalogue_finding(abn: str, item_number: str, observed_at: date) -> Finding:
    """One catalogue item a service search matched, as a public-safe finding (the item
    number; the name and limits travel in the dossier's price context, not the cache)."""
    return Finding(abn, FindingSource.CATALOGUE, "support_item", item_number, observed_at)


def abr_findings(details: AbnDetails, observed_at: date) -> tuple[Finding, ...]:
    """The business-register facts a dossier records: the ABN status with its effective
    date, the entity name and type, the GST registration, and the main business location.
    A blank optional field is omitted; the finding shape is the same as every other source."""
    findings = [
        Finding(details.abn, FindingSource.ABR, ABR_KIND_STATUS, details.status, observed_at),
    ]
    if details.status_effective_from is not None:
        findings.append(
            Finding(
                details.abn,
                FindingSource.ABR,
                ABR_KIND_STATUS_EFFECTIVE_FROM,
                details.status_effective_from.isoformat(),
                observed_at,
            )
        )
    if details.entity_name:
        findings.append(
            Finding(
                details.abn,
                FindingSource.ABR,
                ABR_KIND_ENTITY_NAME,
                details.entity_name,
                observed_at,
            )
        )
    if details.entity_type:
        findings.append(
            Finding(
                details.abn,
                FindingSource.ABR,
                ABR_KIND_ENTITY_TYPE,
                details.entity_type,
                observed_at,
            )
        )
    gst = ABR_NOT_REGISTERED if details.gst_from is None else details.gst_from.isoformat()
    findings.append(Finding(details.abn, FindingSource.ABR, ABR_KIND_GST, gst, observed_at))
    if details.state and details.postcode:
        findings.append(
            Finding(
                details.abn,
                FindingSource.ABR,
                ABR_KIND_LOCATION,
                f"{details.state} {details.postcode}",
                observed_at,
            )
        )
    return tuple(findings)


def abr_not_configured_finding(abn: str, observed_at: date) -> Finding:
    """The one finding a run leaves when no ABN Lookup GUID is configured: no lookup was
    attempted, and everything else in the dossier is unaffected."""
    return Finding(abn, FindingSource.ABR, ABR_KIND_NOT_CONFIGURED, "", observed_at)


def abr_unavailable_finding(abn: str, observed_at: date) -> Finding:
    """The one finding a run leaves when the ABN Lookup service could not be read after the
    retries were spent: the facts are unavailable, and everything else is unaffected."""
    return Finding(abn, FindingSource.ABR, ABR_KIND_UNAVAILABLE, "", observed_at)


def merge_findings(existing: Sequence[Finding], incoming: Sequence[Finding]) -> list[Finding]:
    """The state reducer over findings: the two lists merged, one finding per
    ``(abn, source, kind, value)`` key, in a deterministic order. Two pages that claim the
    same service therefore collapse to one finding."""
    merged: dict[tuple[str, str, str, str], Finding] = {}
    for finding in [*existing, *incoming]:
        merged.setdefault(finding.key, finding)
    return [merged[key] for key in sorted(merged)]


def website_services(findings: Iterable[Finding]) -> tuple[Service, ...]:
    """The distinct services the website evidence describes, in taxonomy-key order."""
    seen: dict[str, Service] = {}
    for finding in findings:
        if finding.source is not FindingSource.WEBSITE or finding.kind != "service":
            continue
        seen.setdefault(finding.value, Service(finding.value))
    return tuple(seen[key] for key in sorted(seen))


def has_website_evidence(findings: Iterable[Finding]) -> bool:
    """True when any website finding was recorded for the provider."""
    return any(finding.source is FindingSource.WEBSITE for finding in findings)


def findings_fresh(
    findings: Sequence[Finding], today: date, ttl_days: int = RESEARCH_TTL_DAYS
) -> bool:
    """True when the newest finding is younger than the TTL, so it may be served without a
    new run. An empty finding list is never fresh."""
    if not findings:
        return False
    newest = max(finding.observed_at for finding in findings)
    return (today - newest).days < ttl_days


NOT_ON_REGISTER_EXPLANATION = (
    "No provider by that name or ABN was found on the NDIS provider register this "
    "system reads, so there is nothing to research. Check the spelling, or search for "
    "providers by place or service instead."
)


def provider_choice_of(
    value: object, candidates: Sequence[ResearchCandidate]
) -> ResearchCandidate | None:
    """The candidate a resume value names, or ``None`` when it is not exactly one of the
    offered options — the ticket 18 rule, applied to the choose-provider question: an
    answer can never pin a provider the question never offered."""
    if not isinstance(value, str):
        return None
    for candidate in candidates:
        if candidate.abn == value:
            return candidate
    return None


def registration_flags(provider: Provider, today: date) -> tuple[str, ...]:
    """The register-derived neutral flags: a revoked registration, and one expiring within
    the window (an already-expired registration is not 'expiring')."""
    flags: list[str] = []
    if provider.registration_status == "Revoked":
        flags.append(FLAG_REGISTRATION_REVOKED)
    remaining = (provider.registration_expires_on - today).days
    if 0 <= remaining <= EXPIRING_WINDOW_DAYS:
        flags.append(FLAG_REGISTRATION_EXPIRING)
    return tuple(flags)


def no_matching_group_flag(service: Service) -> str:
    """The exact neutral sentence for a website-described service the register does not
    list a matching registration group for."""
    return NO_MATCHING_GROUP_TEMPLATE.format(service=entry_of(service).label)


def unmatched_service_flags(services: Iterable[Service], provider: Provider) -> tuple[str, ...]:
    """One flag per website-described service whose taxonomy registration groups the
    provider's register groups do not include, in service-key order."""
    registered = {group.name for group in provider.registration_groups}
    flags: list[str] = []
    for service in sorted(set(services), key=lambda item: item.value):
        required = set(entry_of(service).registration_groups)
        if not (required & registered):
            flags.append(no_matching_group_flag(service))
    return tuple(flags)


def abr_flags(provider: Provider, findings: Iterable[Finding]) -> tuple[str, ...]:
    """The neutral flags the business-register facts imply: the ABN is not active, and the
    ABR entity name matches neither the business name nor the legal name on the NDIS
    register after normalisation (so a name differing only by "PTY LTD" or case does not
    flag). No ABR facts — including the not-configured or unavailable markers — give no flag."""
    abr = [finding for finding in findings if finding.source is FindingSource.ABR]
    status = next((finding.value for finding in abr if finding.kind == ABR_KIND_STATUS), None)
    entity_name = next(
        (finding.value for finding in abr if finding.kind == ABR_KIND_ENTITY_NAME), None
    )
    flags: list[str] = []
    if status is not None and status != "Active":
        flags.append(FLAG_ABN_NOT_ACTIVE)
    if entity_name:
        abr_key = normalise_name(entity_name)
        register_keys = {
            normalise_name(provider.business_name),
            normalise_name(provider.legal_name),
        }
        if abr_key not in register_keys:
            flags.append(FLAG_ABR_NAME_MISMATCH)
    return tuple(flags)


def cross_check_flags(
    provider: Provider,
    findings: Sequence[Finding],
    today: date,
) -> tuple[str, ...]:
    """Every neutral flag for one provider: registration revoked / expiring, no website
    evidence, the no-matching-group sentence for each unmatched website service, and the
    business-register flags (an inactive ABN, a mismatched entity name)."""
    flags = list(registration_flags(provider, today))
    if not has_website_evidence(findings):
        flags.append(FLAG_NO_WEBSITE_EVIDENCE)
    flags.extend(unmatched_service_flags(website_services(findings), provider))
    flags.extend(abr_flags(provider, findings))
    return tuple(flags)


def assess(
    *,
    services_found: bool,
    website_available: bool,
    pages_fetched: int,
    loop_rounds: int,
    max_pages: int = MAX_PAGES,
    max_rounds: int = MAX_ROUNDS,
) -> Assessment:
    """Decide whether to stop or look at more pages.

    Stop when a service was found, when the website could not be reached at all, or when a
    limit is reached — naming the page or round limit. Otherwise fetch more pages.
    """
    if services_found or not website_available:
        return Assessment(fetch_more=False, limit_hit=None)
    if pages_fetched >= max_pages:
        return Assessment(fetch_more=False, limit_hit=LIMIT_MAX_PAGES)
    if loop_rounds >= max_rounds:
        return Assessment(fetch_more=False, limit_hit=LIMIT_MAX_ROUNDS)
    return Assessment(fetch_more=True, limit_hit=None)


class _LinkParser(HTMLParser):
    """Collects every ``href`` of an HTML document, in document order."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        for name, value in attrs:
            if name == "href" and value:
                self.hrefs.append(value)


def candidate_links(html: str, base_url: str) -> tuple[str, ...]:
    """The same-site links of one page, worth a second look.

    Only http(s) links on the base page's host are kept, with the fragment and query
    dropped and the base page itself excluded; duplicates collapse. Links whose path
    matches a service-ish hint (``services``, ``ndis``, ``supports``, ``about``) sort
    before the rest, then by path, so the shallowest useful pages come first.
    """
    parser = _LinkParser()
    parser.feed(html)
    base_host = urlsplit(base_url).hostname
    base = _canonical(base_url)
    seen: list[str] = []
    for href in parser.hrefs:
        resolved = urljoin(base_url, href.strip())
        parts = urlsplit(resolved)
        if parts.scheme not in ("http", "https") or parts.hostname != base_host:
            continue
        url = _canonical(resolved)
        if url == base or url in seen:
            continue
        seen.append(url)
    return tuple(sorted(seen, key=_link_order))


def _canonical(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", "", ""))


def _link_order(url: str) -> tuple[int, str, str]:
    path = urlsplit(url).path.lower()
    hint = 0 if any(fragment in path for fragment in LINK_PATH_HINTS) else 1
    return (hint, path, url)


def compose_dossier(
    *,
    provider: Provider,
    findings: Sequence[Finding],
    flags: Sequence[str],
    prices: Sequence[ServicePriceGroup],
    limits_hit: str | None,
    observed_at: date,
    mode: str = RESEARCH_MODE_FIXED,
    tool_calls: Sequence[ToolCallRecord] = (),
) -> Dossier:
    """Assemble the dossier from the recorded findings and flags. The services caveat is
    carried exactly when website services are present."""
    services = website_services(findings)
    return Dossier(
        abn=provider.abn,
        business_name=provider.business_name,
        registration_status=provider.registration_status,
        registration_expires_on=provider.registration_expires_on,
        findings=tuple(sorted(findings, key=lambda finding: finding.key)),
        flags=tuple(flags),
        services=services,
        prices=tuple(prices),
        caveat=CAVEAT_SERVICES if services else None,
        limits_hit=limits_hit,
        observed_at=observed_at,
        mode=mode,
        tool_calls=tuple(tool_calls),
    )


def service_recall(
    predicted: Mapping[str, frozenset[Service]], truth: Mapping[str, frozenset[Service]]
) -> float | None:
    """Macro recall of the predicted website services over the labelled sites: the mean
    over sites that truly offer a service of the fraction found. ``None`` when no site has
    a labelled service."""
    scores: list[float] = []
    for key, real in truth.items():
        if not real:
            continue
        found = predicted.get(key, frozenset())
        scores.append(len(found & real) / len(real))
    if not scores:
        return None
    return sum(scores) / len(scores)

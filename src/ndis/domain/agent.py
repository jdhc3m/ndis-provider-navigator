"""The model-driven research agent's deterministic rules: the read-only tool catalogue and
the guard every tool call passes before anything runs.

The model chooses *what* to look up; this module decides what a call is allowed to do. A
call naming an unknown tool, carrying the wrong arguments, naming an ABN (the ABN is fixed
by ``resolve_provider``, so the model cannot wander to another entity), pointing at a URL
outside the provider's registered website or the links a previous tool returned, or naming
a service outside the taxonomy is rejected with a machine reason and never executed.

Everything here is pure: no network, no database, no model. The application layer executes
an accepted call; the graph feeds a rejected call back to the model as an error result.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ndis.domain.taxonomy import SERVICES, Service

# Machine reasons a call can be rejected. They are returned to the model as an error
# result and counted, and never carry page text.
REASON_UNKNOWN_TOOL = "unknown_tool"
REASON_BAD_ARGUMENTS = "bad_arguments"
REASON_ABN_NOT_ALLOWED = "abn_not_allowed"
REASON_URL_NOT_ALLOWED = "url_not_allowed"
REASON_UNKNOWN_SERVICE = "unknown_service"


@dataclass(frozen=True)
class ToolCall:
    """One tool call the model asked for: its endpoint id, the tool name and the parsed
    arguments. ``id`` is echoed back with the result so the endpoint can pair them."""

    id: str
    name: str
    arguments: Mapping[str, object]
    extra: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolSpec:
    """One read-only tool: the name and description the model sees, and the exact argument
    names (with their JSON-schema types) the guard accepts."""

    name: str
    description: str
    arguments: Mapping[str, str] = field(default_factory=dict)

    def parameters(self) -> dict[str, object]:
        """The tool's JSON-schema parameters object for the endpoint's ``tools`` list."""
        properties = {name: {"type": kind} for name, kind in sorted(self.arguments.items())}
        return {
            "type": "object",
            "properties": properties,
            "required": sorted(self.arguments),
            "additionalProperties": False,
        }


TOOL_GET_REGISTER_FACTS = "get_register_facts"
TOOL_LIST_SITE_PAGES = "list_site_pages"
TOOL_READ_PAGE_SERVICES = "read_page_services"
TOOL_GET_ABN_DETAILS = "get_abn_details"
TOOL_GET_PRICE_LIMITS = "get_price_limits"

TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        TOOL_GET_REGISTER_FACTS,
        "Read the NDIS register facts for the provider: registration status, expiry, "
        "registration groups and outlet locations.",
    ),
    ToolSpec(
        TOOL_LIST_SITE_PAGES,
        "List the provider's website pages that can be read, fetching the home page when "
        "no pages are stored yet.",
    ),
    ToolSpec(
        TOOL_READ_PAGE_SERVICES,
        "Read one of the provider's website pages and return the services the page "
        "describes, each with its verbatim quote and the same-site links it lists. The "
        "URL must be one listed by list_site_pages or already returned as a link.",
        {"url": "string"},
    ),
    ToolSpec(
        TOOL_GET_ABN_DETAILS,
        "Read the Australian Business Register facts for the provider's fixed ABN: status, "
        "entity name and type, GST registration and main business location.",
    ),
    ToolSpec(
        TOOL_GET_PRICE_LIMITS,
        "Look up the support-catalogue items and price limits for one service the website "
        "describes. The service must be a key of the support taxonomy.",
        {"service": "string"},
    ),
)

TOOL_SPECS_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}
TOOL_NAMES: frozenset[str] = frozenset(TOOL_SPECS_BY_NAME)
SERVICE_KEYS: frozenset[str] = frozenset(service.value for service in SERVICES)


def summarise_arguments(call: ToolCall) -> str:
    """A compact, deterministic argument summary for the dossier's tool-call list."""
    if not call.arguments:
        return ""
    return ", ".join(f"{name}={value}" for name, value in sorted(call.arguments.items()))


def _url_host(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return None
    return (parts.hostname or "").lower() or None


def url_allowed(url: str, *, website_domain: str | None, allowed_urls: Sequence[str]) -> bool:
    """True when the URL is http(s) on the provider's registered domain (or a subdomain)
    or exactly one of the URLs a previous tool returned.

    The registered domain is the provider's website from the register; the allowed list
    holds the pages ``list_site_pages`` returned and the same-site links a read page
    returned, so the agent can follow the provider's own site but nowhere else.
    """
    host = _url_host(url)
    if host is None:
        return False
    if url in allowed_urls:
        return True
    domain = (website_domain or "").strip().lower()
    if not domain:
        return False
    domain = domain.removeprefix("www.")
    return host == domain or host == f"www.{domain}" or host.endswith(f".{domain}")


def guard_tool_call(
    call: ToolCall, *, website_domain: str | None, allowed_urls: Sequence[str]
) -> str | None:
    """The machine reason a call is rejected, or ``None`` when it may run.

    The guard is the only gate between a model's request and a tool: it validates the
    name, forbids any ABN argument, checks the exact argument shape and types, and
    validates the URL and service values against the provider and the taxonomy.
    """
    spec = TOOL_SPECS_BY_NAME.get(call.name)
    if spec is None:
        return REASON_UNKNOWN_TOOL
    if any(str(key).strip().lower() == "abn" for key in call.arguments):
        return REASON_ABN_NOT_ALLOWED
    if set(call.arguments) != set(spec.arguments):
        return REASON_BAD_ARGUMENTS
    for name, kind in spec.arguments.items():
        value = call.arguments[name]
        if kind == "string" and not isinstance(value, str):
            return REASON_BAD_ARGUMENTS
    if call.name == TOOL_READ_PAGE_SERVICES:
        url = call.arguments["url"]
        assert isinstance(url, str)
        if not url_allowed(url, website_domain=website_domain, allowed_urls=allowed_urls):
            return REASON_URL_NOT_ALLOWED
    if call.name == TOOL_GET_PRICE_LIMITS:
        service = call.arguments["service"]
        if service not in SERVICE_KEYS:
            return REASON_UNKNOWN_SERVICE
    return None


def service_of(value: object) -> Service | None:
    """The taxonomy service a string names, or ``None`` when it is not a key."""
    if not isinstance(value, str) or value not in SERVICE_KEYS:
        return None
    return Service(value)

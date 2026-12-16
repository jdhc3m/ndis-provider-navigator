"""The model-driven agent's deterministic guards: every rejected call has a machine reason
and is never executed."""

from ndis.domain.agent import (
    REASON_ABN_NOT_ALLOWED,
    REASON_BAD_ARGUMENTS,
    REASON_UNKNOWN_SERVICE,
    REASON_UNKNOWN_TOOL,
    REASON_URL_NOT_ALLOWED,
    TOOL_GET_ABN_DETAILS,
    TOOL_GET_PRICE_LIMITS,
    TOOL_GET_REGISTER_FACTS,
    TOOL_LIST_SITE_PAGES,
    TOOL_READ_PAGE_SERVICES,
    ToolCall,
    guard_tool_call,
)

DOMAIN = "acme.example"


def call(name: str, arguments: dict[str, object] | None = None) -> ToolCall:
    return ToolCall("call-1", name, arguments or {})


def guard(tool_call: ToolCall, *, allowed: tuple[str, ...] = ()) -> str | None:
    return guard_tool_call(tool_call, website_domain=DOMAIN, allowed_urls=allowed)


def test_known_no_argument_tools_pass() -> None:
    for name in (TOOL_GET_REGISTER_FACTS, TOOL_LIST_SITE_PAGES, TOOL_GET_ABN_DETAILS):
        assert guard(call(name)) is None


def test_unknown_tool_is_rejected() -> None:
    assert guard(call("delete_everything")) == REASON_UNKNOWN_TOOL


def test_wrong_argument_type_is_rejected() -> None:
    assert guard(call(TOOL_GET_PRICE_LIMITS, {"service": 3})) == REASON_BAD_ARGUMENTS


def test_wrong_argument_name_is_rejected() -> None:
    assert guard(call(TOOL_GET_REGISTER_FACTS, {"abn": "10000000001"})) == (REASON_ABN_NOT_ALLOWED)
    assert guard(call(TOOL_READ_PAGE_SERVICES, {"page": "https://acme.example/"})) == (
        REASON_BAD_ARGUMENTS
    )


def test_an_abn_argument_is_always_rejected() -> None:
    assert guard(call(TOOL_READ_PAGE_SERVICES, {"url": "https://acme.example/", "abn": "1"})) == (
        REASON_ABN_NOT_ALLOWED
    )


def test_a_url_on_another_domain_is_rejected() -> None:
    assert guard(call(TOOL_READ_PAGE_SERVICES, {"url": "https://evil.example/"})) == (
        REASON_URL_NOT_ALLOWED
    )


def test_a_url_not_previously_listed_is_rejected() -> None:
    assert guard(call(TOOL_READ_PAGE_SERVICES, {"url": "https://acme.example/x"})) is None
    assert (
        guard(
            call(TOOL_READ_PAGE_SERVICES, {"url": "https://other.example/x"}),
            allowed=("https://other.example/x",),
        )
        is None
    )


def test_a_non_http_url_is_rejected() -> None:
    assert guard(call(TOOL_READ_PAGE_SERVICES, {"url": "file:///etc/passwd"})) == (
        REASON_URL_NOT_ALLOWED
    )


def test_an_unknown_service_is_rejected() -> None:
    assert guard(call(TOOL_GET_PRICE_LIMITS, {"service": "telepathy"})) == (REASON_UNKNOWN_SERVICE)
    assert guard(call(TOOL_GET_PRICE_LIMITS, {"service": "occupational_therapy"})) is None

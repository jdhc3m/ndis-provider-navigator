"""The ABN Lookup adapter (ticket 23): the total parser over the confirmed JSON shape, the
transient/malformed/not-configured error taxonomy, the request contract, and the guarantee
that the GUID never reaches a raised error, a log record or a dossier.

No network: every request goes through ``httpx.MockTransport``. Fixtures mirror the ABR's
JSON service (``callback({...})``) with the GUID removed.
"""

import logging

import httpx
import pytest

from ndis.adapters.abn_lookup import (
    ABN_LOOKUP_URL,
    JSONP_CALLBACK,
    AbnLookupRegistry,
    parse_details,
)
from ndis.adapters.web_pages import USER_AGENT
from ndis.application.research import AbnLookupError, AbnNotConfiguredError, TransientFetchError
from ndis.config import abn_lookup_configured, abn_lookup_guid

GUID = "sentinel-guid-do-not-leak"

ACTIVE_BODY = (
    "callback({"
    '"Abn":"74172177893",'
    '"AbnStatus":"Active",'
    '"AbnStatusEffectiveFrom":"1999-11-05",'
    '"Acn":"008672179",'
    '"AddressDate":"2013-04-17",'
    '"AddressPostcode":"2600",'
    '"AddressState":"ACT",'
    '"BusinessName":["Department of Industry"],'
    '"EntityName":"DEPARTMENT OF INDUSTRY, SCIENCE AND RESOURCES",'
    '"EntityTypeCode":"CGE",'
    '"EntityTypeName":"Commonwealth Government Entity",'
    '"Gst":"1999-07-01",'
    '"Message":""'
    "})"
)

CANCELLED_BODY = (
    "callback({"
    '"Abn":"12345678901",'
    '"AbnStatus":"Cancelled",'
    '"AbnStatusEffectiveFrom":"2015-06-30",'
    '"Acn":"",'
    '"AddressDate":null,'
    '"AddressPostcode":"",'
    '"AddressState":"",'
    '"BusinessName":[],'
    '"EntityName":"OLD EXAMPLE PTY LTD",'
    '"EntityTypeCode":"PRV",'
    '"EntityTypeName":"Australian Private Company",'
    '"Gst":null,'
    '"Message":""'
    "})"
)

UNKNOWN_BODY = (
    "callback({"
    '"Abn":"",'
    '"AbnStatus":"",'
    '"AbnStatusEffectiveFrom":"",'
    '"Acn":"",'
    '"AddressDate":null,'
    '"AddressPostcode":"",'
    '"AddressState":"",'
    '"BusinessName":[],'
    '"EntityName":"",'
    '"EntityTypeCode":"",'
    '"EntityTypeName":"",'
    '"Gst":null,'
    '"Message":"The GUID entered is not recognised as a Registered Party"'
    "})"
)


class CountingTransport:
    """A ``MockTransport`` handler that answers with one body and records every request."""

    def __init__(self, body: str = ACTIVE_BODY, status: int = 200) -> None:
        self.body = body
        self.status = status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, text=self.body)


def registry(handler, *, guid: str = GUID) -> AbnLookupRegistry:
    return AbnLookupRegistry(guid=guid, transport=httpx.MockTransport(handler))


def test_active_abn_parses_every_field() -> None:
    details = registry(CountingTransport(ACTIVE_BODY)).details("74172177893")
    assert details.abn == "74172177893"
    assert details.status == "Active"
    assert details.status_effective_from.isoformat() == "1999-11-05"  # type: ignore[union-attr]
    assert details.entity_name == "DEPARTMENT OF INDUSTRY, SCIENCE AND RESOURCES"
    assert details.entity_type == "Commonwealth Government Entity"
    assert details.gst_from.isoformat() == "1999-07-01"  # type: ignore[union-attr]
    assert details.state == "ACT"
    assert details.postcode == "2600"


def test_cancelled_abn_parses_with_blank_optionals() -> None:
    details = registry(CountingTransport(CANCELLED_BODY)).details("12345678901")
    assert details.status == "Cancelled"
    assert details.entity_name == "OLD EXAMPLE PTY LTD"
    assert details.gst_from is None
    assert details.state is None and details.postcode is None


def test_unknown_abn_is_a_typed_error() -> None:
    with pytest.raises(AbnLookupError):
        registry(CountingTransport(UNKNOWN_BODY)).details("99999999999")


def test_request_contract_url_params_and_user_agent() -> None:
    transport = CountingTransport(ACTIVE_BODY)
    registry(transport).details("74172177893")
    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert str(request.url.copy_with(query=None)) == ABN_LOOKUP_URL
    assert request.url.params["abn"] == "74172177893"
    assert request.url.params["callback"] == JSONP_CALLBACK
    assert request.url.params["guid"] == GUID
    assert request.headers["User-Agent"] == USER_AGENT


def test_timeout_is_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out", request=request)

    with pytest.raises(TransientFetchError):
        registry(handler).details("74172177893")


def test_connection_error_is_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(TransientFetchError):
        registry(handler).details("74172177893")


def test_server_error_is_transient_and_client_error_is_not() -> None:
    with pytest.raises(TransientFetchError):
        registry(CountingTransport(status=503)).details("74172177893")
    with pytest.raises(AbnLookupError):
        registry(CountingTransport(status=400, body="bad request")).details("74172177893")


def test_without_a_guid_no_request_is_made() -> None:
    transport = CountingTransport(ACTIVE_BODY)
    with pytest.raises(AbnNotConfiguredError):
        registry(transport, guid="").details("74172177893")
    assert transport.requests == []


@pytest.mark.parametrize(
    "body",
    [
        "callback({this is not json)",
        "callback([1, 2, 3])",
        "not a callback at all",
        "<html>Service unavailable</html>",
        "callback()",
        'callback({"Abn":"123","AbnStatus":""})',
        'callback({"Abn":"123","AbnStatus":"Active","AbnStatusEffectiveFrom":"soon"})',
        'callback({"Abn":123,"AbnStatus":"Active"})',
    ],
)
def test_malformed_bodies_are_typed_errors(body: str) -> None:
    with pytest.raises(AbnLookupError):
        parse_details(body)


def test_parse_accepts_a_trailing_semicolon_and_whitespace() -> None:
    details = parse_details(f"  {ACTIVE_BODY};\n")
    assert details.status == "Active"


def test_the_guid_never_reaches_a_raised_error_or_a_log(caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with caplog.at_level(logging.DEBUG), pytest.raises(TransientFetchError) as excinfo:
        registry(handler).details("74172177893")
    assert GUID not in str(excinfo.value)
    assert all(GUID not in record.getMessage() for record in caplog.records)


def test_a_successful_requests_log_carries_the_url_but_not_the_guid(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=ACTIVE_BODY)

    httpx_logger = logging.getLogger("httpx")
    monkeypatch.setattr(httpx_logger, "propagate", True)
    with caplog.at_level(logging.INFO, logger="httpx"):
        assert registry(handler).details("74172177893").status == "Active"
    httpx_records = [r for r in caplog.records if r.name.startswith("httpx")]
    assert httpx_records, "the httpx INFO request log must fire for this test to prove anything"
    assert any("AbnDetails.aspx" in record.getMessage() for record in httpx_records)
    assert all(GUID not in record.getMessage() for record in caplog.records)
    assert any("[redacted]" in record.getMessage() for record in httpx_records)


def test_config_reads_the_guid_but_only_reports_a_boolean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ABN_LOOKUP_GUID", raising=False)
    assert abn_lookup_guid() == ""
    assert abn_lookup_configured() is False
    monkeypatch.setenv("ABN_LOOKUP_GUID", f"  {GUID}  ")
    assert abn_lookup_guid() == GUID
    assert abn_lookup_configured() is True

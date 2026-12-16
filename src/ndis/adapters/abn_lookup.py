"""The ABN Lookup adapter over httpx: the Australian Business Register's facts for one ABN.

One request to the ABR's JSON service (``AbnDetails.aspx``), with the project's identifying
``User-Agent`` and the same connect/read timeout the page fetcher uses. The service answers
JSONP (``callback({...})``); the parser is total — every field is read through a checked
accessor, and any body that is not a business-entity record raises a typed ``AbnLookupError``
rather than crashing. A timeout, a dropped connection or a 5xx raises ``TransientFetchError``
so the graph's RetryPolicy can retry it.

The GUID travels only as a query parameter. It is never logged, never part of a raised
error's message and never reaches a finding or a dossier. Because httpx logs the full
request URL at INFO — and the URL carries the GUID — a logging filter redacts the GUID
from every ``httpx`` log record. With no GUID configured the adapter raises
``AbnNotConfiguredError`` before any request is made.
"""

import json
import logging
from datetime import date

import httpx

from ndis.adapters.web_pages import USER_AGENT
from ndis.application.research import (
    AbnLookupError,
    AbnNotConfiguredError,
    TransientFetchError,
)
from ndis.domain.research import AbnDetails

ABN_LOOKUP_URL = "https://abr.business.gov.au/json/AbnDetails.aspx"
JSONP_CALLBACK = "callback"
DEFAULT_TIMEOUT_SECONDS = 10.0
HTTPX_LOGGER = logging.getLogger("httpx")


class _GuidRedactor(logging.Filter):
    """Replace the GUID in any log record's rendered message with a placeholder."""

    def __init__(self, guid: str) -> None:
        super().__init__()
        self._guid = guid

    def filter(self, record: logging.LogRecord) -> bool:
        redacted = record.getMessage().replace(self._guid, "[redacted]")
        record.msg = redacted
        record.args = None
        return True


def _redact_guid_from_httpx_logs(guid: str) -> None:
    if not any(isinstance(existing, _GuidRedactor) for existing in HTTPX_LOGGER.filters):
        HTTPX_LOGGER.addFilter(_GuidRedactor(guid))


class AbnLookupRegistry:
    """``AbnRegistry`` over the ABN Lookup JSON service. ``transport`` is injectable for
    tests; production uses the default httpx transport."""

    def __init__(
        self,
        *,
        guid: str,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        user_agent: str = USER_AGENT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._guid = guid.strip()
        if self._guid:
            _redact_guid_from_httpx_logs(self._guid)
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout),
            headers={"User-Agent": user_agent},
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def details(self, abn: str) -> AbnDetails:
        """The ABR facts for one ABN. Raises ``AbnNotConfiguredError`` without a request
        when the GUID is empty, ``TransientFetchError`` on a transient failure, and
        ``AbnLookupError`` when the body cannot be read."""
        if not self._guid:
            raise AbnNotConfiguredError("no ABN Lookup GUID is configured")
        try:
            response = self._client.get(
                ABN_LOOKUP_URL,
                params={"abn": abn, "callback": JSONP_CALLBACK, "guid": self._guid},
            )
        except httpx.TimeoutException as exc:
            raise TransientFetchError("ABN Lookup request timed out") from exc
        except httpx.TransportError as exc:
            raise TransientFetchError("ABN Lookup connection failed") from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise AbnLookupError("ABN Lookup request could not be sent") from exc
        if response.status_code >= 500:
            raise TransientFetchError(f"ABN Lookup answered {response.status_code}")
        if response.status_code >= 400:
            raise AbnLookupError(f"ABN Lookup answered {response.status_code}")
        return parse_details(response.text)


def parse_details(body: str) -> AbnDetails:
    """The total parser for one ABN Lookup answer. Wraps the JSONP ``callback({...})``
    envelope, requires a business-entity record, and reads every field through a checked
    accessor; anything else raises ``AbnLookupError``."""
    payload = _decode_envelope(body)
    abn = _required_text(payload, "Abn")
    status = _required_text(payload, "AbnStatus")
    return AbnDetails(
        abn=abn,
        status=status,
        status_effective_from=_optional_date(payload, "AbnStatusEffectiveFrom"),
        entity_name=_optional_text(payload, "EntityName"),
        entity_type=_optional_text(payload, "EntityTypeName"),
        gst_from=_optional_date(payload, "Gst"),
        state=_optional_text(payload, "AddressState") or None,
        postcode=_optional_text(payload, "AddressPostcode") or None,
    )


def _decode_envelope(body: str) -> dict[str, object]:
    stripped = body.strip()
    if stripped.endswith(";"):
        stripped = stripped[:-1].rstrip()
    prefix = f"{JSONP_CALLBACK}("
    if not stripped.startswith(prefix) or not stripped.endswith(")"):
        raise AbnLookupError("ABN Lookup body was not the expected JSONP envelope")
    try:
        payload = json.loads(stripped[len(prefix) : -1])
    except json.JSONDecodeError as exc:
        raise AbnLookupError("ABN Lookup body was not valid JSON") from exc
    if not isinstance(payload, dict):
        raise AbnLookupError("ABN Lookup body was not an object")
    return payload


def _required_text(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise AbnLookupError(f"ABN Lookup answer had no {key}")
    return value.strip()


def _optional_text(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise AbnLookupError(f"ABN Lookup answer had a non-text {key}")
    return value.strip()


def _optional_date(payload: dict[str, object], key: str) -> date | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise AbnLookupError(f"ABN Lookup answer had a non-text {key}")
    text = value.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise AbnLookupError(f"ABN Lookup answer had an unreadable {key}") from exc

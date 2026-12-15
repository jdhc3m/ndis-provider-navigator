"""Pure rules for parsing one natural-language question into an ``Intent``, and for the
refusals that come before any execution.

The model's JSON is untrusted input, exactly as in ticket 05: the parser is total (it
never raises on model output) and every part it parses is validated against fixed
vocabularies. Anything it cannot understand is dropped into machine-readable rejection
reasons, so a malformed or adversarial question can only ever produce a fail-safe
response — never a crash and never a half-understood execution.
"""

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from ndis.domain.entities import Remoteness
from ndis.domain.register import REGISTRATION_STATUSES, STATES

# A rule question echoed by the model longer than this is not the user's question (the
# HTTP layer caps questions at the same length); longer text is dropped.
MAX_RULE_QUESTION_CHARS = 500
MAX_GROUP_CHARS = 120
MAX_ITEM_CHARS = 60
# A service phrase longer than this is not a service name; the same cap is enforced by
# the search use case (domain/service_search.py carries the matching itself).
MAX_SERVICE_CHARS = 80
# A locality name longer than this is not a suburb; the cap lives in domain/locality.py
# with the resolver that consumes it.
MAX_LOCALITY_CHARS = 80
# A provider name longer than this is not a business name a question writes; the same
# ceiling the /research endpoint's own name handling keeps.
MAX_PROVIDER_NAME_CHARS = 120

REFUSAL_DECISION_REQUEST = "decision_request"
REFUSAL_INTENT_UNPARSEABLE = "intent_unparseable"
REFUSAL_EMPTY_INTENT = "empty_intent"
# The machine reason /ask refuses a provider-facts question: the research of one named
# provider runs in the chat (ticket 22) and through POST /research, never in /ask.
REFUSAL_PROVIDER_LOOKUP_UNSUPPORTED = "provider_lookup_unsupported"
PROVIDER_LOOKUP_UNSUPPORTED_EXPLANATION = (
    "This system researches one named provider only in the chat, where the run can show "
    "the register facts, the provider's own website evidence and the price limits. Here "
    "it answers provider filters, price limits and the NDIS pricing arrangements."
)

# The machine reason for a model-supplied postcode that does not appear in the question
# text: the guard treats it as invented, and nothing executes with it.
REJECTION_POSTCODE_NOT_IN_QUESTION = "postcode_not_in_question"

# The machine reason for a model-supplied support item number that does not appear in the
# question text: the model must never supply a code, so an item the question does not
# name is invented and the whole price query is dropped before anything is looked up.
REJECTION_ITEM_NOT_IN_QUESTION = "item_not_in_question"

# The machine reasons a model-supplied provider lookup can be rejected on (ticket 22):
# an ABN is accepted only when those 11 digits appear in the question text or belong to
# a provider shown earlier in the same conversation; a name is accepted only when it
# appears in the question text. Anything else is invented — the model never supplies an
# identifier from memory — and nothing is researched.
REJECTION_PROVIDER_ABN_NOT_IN_CONTEXT = "provider_abn_not_in_context"
REJECTION_PROVIDER_NAME_NOT_IN_QUESTION = "provider_name_not_in_question"
REJECTION_PROVIDER_LOOKUP_INVALID = "provider_lookup_invalid"
PROVIDER_LOOKUP_REJECTIONS = frozenset(
    {
        REJECTION_PROVIDER_ABN_NOT_IN_CONTEXT,
        REJECTION_PROVIDER_NAME_NOT_IN_QUESTION,
        REJECTION_PROVIDER_LOOKUP_INVALID,
    }
)

PROVIDER_LOOKUP_REJECTION_EXPLANATIONS: Mapping[str, str] = {
    REJECTION_PROVIDER_ABN_NOT_IN_CONTEXT: (
        "This system researches only a provider whose ABN appears in your message or "
        "that it already showed you in this conversation — it never takes an ABN on "
        "faith. Name the provider and its ABN, or pick one from a search answer."
    ),
    REJECTION_PROVIDER_NAME_NOT_IN_QUESTION: (
        "This system researches a provider whose name appears in your question. Name "
        "the provider you want facts about."
    ),
    REJECTION_PROVIDER_LOOKUP_INVALID: (
        "The provider lookup could not be understood. Name one provider, by name or by "
        "its 11-digit ABN."
    ),
}

DECISION_REFUSAL_EXPLANATION = (
    "This system does not make recommendations and does not make funding decisions. "
    "It reports provider-register facts, published price limits and the NDIS pricing "
    "arrangements, and leaves every choice to you."
)
EMPTY_INTENT_EXPLANATION = (
    "The question could not be mapped to anything this system answers: provider-register "
    "filters, a support-item price limit, or the NDIS pricing rules. Try naming a state, "
    "postcode or registration group, a support item number or a service name, or a "
    "question about the pricing arrangements."
)
INTENT_UNPARSEABLE_EXPLANATION = (
    "The question could not be understood as a structured request. Try again in plainer "
    "words: name a state, postcode or registration group, a support item number or a "
    "service name, or ask about the NDIS pricing arrangements."
)


@dataclass(frozen=True)
class ProviderFilters:
    """Register filters parsed from a question; every part is ``None`` when unstated.

    ``locality`` is the suburb name exactly as the question wrote it; turning it into a
    postcode is the resolver's job, never the model's."""

    state: str | None = None
    postcode: str | None = None
    locality: str | None = None
    group: str | None = None
    status: str | None = None
    brisbane_area: bool | None = None

    def stated(self) -> bool:
        """False when no filter is actually set, so an all-null object is no query."""
        return any(
            value is not None
            for value in (
                self.state,
                self.postcode,
                self.locality,
                self.group,
                self.status,
                self.brisbane_area,
            )
        )


@dataclass(frozen=True)
class PriceQuery:
    """One price question: the support item number the question itself states, or the
    service phrase as the user wrote it, for one state.

    ``state`` is ``None`` when the question states none — the national tier applies, the
    2026-27 catalogue publishes no per-state prices, so that invents nothing.
    ``remoteness`` is ``None`` when unstated. When both ``item`` and ``service`` are set
    (the question contains a number and names a service) the item decides the answer and
    the phrase is kept for disclosure."""

    item: str | None = None
    service: str | None = None
    state: str | None = None
    remoteness: str | None = None


@dataclass(frozen=True)
class ProviderLookup:
    """One provider the user wants facts about, exactly as the question named it: the
    name as written (``None`` when the question named only an ABN) and the 11-digit ABN
    (``None`` when the question named only a name). The guards in :func:`parse_intent`
    have already verified both against the question text and the conversation, so an
    accepted lookup is grounded in what the user actually said or was shown."""

    name: str | None = None
    abn: str | None = None

    def identifies(self) -> str:
        """The identifier the research runs on: the ABN when present, the name otherwise."""
        return self.abn or self.name or ""


@dataclass(frozen=True)
class Intent:
    """What the question asked for. Every part is optional; an intent with nothing set
    and ``decision_request`` false is empty and nothing is executed."""

    provider_filters: ProviderFilters | None = None
    price_query: PriceQuery | None = None
    rule_question: str | None = None
    provider_lookup: ProviderLookup | None = None
    decision_request: bool = False

    def empty(self) -> bool:
        return (
            self.provider_filters is None
            and self.price_query is None
            and self.rule_question is None
            and self.provider_lookup is None
            and not self.decision_request
        )


@dataclass(frozen=True)
class ParsedIntent:
    """What survived parsing the model's payload; ``rejected`` holds short machine
    reasons for every dropped part. ``intent`` is ``None`` only for payloads that are not
    a JSON object at all."""

    intent: Intent | None
    rejected: tuple[str, ...] = ()


def parsed_intent_document(parsed: ParsedIntent) -> dict[str, Any]:
    """The parsed intent as the JSON-plain document a checkpointed state carries: the
    same fields the dataclasses hold, every filter part spelled out (``None`` when
    unstated). :func:`parsed_intent_of` rebuilds the exact same object from it."""
    intent = parsed.intent
    filters = None if intent is None else intent.provider_filters
    price = None if intent is None else intent.price_query
    lookup = None if intent is None else intent.provider_lookup
    return {
        "intent": None
        if intent is None
        else {
            "provider_filters": None
            if filters is None
            else {
                "state": filters.state,
                "postcode": filters.postcode,
                "locality": filters.locality,
                "group": filters.group,
                "status": filters.status,
                "brisbane_area": filters.brisbane_area,
            },
            "price_query": None
            if price is None
            else {
                "item": price.item,
                "service": price.service,
                "state": price.state,
                "remoteness": price.remoteness,
            },
            "rule_question": intent.rule_question,
            "provider_lookup": None if lookup is None else {"name": lookup.name, "abn": lookup.abn},
            "decision_request": intent.decision_request,
        },
        "rejected": list(parsed.rejected),
    }


def parsed_intent_of(document: Mapping[str, Any]) -> ParsedIntent:
    """The :class:`ParsedIntent` a :func:`parsed_intent_document` document carries,
    rebuilt field by field — the pure inverse, so a graph node can hand a checkpointed
    parse to the next stage without the parsed intent ever entering the checkpoint."""
    intent = document.get("intent")
    if intent is None:
        return ParsedIntent(None, tuple(document.get("rejected") or ()))
    filters = intent.get("provider_filters")
    price = intent.get("price_query")
    lookup = intent.get("provider_lookup")
    return ParsedIntent(
        Intent(
            provider_filters=None
            if filters is None
            else ProviderFilters(
                state=filters.get("state"),
                postcode=filters.get("postcode"),
                locality=filters.get("locality"),
                group=filters.get("group"),
                status=filters.get("status"),
                brisbane_area=filters.get("brisbane_area"),
            ),
            price_query=None
            if price is None
            else PriceQuery(
                item=price.get("item"),
                service=price.get("service"),
                state=price.get("state"),
                remoteness=price.get("remoteness"),
            ),
            rule_question=intent.get("rule_question"),
            provider_lookup=None
            if lookup is None
            else ProviderLookup(
                name=lookup.get("name"),
                abn=lookup.get("abn"),
            ),
            decision_request=bool(intent.get("decision_request")),
        ),
        tuple(document.get("rejected") or ()),
    )


def _valid_postcode(value: str) -> bool:
    return value.isdigit() and len(value) == 4


def postcode_in_question(question: str, postcode: str) -> bool:
    """True when ``postcode`` appears in the question as a number of its own — not as a
    slice of a longer digit run (``14101`` does not contain ``4101`` as a postcode). The
    guard for a model-supplied ``postcode``: one the question never states is invented
    and must never execute."""
    return re.search(rf"(?<!\d){re.escape(postcode)}(?!\d)", question) is not None


def item_in_question(question: str, item: str) -> bool:
    """True when the item number appears in the question text at all (case-insensitive:
    the catalogue writes numbers with digits, underscores and trailing letters, and a
    question copies them verbatim). The guard for a model-supplied ``item``: one the
    question never states is invented — the model must never supply a code — and the
    whole price query is dropped before anything is looked up."""
    return item.casefold() in question.casefold()


def abn_in_question(question: str, abn: str) -> bool:
    """True when the 11-digit ABN appears in the question as a digit run of its own —
    not as a slice of a longer digit run — in the text as written or with its whitespace
    removed (a question may write the ABN spaced, as ``12 345 678 901``; the digits in
    order are still the user's own). The guard for a model-supplied lookup ABN, together
    with the conversation's shown providers: an ABN the user never saw and never typed is
    invented, and the model must never supply one from memory."""
    pattern = rf"(?<!\d){re.escape(abn)}(?!\d)"
    if re.search(pattern, question) is not None:
        return True
    return re.search(pattern, re.sub(r"\s+", "", question)) is not None


def abns_in_text(text: str) -> frozenset[str]:
    """Every 11-digit run of its own in a text: the ABNs the user typed into one
    message, which ground a lookup exactly as the shown providers do."""
    return frozenset(
        match.group(0) for match in re.finditer(r"(?<!\d)\d{11}(?!\d)", re.sub(r"\s+", "", text))
    )


def provider_name_in_question(question: str, name: str) -> bool:
    """True when the provider name appears in the question text at all (case-insensitive:
    the model copies the name as the question writes it, and the question may capitalise
    it differently). The guard for a model-supplied lookup name: one the question never
    states is invented, and nothing is researched for it."""
    return name.casefold() in question.casefold()


def lookup_rejection_of(parsed: ParsedIntent) -> str | None:
    """The provider-lookup rejection a turn must be refused on, or ``None``: the first
    lookup rejection among the parse's reasons when the intent ended up empty, so a turn
    that only wanted a rejected lookup is refused for its own reason instead of the
    generic empty-intent one. An intent with anything else executable runs it, and the
    rejection is disclosed among the parse rejections."""
    intent = parsed.intent
    if intent is None or not intent.empty():
        return None
    for reason in parsed.rejected:
        if reason in PROVIDER_LOOKUP_REJECTIONS:
            return reason
    return None


def _canonical_status(value: str) -> str | None:
    known = {status.lower(): status for status in REGISTRATION_STATUSES}
    return known.get(value.strip().lower())


def _provider_filters(document: object, rejected: list[str]) -> ProviderFilters | None:
    """The parsed filters, or ``None``. One unusable field drops the whole filter set:
    half-understood filters must never execute."""
    if document is None:
        return None
    if not isinstance(document, dict):
        rejected.append("provider_filters_not_object")
        return None
    state = document.get("state")
    if state is not None and (not isinstance(state, str) or state.strip().upper() not in STATES):
        rejected.append("provider_filters_invalid")
        return None
    postcode = document.get("postcode")
    if postcode is not None and (
        not isinstance(postcode, str) or not _valid_postcode(postcode.strip())
    ):
        rejected.append("provider_filters_invalid")
        return None
    locality = document.get("locality")
    if locality is not None and (
        not isinstance(locality, str) or not 0 < len(locality.strip()) <= MAX_LOCALITY_CHARS
    ):
        rejected.append("provider_filters_invalid")
        return None
    group = document.get("group")
    if group is not None and (
        not isinstance(group, str) or not 0 < len(group.strip()) <= MAX_GROUP_CHARS
    ):
        rejected.append("provider_filters_invalid")
        return None
    status = document.get("status")
    if status is not None and (not isinstance(status, str) or _canonical_status(status) is None):
        rejected.append("provider_filters_invalid")
        return None
    brisbane_area = document.get("brisbane_area")
    if brisbane_area is not None and not isinstance(brisbane_area, bool):
        rejected.append("provider_filters_invalid")
        return None
    filters = ProviderFilters(
        state=state.strip().upper() if isinstance(state, str) else None,
        postcode=postcode.strip() if isinstance(postcode, str) else None,
        locality=locality.strip() if isinstance(locality, str) else None,
        group=group.strip() if isinstance(group, str) else None,
        status=_canonical_status(status) if isinstance(status, str) else None,
        brisbane_area=brisbane_area,
    )
    if not filters.stated():
        rejected.append("provider_filters_empty")
        return None
    return filters


def _price_query(document: object, rejected: list[str], question: str | None) -> PriceQuery | None:
    """The parsed price query, or ``None``; one unusable field drops the whole query.

    The model supplies either an item number (only when the question itself states one —
    anything else is invented and the whole query is dropped with
    ``item_not_in_question`` before anything is looked up) or the service phrase as the
    user wrote it. The state is optional: none stated means the national tier."""
    if document is None:
        return None
    if not isinstance(document, dict):
        rejected.append("price_query_not_object")
        return None
    item = document.get("item")
    if item is not None and (
        not isinstance(item, str) or not 0 < len(item.strip()) <= MAX_ITEM_CHARS
    ):
        rejected.append("price_query_invalid")
        return None
    service = document.get("service")
    if service is not None and (
        not isinstance(service, str) or not 0 < len(service.strip()) <= MAX_SERVICE_CHARS
    ):
        rejected.append("price_query_invalid")
        return None
    state = document.get("state")
    if state is not None and (not isinstance(state, str) or state.strip().upper() not in STATES):
        rejected.append("price_query_invalid")
        return None
    remoteness = document.get("remoteness")
    if remoteness is not None:
        if not isinstance(remoteness, str) or remoteness.strip().lower() not in {
            tier.value for tier in Remoteness
        }:
            rejected.append("price_query_invalid")
            return None
    if item is None and service is None:
        rejected.append("price_query_empty")
        return None
    if item is not None and (question is None or not item_in_question(question, item.strip())):
        # The model must never supply a code: an item the question does not name is
        # invented. Without the question there is nothing to verify against, so an item
        # fails safe there too; nothing in the query executes and nothing is looked up.
        rejected.append(REJECTION_ITEM_NOT_IN_QUESTION)
        return None
    return PriceQuery(
        item=item.strip() if isinstance(item, str) else None,
        service=service.strip() if isinstance(service, str) else None,
        state=state.strip().upper() if isinstance(state, str) else None,
        remoteness=remoteness.strip().lower() if isinstance(remoteness, str) else None,
    )


def _rule_question(value: object, rejected: list[str]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        rejected.append("rule_question_not_string")
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > MAX_RULE_QUESTION_CHARS:
        rejected.append("rule_question_too_long")
        return None
    return text


def _provider_lookup(
    document: object,
    rejected: list[str],
    question: str | None,
    thread_abns: Collection[str],
) -> ProviderLookup | None:
    """The parsed provider lookup, or ``None``. Shape first (one unusable field drops
    the whole lookup), then the grounding guards: an ABN is accepted only when its 11
    digits appear in the question text or belong to a provider shown earlier in the
    conversation, and a name only when it appears in the question text. Anything else
    the model returned is invented, the lookup is dropped with its machine reason, and
    nothing is researched."""
    if document is None:
        return None
    if not isinstance(document, dict):
        rejected.append(REJECTION_PROVIDER_LOOKUP_INVALID)
        return None
    name = document.get("name")
    if name is not None and (
        not isinstance(name, str) or not 0 < len(name.strip()) <= MAX_PROVIDER_NAME_CHARS
    ):
        rejected.append(REJECTION_PROVIDER_LOOKUP_INVALID)
        return None
    abn = document.get("abn")
    if abn is not None and (
        not isinstance(abn, str) or not (abn.strip().isdigit() and len(abn.strip()) == 11)
    ):
        rejected.append(REJECTION_PROVIDER_LOOKUP_INVALID)
        return None
    if name is None and abn is None:
        # A lookup with neither field is no lookup at all — the model echoing the shape's
        # nulls, which it does for every non-lookup question. Dropped silently, so an
        # empty intent still refuses as ``empty_intent`` rather than as a lookup error.
        return None
    known = frozenset(thread_abns)
    rejections: list[str] = []
    if abn is not None and not (
        (question is not None and abn_in_question(question, abn.strip())) or abn.strip() in known
    ):
        rejections.append(REJECTION_PROVIDER_ABN_NOT_IN_CONTEXT)
    if name is not None and (
        question is None or not provider_name_in_question(question, name.strip())
    ):
        rejections.append(REJECTION_PROVIDER_NAME_NOT_IN_QUESTION)
    if rejections:
        rejected.extend(rejections)
        return None
    return ProviderLookup(
        name=name.strip() if isinstance(name, str) else None,
        abn=abn.strip() if isinstance(abn, str) else None,
    )


def parse_intent(
    payload: str, question: str | None = None, thread_abns: Collection[str] = ()
) -> ParsedIntent:
    """Parse the model's intent JSON. Total: any structural surprise becomes a rejection
    reason, never an exception, so a bad model answer can only lose its own data.

    Field values are validated against the register's states and statuses, the four-digit
    postcode shape and the remoteness tiers; an unusable field drops its whole part so
    nothing half-understood is executed. When ``question`` is given, a model-supplied
    support item number must appear in it verbatim — the item guard — or the whole price
    query is dropped with ``item_not_in_question``; the model never supplies a code. The
    same holds for a provider lookup (ticket 22): an ABN must appear in the question
    text or belong to one of ``thread_abns`` — the providers the conversation already
    showed — and a name must appear in the question text; anything else is dropped with
    its machine reason and nothing is researched."""
    try:
        document = json.loads(payload)
    except (json.JSONDecodeError, ValueError):
        return ParsedIntent(None, ("not_json",))
    if not isinstance(document, dict):
        return ParsedIntent(None, ("not_object",))

    rejected: list[str] = []
    decision_request = document.get("decision_request")
    if decision_request is not None and not isinstance(decision_request, bool):
        rejected.append("decision_request_not_bool")
        decision_request = False
    return ParsedIntent(
        Intent(
            provider_filters=_provider_filters(document.get("provider_filters"), rejected),
            price_query=_price_query(document.get("price_query"), rejected, question),
            rule_question=_rule_question(document.get("rule_question"), rejected),
            provider_lookup=_provider_lookup(
                document.get("provider_lookup"), rejected, question, thread_abns
            ),
            decision_request=bool(decision_request),
        ),
        tuple(rejected),
    )

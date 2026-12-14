"""The pure chunk-to-event mapping (ticket 19): an updates chunk, a custom chunk, a
subgraph chunk, an interrupt and a failure each map to the one display-only event the
stream sends — and no event carries page text or a raw model payload."""

from typing import Any

from langgraph.types import Interrupt

from ndis.adapters.graphs.stream_events import (
    MODEL_ERROR,
    STREAM_ERROR,
    error_event_of,
    stream_event_of,
)
from ndis.api.schemas import ErrorEvent, NeedsInputEvent, ProgressEvent, StepEvent
from ndis.application.ask import Step
from ndis.application.extraction import LlmError

STEP = Step("provider_filter", "postcode=4101", "2 of 2 matching providers", 7)
PARSE_STEP = {
    "kind": "intent_parse",
    "input_summary": "question (26 chars)",
    "output_summary": "provider_filters",
    "ms": 412,
    "input_tokens": 100,
    "output_tokens": 40,
    "cost_usd": 0.0002,
}


def updates(node: str, update: Any, *, ns: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"type": "updates", "ns": ns, "data": {node: update}}


def test_an_updates_chunk_maps_to_a_step_event_with_the_steps_own_summary() -> None:
    event = stream_event_of(
        updates("providers", {"providers": (), "steps": [STEP]}), thread_id="t", state={}
    )
    assert event == StepEvent(node="providers", summary="2 of 2 matching providers", ms=7)


def test_a_chat_parse_step_document_maps_to_a_step_event_too() -> None:
    event = stream_event_of(
        updates("parse_intent", {"parse_step": PARSE_STEP}), thread_id="t", state={}
    )
    assert event == StepEvent(node="parse_intent", summary="provider_filters", ms=412)


def test_an_updates_chunk_with_no_step_maps_to_nothing() -> None:
    assert stream_event_of(updates("remember_turn", {"turns": []}), thread_id="t", state={}) is None
    assert stream_event_of(updates("precheck_locality", None), thread_id="t", state={}) is None
    assert stream_event_of(updates("parse_intent", {}), thread_id="t", state={}) is None


def test_a_custom_chunk_maps_to_a_progress_event() -> None:
    plain = stream_event_of(
        {"type": "custom", "ns": (), "data": "checked the place"}, thread_id="t", state={}
    )
    assert plain == ProgressEvent(message="checked the place")
    wrapped = stream_event_of(
        {"type": "custom", "ns": (), "data": {"message": "one moment"}}, thread_id="t", state={}
    )
    assert wrapped == ProgressEvent(message="one moment")
    assert stream_event_of({"type": "custom", "ns": (), "data": 3}, thread_id="t", state={}) is None


def test_a_subgraph_chunk_maps_like_any_other_step() -> None:
    update = {
        "services": {},
        "page_texts": {},
        "steps": [Step("evidence", "2 providers", "0 verified mentions", 0)],
    }
    event = stream_event_of(updates("evidence", update, ns=("ask:abc",)), thread_id="t", state={})
    assert event == StepEvent(node="evidence", summary="0 verified mentions", ms=0)


def test_an_interrupt_chunk_maps_to_a_needs_input_event() -> None:
    payload = {
        "kind": "choose_locality",
        "question": 'Which "Paddington" do you mean?',
        "options": [{"id": "nsw-2021", "label": "NSW 2021"}],
    }
    chunk = {"type": "updates", "ns": (), "data": {"__interrupt__": (Interrupt(value=payload),)}}
    event = stream_event_of(chunk, thread_id="t1", state={"message": "plan managers in Paddington"})
    assert isinstance(event, NeedsInputEvent)
    assert event.type == "needs_input"
    assert event.thread_id == "t1"
    assert event.standalone_question == "plan managers in Paddington"
    assert event.answer is None
    assert event.pending is not None and event.pending.options[0].id == "nsw-2021"


def test_an_interrupt_that_is_not_a_locality_question_maps_to_nothing() -> None:
    chunk = {"type": "updates", "ns": (), "data": {"__interrupt__": (Interrupt(value={"k": 1}),)}}
    assert stream_event_of(chunk, thread_id="t", state={}) is None


def test_a_failure_maps_to_an_error_event_with_the_failure_kind() -> None:
    model = stream_event_of(LlmError("endpoint down"), thread_id="t", state={})
    assert model == ErrorEvent(reason=MODEL_ERROR, message="endpoint down")
    other = stream_event_of(RuntimeError("boom"), thread_id="t", state={})
    assert other == ErrorEvent(reason=STREAM_ERROR, message="boom")
    assert error_event_of(LlmError("x")) == ErrorEvent(reason=MODEL_ERROR, message="x")


def test_an_unknown_stream_mode_or_malformed_chunk_maps_to_nothing() -> None:
    values = {"type": "values", "ns": (), "data": {}}
    malformed = {"type": "updates", "ns": (), "data": None}
    assert stream_event_of(values, thread_id="t", state={}) is None
    assert stream_event_of(malformed, thread_id="t", state={}) is None


def test_the_display_events_carry_only_their_own_fields() -> None:
    assert set(StepEvent.model_fields) == {"type", "node", "summary", "ms"}
    assert set(ProgressEvent.model_fields) == {"type", "message"}
    assert set(ErrorEvent.model_fields) == {"type", "reason", "message"}


def test_no_step_event_carries_page_text() -> None:
    page = "SECRET PAGE BODY the stream must never send"
    update = {
        "steps": [Step("evidence", "2 providers", "0 verified mentions", 0)],
        "page_texts": {("10000000001", "https://x.example/"): page},
    }
    event = stream_event_of(updates("evidence", update), thread_id="t", state={})
    assert event is not None
    assert page not in event.model_dump_json()

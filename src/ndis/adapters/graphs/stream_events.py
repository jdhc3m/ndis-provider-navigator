"""The pure chunk-to-event mapping for a streamed chat turn (ticket 19).

``LangGraph.stream(..., stream_mode=["updates", "custom"], version="v2", subgraphs=True)``
yields one dict per event: ``{"type": ..., "ns": ..., "data": ...}``. This module turns
those chunks — and, at the end, the run's failure — into the display-only events the chat
streams to the page. It is a plain function over plain data, so it is testable without
building a graph, and it never forwards a chunk's raw payload: only the short summaries a
node's own :class:`~ndis.application.ask.Step` already records, a custom progress string, or
the terminal pending-question payload leave it. The final ``answer`` event is assembled by
the API, which owns the ``POST /chat`` reply shape.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from ndis.api.schemas import (
    ChatStreamEvent,
    ErrorEvent,
    NeedsInputEvent,
    PendingOut,
    ProgressEvent,
    StepEvent,
)
from ndis.application.ask import Step
from ndis.application.chat import pending_question_of, standalone_question_of
from ndis.application.extraction import BudgetExhausted, LlmError
from ndis.application.pricing import EmbeddingError

# The machine reason a failed run carries: a model-call failure the plain endpoints map to
# a 502, versus any other failure of the run itself.
MODEL_ERROR = "model_error"
STREAM_ERROR = "stream_error"


def error_event_of(failure: BaseException) -> ErrorEvent:
    """The single error event a failed run ends with: the machine reason for the failure
    kind, and its message."""
    reason = (
        MODEL_ERROR
        if isinstance(failure, LlmError | EmbeddingError | BudgetExhausted)
        else STREAM_ERROR
    )
    return ErrorEvent(reason=reason, message=str(failure))


def stream_event_of(
    chunk: Mapping[str, Any] | BaseException,
    *,
    thread_id: str,
    state: Mapping[str, Any],
) -> ChatStreamEvent | None:
    """The event one stream chunk (or a run failure) maps to, or ``None`` when the chunk
    carries nothing for the page — a node that ran but recorded no step, or a stream mode
    this turn does not use.

    ``thread_id`` and ``state`` are the chat turn's context: they only matter for the
    interrupt chunk, whose ``needs_input`` event repeats the paused turn's disclosure.
    """
    if isinstance(chunk, BaseException):
        return error_event_of(chunk)
    kind = chunk.get("type")
    if kind == "custom":
        return progress_event_of(chunk.get("data"))
    if kind != "updates":
        return None
    data = chunk.get("data")
    if not isinstance(data, Mapping):
        return None
    interrupts = data.get("__interrupt__")
    if interrupts:
        return needs_input_event_of(interrupts, thread_id=thread_id, state=state)
    for node, update in data.items():
        if isinstance(update, Mapping):
            step = _step_summary(update)
            if step is not None:
                summary, ms = step
                return StepEvent(node=str(node), summary=summary, ms=ms)
    return None


def progress_event_of(data: object) -> ProgressEvent | None:
    """A custom chunk's data as a progress event: a plain string, or a mapping carrying a
    ``message`` string. Anything else carries nothing the page can show."""
    if isinstance(data, str):
        return ProgressEvent(message=data)
    if isinstance(data, Mapping):
        message = data.get("message")
        if isinstance(message, str):
            return ProgressEvent(message=message)
    return None


def needs_input_event_of(
    interrupts: Sequence[object], *, thread_id: str, state: Mapping[str, Any]
) -> NeedsInputEvent | None:
    """The paused turn a run's interrupts carry as the terminal ``needs_input`` event, or
    ``None`` when none of them is this use case's pending question."""
    value = pending_question_of(interrupts)
    if value is None:
        return None
    return NeedsInputEvent(
        thread_id=thread_id,
        status="needs_input",
        standalone_question=standalone_question_of(state) or None,
        rewritten=bool(state.get("rewritten", False)),
        rewrite_reason=state.get("rewrite_reason"),
        answer=None,
        pending=PendingOut.model_validate(value),
    )


def _step_summary(update: Mapping[str, Any]) -> tuple[str, int] | None:
    """The ``(output summary, ms)`` of the step a node's update records: the sections'
    ``steps`` list (a :class:`~ndis.application.ask.Step` in the same process, or its
    document), or the chat graph's own ``parse_step`` document."""
    steps = update.get("steps")
    if steps:
        return _summary_of(steps[-1])
    parse_step = update.get("parse_step")
    if parse_step is not None:
        return _summary_of(parse_step)
    return None


def _summary_of(step: object) -> tuple[str, int] | None:
    """A step's output summary and milliseconds, from a ``Step`` or its document."""
    if isinstance(step, Step):
        return step.output_summary, step.ms
    if isinstance(step, Mapping):
        return str(step.get("output_summary", "")), int(step.get("ms", 0))
    return None

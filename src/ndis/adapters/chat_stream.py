"""Server-Sent Events for the streamed chat turn (ticket 19).

The chat page cannot use ``EventSource`` (it only does GETs), so a streamed turn is one
long ``POST`` response of small ``event:``/``data:`` blocks that the page reads with
``fetch`` and a ``ReadableStream``. This module owns the mechanics: the response class, the
SSE block encoding, and the worker that runs the graph under the chat lock and relays each
event to the request thread.

The run happens in its own thread so a client that disconnects mid-run only stops the
reader — the run still finishes, the ``finally`` releases the lock, and the conversation
stays usable. Every payload is a display-only event from
:mod:`ndis.adapters.graphs.stream_events`; the terminal one is the exact reply the plain
``POST /chat`` would have returned.
"""

import queue
import threading
from collections.abc import Iterator, Mapping
from typing import Any

from fastapi.responses import StreamingResponse
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph

from ndis.adapters.graphs.stream_events import error_event_of, stream_event_of
from ndis.api.schemas import (
    AnswerEvent,
    AskOut,
    ChatOut,
    DossierOut,
    ErrorEvent,
    NeedsInputEvent,
    PendingOut,
)
from ndis.application.chat import (
    NOTHING_PENDING,
    THREAD_FULL,
    THREAD_NOT_FOUND,
    pending_question_of,
    standalone_question_of,
    thread_is_full,
    thread_turns,
)
from ndis.application.extraction import BudgetExhausted, LlmError
from ndis.application.pricing import EmbeddingError


class EventStreamResponse(StreamingResponse):
    """A Server-Sent Events response. The media type is declared here so the OpenAPI
    document the page's generated types come from names it too. The headers keep
    intermediaries from buffering the stream (the Cloud Run proxy honours X-Accel-Buffering)."""

    media_type = "text/event-stream"

    def __init__(
        self,
        content: Any,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
        background: Any = None,
    ) -> None:
        merged: dict[str, str] = {
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        }
        if headers is not None:
            merged.update(headers)
        super().__init__(
            content,
            status_code=status_code,
            headers=merged,
            media_type=media_type,
            background=background,
        )


def chat_turn_outcome(
    thread_id: str, final: Mapping[str, Any], state: Mapping[str, Any]
) -> ChatOut:
    """One turn's response: the completed turn when the graph stored one, or the pending
    question it stopped on — ``needs_input`` with no answer. Shared by the plain endpoints
    and by the stream's terminal event, so both answer with the exact same payload."""
    value = pending_question_of(final.get("__interrupt__") or ())
    if value is not None:
        return ChatOut(
            thread_id=thread_id,
            status="needs_input",
            standalone_question=standalone_question_of(state) or None,
            rewritten=bool(state.get("rewritten", False)),
            rewrite_reason=state.get("rewrite_reason"),
            pending=PendingOut.model_validate(value),
        )
    turn = final["turns"][-1]
    dossier = turn.get("dossier")
    return ChatOut(
        thread_id=thread_id,
        status="answered",
        standalone_question=turn["standalone_question"],
        rewritten=turn["rewritten"],
        rewrite_reason=turn["rewrite_reason"],
        answer=AskOut.model_validate(turn["answer"]),
        dossier=None if dossier is None else DossierOut.model_validate(dossier),
    )


# The sentinel a worker puts after its last event, so the reader knows to stop.
_STREAM_DONE = object()


def sse(event: object) -> str:
    """One Server-Sent Event block: the event name is the payload's ``type``, the data is
    the payload's JSON."""
    return f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"  # type: ignore[attr-defined]


def finish_event(thread_id: str, state: Mapping[str, Any]) -> AnswerEvent | NeedsInputEvent:
    """The terminal event of a run that streamed no interrupt of its own: the reply the
    plain endpoint would return, tagged ``answer`` or ``needs_input``."""
    reply = chat_turn_outcome(thread_id, state, state)
    if reply.status == "needs_input":
        return NeedsInputEvent(**reply.model_dump(), type="needs_input")
    return AnswerEvent(**reply.model_dump(), type="answer")


def preflight(
    graph: CompiledStateGraph,
    saver: BaseCheckpointSaver,
    config: dict[str, Any],
    *,
    existing_thread: bool,
    resume: bool,
) -> ErrorEvent | None:
    """The checks the plain endpoints raise HTTP errors for, as the error event a streamed
    turn ends with: a resume with nothing pending, an unknown thread, or a full one."""
    if resume:
        snapshot = graph.get_state(config)
        if snapshot.tasks is None or not any(task.interrupts for task in snapshot.tasks):
            return ErrorEvent(
                reason=NOTHING_PENDING,
                message="this conversation is not waiting for an answer",
            )
        return None
    if existing_thread and saver.get_tuple(config) is None:
        return ErrorEvent(
            reason=THREAD_NOT_FOUND,
            message="that conversation is not in the server's memory; it may have been "
            "lost in a restart — start a new one",
        )
    if thread_is_full(thread_turns(graph.get_state(config).values)):
        return ErrorEvent(
            reason=THREAD_FULL,
            message="this conversation holds its maximum of turns; start a new one",
        )
    return None


def stream_worker(
    events: queue.Queue[object],
    graph: CompiledStateGraph,
    saver: BaseCheckpointSaver,
    config: dict[str, Any],
    request: object,
    thread_id: str,
    *,
    existing_thread: bool,
    resume: bool,
    lock: threading.Lock,
) -> None:
    """Run the turn under the given chat lock and push each event to the reader's queue.

    The run — the preflight checks and the graph stream — happens here, so a client that
    disconnects mid-run only stops the reader: the run finishes, the lock is released in
    the ``finally``, and the thread stays usable."""
    try:
        with lock:
            failure = preflight(
                graph, saver, config, existing_thread=existing_thread, resume=resume
            )
            if failure is not None:
                events.put(failure)
                return
            stream = graph.stream(
                request,  # type: ignore[arg-type]
                config,
                stream_mode=["updates", "custom"],
                version="v2",
                subgraphs=True,
            )
            for chunk in stream:
                data = chunk.get("data") if isinstance(chunk, Mapping) else None
                paused = (
                    chunk.get("type") == "updates"
                    and isinstance(data, Mapping)
                    and "__interrupt__" in data
                )
                state = graph.get_state(config).values if paused else {}
                event = stream_event_of(chunk, thread_id=thread_id, state=state)
                if event is None:
                    continue
                events.put(event)
                if event.type == "needs_input":
                    return
            events.put(finish_event(thread_id, graph.get_state(config).values))
    except (LlmError, EmbeddingError, BudgetExhausted) as exc:
        events.put(error_event_of(exc))
    except BaseException as exc:  # noqa: BLE001 - any failure ends the stream, never the thread
        events.put(error_event_of(exc))
    finally:
        events.put(_STREAM_DONE)


def stream_turn(
    graph: CompiledStateGraph,
    saver: BaseCheckpointSaver,
    config: dict[str, Any],
    request: object,
    thread_id: str,
    *,
    existing_thread: bool,
    resume: bool,
    lock: threading.Lock,
) -> Iterator[str]:
    """Serve one streamed turn: start the run in a worker thread and relay its events as
    Server-Sent Events until the terminal one. The worker owns the lock and the graph, so a
    disconnect here never leaves the lock held."""
    events: queue.Queue[object] = queue.Queue()
    worker = threading.Thread(
        target=stream_worker,
        args=(events, graph, saver, config, request, thread_id),
        kwargs={"existing_thread": existing_thread, "resume": resume, "lock": lock},
        daemon=True,
    )
    worker.start()
    while True:
        item = events.get()
        if item is _STREAM_DONE:
            return
        yield sse(item)

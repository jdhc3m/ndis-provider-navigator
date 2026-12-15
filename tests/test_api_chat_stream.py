"""The streamed chat endpoints (ticket 19): a mocked-model turn through POST /chat/stream
yields step events for the nodes that ran, then exactly one answer equal to POST /chat's
reply for the same input; an ambiguous locality ends with needs_input and its resume stream
with answer; a model failure ends with one error event and the thread stays usable."""

import json
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from ndis.adapters.graphs.chat_graph import build_chat_graph
from ndis.adapters.sqlite_repository import (
    SqlAlchemyProviderRepository,
    SqlAlchemySupportItemRepository,
    create_sqlite_engine,
)
from ndis.api import dependencies
from ndis.api.app import chat_resume_stream, chat_stream, create_app
from ndis.api.schemas import DossierOut
from ndis.application.ask import AskDeps, MissingIndexRuleAnswerer
from ndis.application.catalogue import GetPriceLimit, SearchSupportItems
from ndis.application.chat import ChatDeps
from ndis.application.extraction import LlmError, LlmRequest, LlmResult
from ndis.application.providers import ListProviders, LocalityResolver
from ndis.application.research import ResearchDeps
from ndis.domain.answer import ClaimedService
from ndis.domain.locality import Locality
from ndis.domain.taxonomy import Service
from tests.conftest import (
    RESEARCH_PAGE_TEXT,
    RESEARCH_QUOTE,
    RESEARCH_UNIQUE,
    SEED_PROVIDERS,
    SEED_SUPPORT_ITEMS,
    ChatFakeClient,
    ChatFakeEvidence,
    LocalityDirectoryStub,
    ResearchChatClient,
    ResearchFakeCache,
    ResearchFakeOutlets,
    ResearchFakePages,
    ResearchFakeProviders,
    ResearchFakeSearch,
    chat_intent_payload,
    research_deps_stub,
)

FIRST_QUESTION = "providers in postcode 4101"
FIRST_INTENT = chat_intent_payload(provider_filters='{"postcode": "4101"}')
AMBIGUOUS_QUESTION = "plan managers in Paddington"
AMBIGUOUS_INTENT = chat_intent_payload(
    provider_filters='{"locality": "Paddington", "group": "Plan Management"}'
)
PADDINGTON_ROWS = [
    Locality(name="PADDINGTON", state="QLD", postcode="4064"),
    Locality(name="PADDINGTON", state="NSW", postcode="2021"),
]


class SwitchableClient:
    """The chat fake client with a switch: while ``failing`` is set, every call raises the
    model error the endpoints map to a 502 (or, here, the stream's error event)."""

    def __init__(self, inner: ChatFakeClient) -> None:
        self._inner = inner
        self.failing = False

    def complete(self, request: LlmRequest) -> LlmResult:
        if self.failing:
            raise LlmError("endpoint down")
        return self._inner.complete(request)

    @property
    def budget(self) -> object:
        return self._inner.budget


@pytest.fixture
def repos(tmp_path: Path) -> tuple[SqlAlchemyProviderRepository, SqlAlchemySupportItemRepository]:
    engine = create_sqlite_engine(tmp_path / "ndis.db")
    providers = SqlAlchemyProviderRepository(engine)
    providers.replace_all(SEED_PROVIDERS, [])
    catalogue = SqlAlchemySupportItemRepository(engine)
    catalogue.replace_all(SEED_SUPPORT_ITEMS)
    return providers, catalogue


def make_api(
    providers: SqlAlchemyProviderRepository,
    catalogue: SqlAlchemySupportItemRepository,
    rewrite_payload: str,
    intent_payloads: Mapping[str, str],
    *,
    localities: Sequence[Locality] = (),
    evidence: ChatFakeEvidence | None = None,
) -> tuple[TestClient, SwitchableClient]:
    fake = SwitchableClient(ChatFakeClient(rewrite_payload, intent_payloads))
    deps = ChatDeps(
        client=fake,
        ask_deps=AskDeps(
            client=fake,
            providers=ListProviders(providers),
            catalogue=GetPriceLimit(catalogue),
            rule_answerer=MissingIndexRuleAnswerer(),
            evidence=evidence or ChatFakeEvidence(),
            locality_resolver=LocalityResolver(LocalityDirectoryStub(localities)),
            service_search=SearchSupportItems(catalogue),
            clock=lambda: 0.0,
        ),
        answer_to_json=lambda answer: _answer_json(answer),
        research_deps=research_deps_stub(),
        dossier_to_json=lambda dossier: {"abn": dossier.abn},
    )
    saver = InMemorySaver()
    app = create_app()
    app.dependency_overrides[dependencies.chat_graph] = lambda: build_chat_graph(
        deps, checkpointer=saver
    )
    app.dependency_overrides[dependencies.chat_checkpointer] = lambda: saver
    return TestClient(app), fake


def _answer_json(answer: object) -> dict:
    from ndis.api.schemas import AskOut

    return AskOut.from_result(answer).model_dump(mode="json")  # type: ignore[arg-type]


def parse_sse(body: str) -> list[dict[str, Any]]:
    """The event/data blocks of one SSE body, in order."""
    events: list[dict[str, Any]] = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        name = ""
        data: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data.append(line[len("data:") :].strip())
        assert name, f"an SSE block without an event name: {block!r}"
        events.append({"event": name, "data": json.loads("\n".join(data))})
    return events


def test_the_streamed_step_nodes_follow_the_graph_and_the_answer_matches_post_chat(repos) -> None:
    providers, catalogue = repos
    client, _ = make_api(providers, catalogue, "", {FIRST_QUESTION: FIRST_INTENT})
    response = client.post("/chat/stream", json={"message": FIRST_QUESTION})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)

    steps = [event["data"] for event in events if event["event"] == "step"]
    # The pipeline nodes that ran and recorded a step, in graph order: the chat parse,
    # then the provider section, the evidence join and the guard (price and rule returned
    # an empty update and are skipped).
    assert [step["node"] for step in steps] == ["parse_intent", "providers", "evidence", "guard"]
    assert all(step["summary"] and step["ms"] >= 0 for step in steps)
    assert [event["event"] for event in events[-1:]] == ["answer"]
    assert sum(1 for event in events if event["event"] == "answer") == 1

    answer = events[-1]["data"]
    assert answer["type"] == "answer"
    assert answer["status"] == "answered"

    # The answer event is exactly what POST /chat returns for the same input: the same
    # ask payload (thread ids differ, as the two runs are different threads).
    plain = client.post("/chat", json={"message": FIRST_QUESTION}).json()
    assert {k: v for k, v in answer.items() if k not in ("type", "thread_id")} == {
        k: v for k, v in plain.items() if k != "thread_id"
    }
    assert answer["answer"] == plain["answer"]
    uuid.UUID(answer["thread_id"])


def test_a_streamed_ambiguous_turn_ends_with_needs_input_and_the_resume_stream_answers(
    repos,
) -> None:
    providers, catalogue = repos
    client, _ = make_api(
        providers,
        catalogue,
        "",
        {AMBIGUOUS_QUESTION: AMBIGUOUS_INTENT},
        localities=PADDINGTON_ROWS,
    )
    response = client.post("/chat/stream", json={"message": AMBIGUOUS_QUESTION})
    events = parse_sse(response.text)
    terminal = events[-1]
    assert terminal["event"] == "needs_input"
    assert terminal["data"]["status"] == "needs_input"
    assert terminal["data"]["answer"] is None
    assert terminal["data"]["standalone_question"] == AMBIGUOUS_QUESTION
    pending = terminal["data"]["pending"]
    assert pending["kind"] == "choose_locality"
    assert [option["id"] for option in pending["options"]] == ["nsw-2021", "qld-4064"]
    # The paused turn streamed its parse step but no answer, and was not stored.
    assert any(event["event"] == "step" for event in events)
    thread_id = terminal["data"]["thread_id"]

    resumed = client.post(f"/chat/{thread_id}/resume/stream", json={"option_id": "qld-4064"})
    assert resumed.status_code == 200
    resumed_events = parse_sse(resumed.text)
    assert resumed_events[-1]["event"] == "answer"
    answer = resumed_events[-1]["data"]
    assert answer["status"] == "answered"
    locality = answer["answer"]["locality"]
    assert (locality["outcome"], locality["state"], locality["postcode"]) == (
        "resolved",
        "QLD",
        "4064",
    )
    # The resumed run streamed its own steps, and the turn is stored exactly once.
    assert any(event["event"] == "step" for event in resumed_events)
    restored = client.get(f"/chat/{thread_id}").json()
    assert [turn["message"] for turn in restored["turns"]] == [AMBIGUOUS_QUESTION]
    assert restored["pending"] is None


def test_a_streamed_resume_with_nothing_pending_ends_with_one_error_event(repos) -> None:
    providers, catalogue = repos
    client, _ = make_api(providers, catalogue, "", {FIRST_QUESTION: FIRST_INTENT})
    thread_id = client.post("/chat", json={"message": FIRST_QUESTION}).json()["thread_id"]
    response = client.post(f"/chat/{thread_id}/resume/stream", json={"option_id": "qld-4064"})
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert [event["event"] for event in events] == ["error"]
    assert events[0]["data"]["reason"] == "nothing_pending"


def test_a_streamed_model_failure_ends_with_one_error_and_the_thread_stays_usable(repos) -> None:
    providers, catalogue = repos
    client, fake = make_api(providers, catalogue, "", {FIRST_QUESTION: FIRST_INTENT})
    thread_id = client.post("/chat", json={"message": FIRST_QUESTION}).json()["thread_id"]

    fake.failing = True
    response = client.post("/chat/stream", json={"message": FIRST_QUESTION, "thread_id": thread_id})
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert [event["event"] for event in events] == ["error"]
    assert events[0]["data"] == {
        "type": "error",
        "reason": "model_error",
        "message": "endpoint down",
    }

    # The failed turn stored nothing and refused no further turn: the same thread answers
    # the next message.
    fake.failing = False
    follow_up = client.post("/chat", json={"message": FIRST_QUESTION, "thread_id": thread_id})
    assert follow_up.status_code == 200
    assert follow_up.json()["status"] == "answered"
    restored = client.get(f"/chat/{thread_id}").json()
    assert [turn["message"] for turn in restored["turns"]] == [FIRST_QUESTION, FIRST_QUESTION]


def test_an_unknown_thread_streams_one_thread_not_found_error(repos) -> None:
    providers, catalogue = repos
    client, _ = make_api(providers, catalogue, "", {FIRST_QUESTION: FIRST_INTENT})
    missing = str(uuid.uuid4())
    response = client.post("/chat/stream", json={"message": FIRST_QUESTION, "thread_id": missing})
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert [event["event"] for event in events] == ["error"]
    assert events[0]["data"]["reason"] == "thread_not_found"


def test_the_stream_routes_are_registered_by_name() -> None:
    app = create_app()
    names = {route.endpoint.__name__ for route in app.routes if hasattr(route, "endpoint")}
    assert chat_stream.__name__ in names
    assert chat_resume_stream.__name__ in names


def _seed_turns(client: TestClient, count: int) -> str:
    thread_id: str | None = None
    for _ in range(count):
        response = client.post("/chat", json={"message": FIRST_QUESTION, "thread_id": thread_id})
        assert response.status_code == 200
        thread_id = response.json()["thread_id"]
    assert thread_id is not None
    return thread_id


def test_a_streamed_turn_on_a_full_thread_ends_with_a_thread_full_error(repos) -> None:
    from ndis.application.chat import MAX_TURNS_PER_THREAD

    providers, catalogue = repos
    client, _ = make_api(providers, catalogue, "", {FIRST_QUESTION: FIRST_INTENT})
    thread_id = _seed_turns(client, MAX_TURNS_PER_THREAD)
    response = client.post("/chat/stream", json={"message": FIRST_QUESTION, "thread_id": thread_id})
    events = parse_sse(response.text)
    assert [event["event"] for event in events] == ["error"]
    assert events[0]["data"]["reason"] == "thread_full"


def test_no_event_carries_page_text(repos) -> None:
    """The evidence node's update holds the page texts; the mapping must forward only the
    step summaries, so the page body never reaches the browser."""
    providers, catalogue = repos
    page_marker = "SECRET PAGE BODY the stream must never send"
    quote = "We provide occupational therapy for NDIS participants."
    evidence = ChatFakeEvidence(
        claims={
            "10000000001": (
                ClaimedService(
                    service=Service.PHYSIOTHERAPY,
                    url="https://x.example/",
                    quote=quote,
                    confidence=0.9,
                ),
            ),
        },
        page_text=f"Alpha Therapy home page. {quote} {page_marker}",
    )
    client, _ = make_api(
        providers, catalogue, "", {FIRST_QUESTION: FIRST_INTENT}, evidence=evidence
    )
    response = client.post("/chat/stream", json={"message": FIRST_QUESTION})
    assert response.status_code == 200
    assert page_marker not in response.text
    # The answer itself still carries the verified quote: the pipeline really ran.
    assert quote in response.text


def test_a_turn_streams_again_after_a_completed_one(repos) -> None:
    """The run happens in its own thread and releases the chat lock in a ``finally``, so
    each streamed turn hands the lock on: a second turn is not deadlocked behind the
    first (a leaked lock would block the second worker's acquire forever)."""
    providers, catalogue = repos
    client, _ = make_api(providers, catalogue, "", {FIRST_QUESTION: FIRST_INTENT})

    first = client.post("/chat/stream", json={"message": FIRST_QUESTION})
    assert first.status_code == 200
    assert any(event["event"] == "answer" for event in parse_sse(first.text))
    second = client.post("/chat/stream", json={"message": FIRST_QUESTION})
    assert second.status_code == 200
    assert any(event["event"] == "answer" for event in parse_sse(second.text))


# --- A streamed research turn (ticket 22) ----------------------------------------------------

LOOKUP_QUESTION = "Tell me about Unique Therapy."
LOOKUP_INTENT = chat_intent_payload(provider_lookup='{"name": "Unique Therapy", "abn": null}')


def make_research_api(repos) -> TestClient:
    """The streamed endpoints over the research branch: the lookup turn streams the
    research nodes' progress before the answer."""
    providers, catalogue = repos
    claims = {
        RESEARCH_PAGE_TEXT: [
            {"service": "occupational_therapy", "quote": RESEARCH_QUOTE, "confidence": 1.0}
        ]
    }
    fake = SwitchableClient(
        ResearchChatClient(
            f'{{"standalone_question": "{LOOKUP_QUESTION}"}}',
            {LOOKUP_QUESTION: LOOKUP_INTENT},
            claims,
        )
    )
    deps = ChatDeps(
        client=fake,
        ask_deps=AskDeps(
            client=fake,
            providers=ListProviders(providers),
            catalogue=GetPriceLimit(catalogue),
            rule_answerer=MissingIndexRuleAnswerer(),
            evidence=ChatFakeEvidence(),
            locality_resolver=LocalityResolver(LocalityDirectoryStub(())),
            service_search=SearchSupportItems(catalogue),
            clock=lambda: 0.0,
        ),
        answer_to_json=lambda answer: _answer_json(answer),
        research_deps=ResearchDeps(
            client=fake,
            providers=ResearchFakeProviders([RESEARCH_UNIQUE]),
            outlets=ResearchFakeOutlets(),
            pages=ResearchFakePages({RESEARCH_UNIQUE.abn: (RESEARCH_PAGE_TEXT,)}),
            service_search=ResearchFakeSearch(),
            cache=ResearchFakeCache(),
        ),
        dossier_to_json=lambda dossier: DossierOut.from_dossier(dossier).model_dump(mode="json"),
    )
    saver = InMemorySaver()
    app = create_app()
    app.dependency_overrides[dependencies.chat_graph] = lambda: build_chat_graph(
        deps, checkpointer=saver
    )
    app.dependency_overrides[dependencies.chat_checkpointer] = lambda: saver
    return TestClient(app)


def test_a_streamed_research_turn_shows_progress_before_the_answer(repos) -> None:
    client = make_research_api(repos)
    with client.stream("POST", "/chat/stream", json={"message": LOOKUP_QUESTION}) as response:
        body = response.read().decode()
    events = parse_sse(body)
    kinds = [event["event"] for event in events]
    assert kinds[-1] == "answer"
    assert "progress" in kinds
    progress = [event["data"]["message"] for event in events if event["event"] == "progress"]
    answer_index = kinds.index("answer")
    first_progress_index = kinds.index("progress")
    assert first_progress_index < answer_index
    assert any("Resolving" in message for message in progress)
    assert any("Reading page 1 of 1" in message for message in progress)
    assert any("Saving" in message for message in progress)
    # No event carries page text.
    for event in events:
        assert RESEARCH_PAGE_TEXT not in json.dumps(event)

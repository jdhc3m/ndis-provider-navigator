"""The Postgres chat checkpointer (ticket 38): durable threads behind the chat graph.

These tests run only on the postgres test backend (``NDIS_TEST_DB_BACKEND=postgres``) —
the empty-default in-memory saver keeps its restart-loss limit by design, so restart
survival means nothing there. What is pinned here: stored turns (and a paused question's
interrupt state) come back through a saver rebuilt over the same database — the simulated
process restart — a follow-up and a resume both complete on the rebuilt saver, page text
still never reaches a checkpoint, and the saver's own lock keeps lock-free reads safe
next to a turn writing on the one shared connection.
"""

import json
import threading
import uuid
from collections.abc import Mapping, Sequence

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command

from ndis.adapters.graphs.chat_graph import build_chat_graph
from ndis.adapters.pg_chat_checkpointer import (
    close_chat_checkpointer,
    pg_chat_checkpointer,
)
from ndis.adapters.sqlite_repository import (
    SqlAlchemyProviderRepository,
    SqlAlchemySupportItemRepository,
)
from ndis.api import dependencies
from ndis.api.app import create_app
from ndis.api.schemas import AskOut
from ndis.application.ask import AskDeps, MissingIndexRuleAnswerer
from ndis.application.catalogue import GetPriceLimit, SearchSupportItems
from ndis.application.chat import ChatDeps
from ndis.application.providers import ListProviders, LocalityResolver
from ndis.domain.answer import ClaimedService
from ndis.domain.locality import Locality
from ndis.domain.taxonomy import Service
from tests.conftest import (
    SEED_PROVIDERS,
    SEED_SUPPORT_ITEMS,
    ChatFakeClient,
    ChatFakeEvidence,
    LocalityDirectoryStub,
    chat_intent_payload,
    research_deps_stub,
)

FIRST_QUESTION = "providers in postcode 4101"
NARROWED_QUESTION = "approved providers in postcode 4101"
FIRST_INTENT = chat_intent_payload(provider_filters='{"postcode": "4101"}')
NARROWED_INTENT = chat_intent_payload(provider_filters='{"postcode": "4101", "status": "Approved"}')

# The ticket-18 pause, re-used here to prove the interrupt state round-trips the
# restart: the real gazetteer spells Paddington twice, and the option ids derive from
# state and postcode alone, so the rebuilt saver offers the same choice.
PADDINGTON_ROWS = [
    Locality(name="PADDINGTON", state="QLD", postcode="4064"),
    Locality(name="PADDINGTON", state="NSW", postcode="2021"),
]
AMBIGUOUS_QUESTION = "plan managers in Paddington"
AMBIGUOUS_INTENT = chat_intent_payload(
    provider_filters='{"locality": "Paddington", "group": "Plan Management"}'
)

# The page-text rule's marker: the claims quote a different span of the same page, so
# the answer carries evidence while the page document itself must never be checkpointed.
PAGE_TEXT_MARKER = "SECRET PAGE BODY the postgres checkpointer must never see"
PAGE_QUOTE = "We provide occupational therapy for NDIS participants."


def make_deps(
    providers: SqlAlchemyProviderRepository,
    catalogue: SqlAlchemySupportItemRepository,
    rewrite_payload: str,
    intent_payloads: Mapping[str, str],
    *,
    localities: Sequence[Locality] = (),
    evidence: ChatFakeEvidence | None = None,
) -> ChatDeps:
    client = ChatFakeClient(rewrite_payload, intent_payloads)
    return ChatDeps(
        client=client,
        ask_deps=AskDeps(
            client=client,
            providers=ListProviders(providers),
            catalogue=GetPriceLimit(catalogue),
            rule_answerer=MissingIndexRuleAnswerer(),
            evidence=evidence or ChatFakeEvidence(),
            locality_resolver=LocalityResolver(LocalityDirectoryStub(localities)),
            service_search=SearchSupportItems(catalogue),
        ),
        answer_to_json=lambda answer: AskOut.from_result(answer).model_dump(mode="json"),
        research_deps=research_deps_stub(),
        dossier_to_json=lambda dossier: {"abn": dossier.abn},
    )


@pytest.fixture
def chat_repos(engine) -> tuple[SqlAlchemyProviderRepository, SqlAlchemySupportItemRepository]:
    providers = SqlAlchemyProviderRepository(engine)
    providers.replace_all(SEED_PROVIDERS, [])
    catalogue = SqlAlchemySupportItemRepository(engine)
    catalogue.replace_all(SEED_SUPPORT_ITEMS)
    return providers, catalogue


def thread_config() -> dict[str, object]:
    """A config for one uniquely-named thread: the shared test database keeps rows from
    every earlier test in the session, so no test may share a thread id."""
    return {"configurable": {"thread_id": f"t-{uuid.uuid4()}"}}


def test_setup_runs_twice_without_error(postgres_test_url: str) -> None:
    """The tables and migrations are in place after the first saver; a second one over
    the same database re-runs ``setup()`` cleanly."""
    saver = pg_chat_checkpointer(postgres_test_url)
    try:
        again = pg_chat_checkpointer(postgres_test_url)
        close_chat_checkpointer(again)
    finally:
        close_chat_checkpointer(saver)


def test_turns_survive_a_rebuilt_checkpointer(
    chat_repos: tuple[SqlAlchemyProviderRepository, SqlAlchemySupportItemRepository],
    postgres_test_url: str,
) -> None:
    """Two turns stored through one saver are all there after the process restart —
    a second saver over the same database reads them and keeps the conversation going
    with a follow-up turn. The InMemorySaver limit, gone."""
    providers, catalogue = chat_repos
    deps = make_deps(
        providers,
        catalogue,
        f'{{"standalone_question": "{NARROWED_QUESTION}"}}',
        {FIRST_QUESTION: FIRST_INTENT, NARROWED_QUESTION: NARROWED_INTENT},
    )
    first_saver = pg_chat_checkpointer(postgres_test_url)
    thread = thread_config()
    first_graph = build_chat_graph(deps, checkpointer=first_saver)
    first_graph.invoke({"message": FIRST_QUESTION}, thread)
    first_graph.invoke({"message": "only the approved ones"}, thread)
    close_chat_checkpointer(first_saver)  # the process "restarts" here
    rebuilt = pg_chat_checkpointer(postgres_test_url)
    try:
        graph = build_chat_graph(deps, checkpointer=rebuilt)
        state = graph.get_state(thread)  # type: ignore[arg-type]
        turns = state.values["turns"]
        assert [turn["message"] for turn in turns] == [FIRST_QUESTION, "only the approved ones"]
        final = graph.invoke({"message": "and physiotherapists"}, thread)
        assert len(final["turns"]) == 3
        assert final["turns"][-1]["answer"]["refused"] is False
    finally:
        close_chat_checkpointer(rebuilt)


def test_a_paused_question_survives_a_rebuild_and_resume(
    chat_repos: tuple[SqlAlchemyProviderRepository, SqlAlchemySupportItemRepository],
    postgres_test_url: str,
) -> None:
    """A turn paused on the ambiguous-suburb question keeps its interrupt state and its
    pre-parsed intent across the restart: the rebuilt saver reports the same pause, and
    the resume completes the turn on it — with no model call, exactly as without a
    restart, because the pending writes and the pinned choice all came from the
    database."""
    providers, catalogue = chat_repos
    paused_deps = make_deps(
        providers,
        catalogue,
        "",
        {AMBIGUOUS_QUESTION: AMBIGUOUS_INTENT},
        localities=PADDINGTON_ROWS,
    )
    resumed_deps = make_deps(
        providers, catalogue, "", {}, localities=PADDINGTON_ROWS
    )  # an empty intent map: any model call on the resume path is a failure
    first_saver = pg_chat_checkpointer(postgres_test_url)
    thread = thread_config()
    first_graph = build_chat_graph(paused_deps, checkpointer=first_saver)
    first_graph.invoke({"message": AMBIGUOUS_QUESTION}, thread)
    snapshot = first_graph.get_state(thread)  # type: ignore[arg-type]
    assert snapshot.next == ("precheck_locality",)
    close_chat_checkpointer(first_saver)  # the process "restarts" here
    rebuilt = pg_chat_checkpointer(postgres_test_url)
    try:
        graph = build_chat_graph(resumed_deps, checkpointer=rebuilt)
        resumed_snapshot = graph.get_state(thread)  # type: ignore[arg-type]
        assert resumed_snapshot.next == ("precheck_locality",)
        final = graph.invoke(Command(resume="qld-4064"), thread)
        turn = final["turns"][-1]
        assert turn["message"] == AMBIGUOUS_QUESTION
        assert turn["answer"]["refused"] is False
        assert turn["answer"]["locality"]["outcome"] == "resolved"
        assert (turn["answer"]["locality"]["state"], turn["answer"]["locality"]["postcode"]) == (
            "QLD",
            "4064",
        )
    finally:
        close_chat_checkpointer(rebuilt)


def test_no_page_text_reaches_the_postgres_checkpointer(
    chat_repos: tuple[SqlAlchemyProviderRepository, SqlAlchemySupportItemRepository],
    postgres_test_url: str,
) -> None:
    """The JSON-plain rule holds on the durable saver too: the stored checkpoints carry
    the verified claim quotes and never the page text behind them."""
    providers, catalogue = chat_repos
    evidence = ChatFakeEvidence(
        claims={
            "10000000001": (
                ClaimedService(
                    service=Service.PHYSIOTHERAPY,
                    url="https://x.example/",
                    quote=PAGE_QUOTE,
                    confidence=0.9,
                ),
            ),
        },
        page_text=f"Alpha Therapy home page. {PAGE_QUOTE} {PAGE_TEXT_MARKER}",
    )
    deps = make_deps(
        providers,
        catalogue,
        "",
        {FIRST_QUESTION: FIRST_INTENT},
        evidence=evidence,
    )
    saver = pg_chat_checkpointer(postgres_test_url)
    try:
        graph = build_chat_graph(deps, checkpointer=saver)
        thread = thread_config()
        final = graph.invoke({"message": FIRST_QUESTION}, thread)
        mentions = final["turns"][-1]["answer"]["providers"][0]["services"]
        assert mentions and mentions[0]["quote"] == PAGE_QUOTE  # the pipeline really ran
        stored = json.dumps(
            [
                checkpoint.checkpoint["channel_values"]
                for checkpoint in saver.list(thread)  # type: ignore[arg-type]
            ],
            default=str,
        )
        assert PAGE_TEXT_MARKER not in stored
        for checkpoint in saver.list(thread):  # type: ignore[arg-type]
            assert checkpoint.config["configurable"].get("checkpoint_ns", "") == ""
    finally:
        close_chat_checkpointer(saver)


def test_reads_during_a_turn_are_safe_on_the_one_connection(
    chat_repos: tuple[SqlAlchemyProviderRepository, SqlAlchemySupportItemRepository],
    postgres_test_url: str,
) -> None:
    """``GET /chat/{thread_id}`` reads are lock-free by design, so concurrent
    ``get_tuple`` calls on other threads must survive a turn writing on the shared
    connection — the saver's own lock serialises every operation."""
    providers, catalogue = chat_repos
    deps = make_deps(providers, catalogue, "", {FIRST_QUESTION: FIRST_INTENT})
    saver = pg_chat_checkpointer(postgres_test_url)
    thread = thread_config()
    graph = build_chat_graph(deps, checkpointer=saver)
    errors: list[BaseException] = []

    def reader() -> None:
        for _ in range(25):
            try:
                saver.get_tuple(thread)  # type: ignore[arg-type]
            except BaseException as exc:  # noqa: BLE001 - the test collects anything
                errors.append(exc)
                return

    readers = [threading.Thread(target=reader) for _ in range(4)]
    for reader_thread in readers:
        reader_thread.start()
    try:
        final = graph.invoke({"message": FIRST_QUESTION}, thread)
        assert final["turns"]
    finally:
        for reader_thread in readers:
            reader_thread.join()
    close_chat_checkpointer(saver)
    assert errors == []


def test_chat_thread_survives_a_process_restart_through_the_endpoints(
    database_env, postgres_test_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The thread endpoints on the real wiring: one turn stored through ``POST /chat``,
    then the process "restarts" — the process-cached saver is discarded and its
    connection closed, exactly what a redeploy does. ``GET /chat/{thread_id}`` still
    returns the turn and a follow-up still answers, because the threads live in the
    database now, not in the process."""
    del postgres_test_url  # the skip on the sqlite backend is the point of this fixture
    monkeypatch.setenv(dependencies.EXTRACTION_DIR_ENV, str(tmp_path / "extraction"))
    monkeypatch.setenv(dependencies.PAGES_DIR_ENV, str(tmp_path / "pages"))
    monkeypatch.setenv(dependencies.RULE_INDEX_PATH_ENV, str(tmp_path / "absent-index.db"))
    repository = SqlAlchemyProviderRepository(database_env)
    repository.replace_all(SEED_PROVIDERS, [])
    catalogue = SqlAlchemySupportItemRepository(database_env)
    catalogue.replace_all(SEED_SUPPORT_ITEMS)
    fake = ChatFakeClient(
        '{"standalone_question": "approved providers in postcode 4101"}',
        {FIRST_QUESTION: FIRST_INTENT, NARROWED_QUESTION: NARROWED_INTENT},
    )
    monkeypatch.setattr(dependencies, "question_llm_client", lambda: fake)
    monkeypatch.setattr(dependencies, "research_llm_client", lambda: fake)
    with TestClient(create_app()) as api:
        first = api.post("/chat", json={"message": FIRST_QUESTION})
        assert first.status_code == 200
        thread_id = first.json()["thread_id"]
        assert first.json()["answer"]["provider_total"] == 2
    cached = dependencies.chat_checkpointer()
    assert isinstance(cached, PostgresSaver)  # the configured branch really is Postgres
    dependencies.pg_chat_checkpointer_for.cache_clear()
    close_chat_checkpointer(cached)
    with TestClient(create_app()) as api:
        restored = api.get(f"/chat/{thread_id}")
        assert restored.status_code == 200
        assert [turn["message"] for turn in restored.json()["turns"]] == [FIRST_QUESTION]
        follow_up = api.post(
            "/chat", json={"thread_id": thread_id, "message": "only the approved ones"}
        )
        assert follow_up.status_code == 200
        assert follow_up.json()["answer"]["provider_total"] == 1

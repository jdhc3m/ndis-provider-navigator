"""Live-endpoint smoke check: the sentinel the replay evals cannot be.

The replay suites (``eval`` marker) verify the pipeline against recorded transcripts;
they stay green while the configured endpoint dies — a deprecated model, an exhausted
quota, or a changed API shape. This module makes the cheapest possible real calls
(three golden intent parses plus one embedding, a few thousand tokens) so a push-time
run answers the one question replays never ask: does the configured endpoint still
serve the configured models?

Deselected by the default run and by the eval gate; run it explicitly before pushing
and after any ``LLM_*``/``EMBED_MODEL`` change:

    uv run pytest -m smoke --no-cov
"""

from pathlib import Path

import pytest

from ndis.adapters.golden_questions import read_golden
from ndis.adapters.llm_client import OpenAICompatibleClient
from ndis.application.ask import INTENT_SYSTEM_PROMPT, intent_prompt
from ndis.application.extraction import LlmRequest, TokenBudget
from ndis.config import embed_model, llm_api_key, llm_base_url, llm_model

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "evals" / "golden.yaml"
SMOKE_QUESTIONS = 3


def _load_env_if_needed() -> None:
    """Best effort: source ``~/.config/ndis/.env`` when the endpoint env is absent."""
    import os

    if llm_base_url() and llm_model() and llm_api_key():
        return
    env_file = Path.home() / ".config" / "ndis" / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


@pytest.fixture(scope="module")
def client() -> OpenAICompatibleClient:
    """The real paced client, built from the configured env; skips visibly without it."""
    _load_env_if_needed()
    if not (llm_base_url() and llm_model() and llm_api_key()):
        pytest.skip("LLM_BASE_URL / LLM_MODEL / LLM_API_KEY are not configured")
    live = OpenAICompatibleClient(
        base_url=llm_base_url(),
        api_key=llm_api_key(),
        model=llm_model(),
        embed_model=embed_model(),
        budget=TokenBudget(100_000),
        interval=4.0,
    )
    yield live
    live.close()


@pytest.fixture(scope="module")
def smoke_questions() -> list[tuple[str, str]]:
    """The first golden questions: on-topic, page-verified pricing-rule asks."""
    _load_env_if_needed()
    questions = [q.question for q in read_golden(GOLDEN).questions]
    if len(questions) < SMOKE_QUESTIONS:
        pytest.skip(f"golden.yaml holds {len(questions)} questions, need {SMOKE_QUESTIONS}")
    return [(question, question) for question in questions[:SMOKE_QUESTIONS]]


@pytest.mark.smoke
@pytest.mark.parametrize("question", range(SMOKE_QUESTIONS))
def test_intent_parse_serves_on_topic_questions(
    client: OpenAICompatibleClient, smoke_questions: list[tuple[str, str]], question: int
) -> None:
    """The endpoint answers and the intent contract still parses a golden question."""
    from ndis.domain.intent import parse_intent

    text = smoke_questions[question][0]
    result = client.complete(LlmRequest(INTENT_SYSTEM_PROMPT, intent_prompt(text)))
    assert result.text.strip(), f"empty completion for: {text}"
    parsed = parse_intent(result.text, question=text)
    assert parsed.intent is not None, f"intent unparseable for: {text}\n{result.text}"


@pytest.mark.smoke
def test_embedding_endpoint_serves(client: OpenAICompatibleClient) -> None:
    """The embedding endpoint answers with a non-empty vector (rule answering needs it)."""
    _load_env_if_needed()
    if not embed_model():
        pytest.skip("EMBED_MODEL is not configured on this machine")
    result = client.embed(["What is the price limit for physiotherapy?"])
    assert result.vectors and len(result.vectors[0]) > 0

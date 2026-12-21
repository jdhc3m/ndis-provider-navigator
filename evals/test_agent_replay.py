"""Replay eval: the agent graph over the golden set with recorded model turns.

The agent's tool choice is the only model call this eval replays; page extraction is
answered from the recorded extraction cache (``data/private/extraction``), so the eval
calls no model at all. Every run must finish within the step and token limits, every tool
call must be one the domain allowlist knows, and a rejected call must carry its machine
reason. It skips visibly while the register database, a golden provider's pages or the
agent cache is missing, so it stays green on a data-less checkout.
"""

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from ndis.adapters.agent_cache import read_agent_cache
from ndis.adapters.extraction_store import CachedExtractionStore
from ndis.adapters.graphs.research_graph import build_research_graph_for
from ndis.adapters.research_findings import NoOpFindingCache
from ndis.adapters.research_pages import FileResearchPageStore
from ndis.adapters.sqlite_repository import (
    SqlAlchemyOutletReader,
    SqlAlchemyProviderRepository,
    SqlAlchemySupportItemRepository,
    create_sqlite_engine,
)
from ndis.adapters.web_pages import TrafilaturaExtractor
from ndis.api.dependencies import search_support_items_use_case
from ndis.application.extraction import LlmRequest, LlmResult
from ndis.application.research import RESEARCH_RUN_CONFIG, ResearchDeps, compose_result
from ndis.application.tool_calling import AgentMessage, ToolCallResult
from ndis.domain.agent import TOOL_NAMES, ToolSpec
from ndis.domain.extraction import TokenBudget, quote_supported
from ndis.domain.research import (
    LIMIT_MAX_AGENT_STEPS,
    LIMIT_TOKEN_BUDGET,
    RESEARCH_MODE_AGENT,
    FindingSource,
)

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = Path(__file__).with_name("research_golden.yaml")
AGENT_CACHE = Path(__file__).with_name("agent_cache.yaml")
DEFAULT_DB = ROOT / "data" / "ndis.db"
DEFAULT_EXTRACTION_DIR = ROOT / "data" / "private" / "extraction"
DEFAULT_PAGES_DIR = ROOT / "data" / "private" / "pages"
LIMITS = {None, LIMIT_MAX_AGENT_STEPS, LIMIT_TOKEN_BUDGET}


def _read_golden(path: Path) -> tuple[tuple[str, str], ...]:
    providers: list[tuple[str, str]] = []
    current: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#") or line.startswith("providers:"):
            continue
        if line.startswith("- "):
            current = {}
            providers.append(("", ""))
            line = "  " + line[2:]
        if not line.startswith("  ") or ":" not in line:
            continue
        field, _, value = line.strip().partition(":")
        if field in ("abn", "name"):
            current[field] = value.strip().strip('"')
            providers[-1] = (current.get("abn", ""), current.get("name", ""))
    return tuple(entry for entry in providers if entry[0])


class CachedClaimsLlm:
    """Answer an extraction prompt from the recorded cache: every cached claim whose quote
    appears verbatim in the prompt's page text. Calls no model and spends no tokens."""

    def __init__(self, profiles: Sequence[object]) -> None:
        self._claims = [
            (claim.claim.service.value, claim.claim.evidence_quote)
            for profile in profiles
            for claim in profile.claims  # type: ignore[attr-defined]
        ]

    def complete(self, request: LlmRequest) -> LlmResult:
        claims = [
            {"service": service, "evidence_quote": quote, "confidence": 0.9}
            for service, quote in self._claims
            if quote in request.user
        ]
        return LlmResult(json.dumps({"claims": claims}), 0, 0)

    @property
    def budget(self) -> TokenBudget:
        return TokenBudget(0)


class NeverFetch:
    """The eval never touches the live web: a stored page is required for every provider."""

    def fetch(self, url: str) -> object:
        raise AssertionError(f"the agent replay must not fetch {url}")


class ReplayAgent:
    """Replay one provider's recorded turns; the eval calls no model."""

    def __init__(self, turns: Sequence[object]) -> None:
        self._turns = tuple(turns)
        self._next = 0

    def complete_with_tools(
        self,
        *,
        system: str,
        messages: Sequence[AgentMessage],
        tools: Sequence[ToolSpec],
        max_output_tokens: int = 512,
    ) -> ToolCallResult:
        del system, messages, tools, max_output_tokens
        if self._next >= len(self._turns):
            return ToolCallResult("finished", (), 0, 0)
        turn = self._turns[self._next]
        self._next += 1
        return ToolCallResult(turn.content, turn.tool_calls, 0, 0)  # type: ignore[attr-defined]

    @property
    def budget(self) -> TokenBudget:
        return TokenBudget(0)


@pytest.mark.eval
@pytest.mark.slow
def test_agent_replay_over_the_golden_set() -> None:
    if not DEFAULT_DB.is_file():
        pytest.skip(f"register database not loaded yet: {DEFAULT_DB} is missing")
    if not AGENT_CACHE.is_file():
        pytest.skip(f"agent cache not recorded yet: {AGENT_CACHE} is missing")
    cache = read_agent_cache(AGENT_CACHE)
    engine = create_sqlite_engine(DEFAULT_DB)
    profiles = CachedExtractionStore(engine, DEFAULT_EXTRACTION_DIR)
    golden = _read_golden(GOLDEN)
    ran = 0
    missing: list[str] = []
    for abn, _name in golden:
        turns = cache.get(abn)
        profile = profiles.load(abn)
        if turns is None:
            missing.append(abn)
            continue
        pages = FileResearchPageStore(
            engine, DEFAULT_PAGES_DIR, NeverFetch(), TrafilaturaExtractor()
        )
        if not pages.stored_pages(abn):
            missing.append(abn)
            continue
        deps = ResearchDeps(
            client=CachedClaimsLlm([profile] if profile is not None else []),  # type: ignore[arg-type]
            providers=SqlAlchemyProviderRepository(engine),  # type: ignore[arg-type]
            outlets=SqlAlchemyOutletReader(engine),  # type: ignore[arg-type]
            pages=pages,  # type: ignore[arg-type]
            service_search=search_support_items_use_case(SqlAlchemySupportItemRepository(engine)),  # type: ignore[arg-type]
            cache=NoOpFindingCache(),
            mode=RESEARCH_MODE_AGENT,
            max_agent_steps=8,
            tool_client=ReplayAgent(turns),  # type: ignore[arg-type]
        )
        graph = build_research_graph_for(deps)
        final = graph.invoke({"query": abn, "abn": abn}, RESEARCH_RUN_CONFIG)
        result = compose_result(final)
        dossier = result.dossier
        assert dossier is not None, f"{abn} produced no dossier"
        assert dossier.mode == RESEARCH_MODE_AGENT
        assert dossier.limits_hit in LIMITS
        steps = final.get("agent_steps", 0)
        assert isinstance(steps, int) and steps <= 8
        page_texts = [page.text for page in pages.stored_pages(abn)]
        for finding in dossier.findings:
            if finding.source is FindingSource.WEBSITE:
                assert finding.quote is not None
                assert any(quote_supported(text, finding.quote) for text in page_texts), (
                    f"{abn} served a website finding the page does not support"
                )
        for record in dossier.tool_calls:
            assert record.tool in TOOL_NAMES
            assert record.accepted or record.reason
        ran += 1
    if ran == 0:
        pytest.skip("no golden provider has an agent recording and stored pages")
    if missing:
        pytest.skip(f"{len(missing)} of {len(golden)} golden providers lack a recording or pages")

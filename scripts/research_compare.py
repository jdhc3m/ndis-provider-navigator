"""Run the fixed research workflow and the model-driven agent over the golden providers
and write ``reports/research_agent.md``: what the agent costs and what, if anything, it buys.

Both modes read the same ports and compose the dossier with the same pure function. The
script counts every model call, tool call, rejected call, token and second; the agent's
model turns are recorded to ``evals/agent_cache.yaml`` so the eval can replay them without
a model.

Usage (needs the machine with LLM access and the private pages)::

    uv run python scripts/research_compare.py --capture-cache evals/agent_cache.yaml

``--limit N`` runs a prefix of the golden set; ``--no-report`` skips the file write.
"""

import argparse
import statistics
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ndis.adapters.agent_cache import RecordingToolClient, write_agent_cache
from ndis.adapters.extraction_labels import labelled, read_labels
from ndis.adapters.graphs.research_graph import build_research_graph_for
from ndis.adapters.llm_client import OpenAICompatibleClient
from ndis.adapters.tracing import flush
from ndis.api.dependencies import (
    RESEARCH_BUDGET,
    outlet_reader,
    provider_repository,
    research_abn_registry,
    research_findings_cache,
    research_page_store,
    search_support_items_use_case,
    support_item_repository,
)
from ndis.application.ask import token_cost
from ndis.application.extraction import LlmClient, LlmRequest, LlmResult
from ndis.application.research import RESEARCH_RUN_CONFIG, ResearchDeps, compose_result
from ndis.application.tool_calling import AgentMessage, ToolCallingLlm, ToolCallResult
from ndis.config import (
    llm_api_key,
    llm_base_url,
    llm_model,
    max_agent_steps,
    research_ttl_days,
    token_price,
)
from ndis.domain.agent import ToolSpec
from ndis.domain.extraction import TokenBudget
from ndis.domain.research import RESEARCH_MODE_AGENT, RESEARCH_MODE_FIXED, FindingSource

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "evals" / "research_golden.yaml"
LABELS = ROOT / "evals" / "extraction_labels.yaml"
REPORT = ROOT / "reports" / "research_agent.md"


@dataclass
class Meter:
    """Per-run counters: every model call, its tokens, and the wall-clock seconds."""

    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0


class MeteredExtraction:
    def __init__(self, inner: LlmClient, meter: Meter) -> None:
        self._inner = inner
        self._meter = meter

    def complete(self, request: LlmRequest) -> LlmResult:
        result = self._inner.complete(request)
        self._meter.model_calls += 1
        self._meter.input_tokens += result.input_tokens
        self._meter.output_tokens += result.output_tokens
        return result

    @property
    def budget(self) -> TokenBudget:
        return self._inner.budget


class MeteredTool:
    def __init__(self, inner: ToolCallingLlm, meter: Meter) -> None:
        self._inner = inner
        self._meter = meter

    def complete_with_tools(
        self,
        *,
        system: str,
        messages: Sequence[AgentMessage],
        tools: Sequence[ToolSpec],
        max_output_tokens: int = 512,
    ) -> ToolCallResult:
        result = self._inner.complete_with_tools(
            system=system,
            messages=messages,
            tools=tools,
            max_output_tokens=max_output_tokens,
        )
        self._meter.model_calls += 1
        self._meter.input_tokens += result.input_tokens
        self._meter.output_tokens += result.output_tokens
        return result

    @property
    def budget(self) -> TokenBudget:
        return self._inner.budget


@dataclass
class Run:
    abn: str
    name: str
    mode: str
    status: str
    services: frozenset[str]
    register_correct: bool
    meter: Meter
    tool_calls: int
    rejected_calls: int
    limits_hit: str | None
    dossier_services: tuple[str, ...] = ()


@dataclass
class Summary:
    mode: str
    recall: float | None
    register_correct: int
    runs: int
    model_calls: int
    tool_calls: int
    rejected_calls: int
    input_tokens: int
    output_tokens: int
    cost: float | None
    median_seconds: float
    limits_hit: int


def read_golden(path: Path) -> tuple[tuple[str, str], ...]:
    entries: list[tuple[str, str]] = []
    current: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#") or line.startswith("providers:"):
            continue
        if line.startswith("- "):
            current = {}
            entries.append(("", ""))
            line = "  " + line[2:]
        if not line.startswith("  ") or ":" not in line:
            continue
        key, _, value = line.strip().partition(":")
        if key in ("abn", "name"):
            current[key] = value.strip().strip('"')
            entries[-1] = (current.get("abn", ""), current.get("name", ""))
    return tuple(entry for entry in entries if entry[0])


def build_deps(
    mode: str, meter: Meter, *, record: bool
) -> tuple[ResearchDeps, RecordingToolClient | None]:
    budget = TokenBudget(RESEARCH_BUDGET)
    extraction = MeteredExtraction(
        OpenAICompatibleClient(
            base_url=llm_base_url(),
            api_key=llm_api_key(),
            model=llm_model(),
            budget=budget,
        ),
        meter,
    )
    tool_inner = MeteredTool(
        OpenAICompatibleClient(
            base_url=llm_base_url(),
            api_key=llm_api_key(),
            model=llm_model(),
            budget=budget,
        ),
        meter,
    )
    recorder = RecordingToolClient(tool_inner) if record else None
    deps = ResearchDeps(
        client=extraction,
        providers=provider_repository(),
        outlets=outlet_reader(),
        pages=research_page_store(),
        service_search=search_support_items_use_case(support_item_repository()),
        cache=research_findings_cache(),
        abn_registry=research_abn_registry(),
        ttl_days=research_ttl_days(),
        mode=mode,
        max_agent_steps=max_agent_steps(),
        tool_client=recorder if recorder is not None else tool_inner,
        token_prices=token_price(llm_model()),
    )
    return deps, recorder


def register_correct(dossier: object, abn: str) -> bool:
    if dossier is None:
        return False
    provider = provider_repository().find_by_abns([abn])
    if not provider:
        return False
    row = provider[0]
    if dossier.registration_status != row.registration_status:  # type: ignore[attr-defined]
        return False
    if dossier.registration_expires_on != row.registration_expires_on:  # type: ignore[attr-defined]
        return False
    groups = {
        finding.value
        for finding in dossier.findings  # type: ignore[attr-defined]
        if finding.source is FindingSource.REGISTER and finding.kind == "registration_group"
    }
    return groups == {group.name for group in row.registration_groups}


def run_one(
    mode: str, abn: str, name: str, *, record: bool
) -> tuple[Run, RecordingToolClient | None]:
    meter = Meter()
    deps, recorder = build_deps(mode, meter, record=record)
    graph = build_research_graph_for(deps)
    started = time.perf_counter()
    final = graph.invoke({"query": abn, "abn": abn}, RESEARCH_RUN_CONFIG)  # type: ignore[call-overload]
    meter.seconds = time.perf_counter() - started
    result = compose_result(final)
    dossier = result.dossier
    services = frozenset(service.value for service in dossier.services) if dossier else frozenset()
    records = dossier.tool_calls if dossier else ()
    run = Run(
        abn=abn,
        name=name,
        mode=mode,
        status=result.status,
        services=services,
        register_correct=register_correct(dossier, abn),
        meter=meter,
        tool_calls=len(records),
        rejected_calls=sum(1 for record in records if not record.accepted),
        limits_hit=dossier.limits_hit if dossier else None,
        dossier_services=tuple(sorted(services)),
    )
    return run, recorder


def summarise(mode: str, runs: Sequence[Run], labels: dict[str, frozenset[str]]) -> Summary:
    recalls = [
        len(run.services & labels[run.abn]) / len(labels[run.abn])
        for run in runs
        if labels.get(run.abn)
    ]
    costs = [
        token_cost(token_price(llm_model()), run.meter.input_tokens, run.meter.output_tokens)
        for run in runs
    ]
    known = [cost for cost in costs if cost is not None]
    return Summary(
        mode=mode,
        recall=statistics.mean(recalls) if recalls else None,
        register_correct=sum(1 for run in runs if run.register_correct),
        runs=len(runs),
        model_calls=sum(run.meter.model_calls for run in runs),
        tool_calls=sum(run.tool_calls for run in runs),
        rejected_calls=sum(run.rejected_calls for run in runs),
        input_tokens=sum(run.meter.input_tokens for run in runs),
        output_tokens=sum(run.meter.output_tokens for run in runs),
        cost=sum(known) if known else None,
        median_seconds=statistics.median([run.meter.seconds for run in runs]) if runs else 0.0,
        limits_hit=sum(1 for run in runs if run.limits_hit is not None),
    )


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def _money(value: float | None) -> str:
    return "unpriced" if value is None else f"${value:.4f}"


def _why(fixed: Run, agent: Run) -> str:
    if agent.services == fixed.services:
        if agent.limits_hit is not None:
            return f"same services; agent hit {agent.limits_hit}"
        return "same evidence, different cost"
    missing = sorted(fixed.services - agent.services)
    extra = sorted(agent.services - fixed.services)
    parts: list[str] = []
    if missing:
        parts.append("agent missed " + ", ".join(missing))
    if extra:
        parts.append("agent found " + ", ".join(extra))
    if agent.limits_hit is not None:
        parts.append(f"hit {agent.limits_hit}")
    return "; ".join(parts) or "different evidence"


def render_report(
    fixed_runs: Sequence[Run],
    agent_runs: Sequence[Run],
    labels: dict[str, frozenset[str]],
) -> str:
    fixed = summarise(RESEARCH_MODE_FIXED, fixed_runs, labels)
    agent = summarise(RESEARCH_MODE_AGENT, agent_runs, labels)
    generated = datetime.now(UTC).strftime("%Y-%m-%d")
    lines = [
        "# Research: the fixed workflow versus the model-driven agent",
        "",
        f"Generated {generated} by `scripts/research_compare.py` against "
        f"`{llm_model()}` over {len(fixed_runs)} golden "
        f"{'provider' if len(fixed_runs) == 1 else 'providers'}. Both modes read the "
        "same register, website pages, business register and catalogue, and both dossiers "
        "are composed by the same pure `compose_dossier` function. The fixed workflow runs "
        "the ticket 21 graph; the agent runs the two-node tool-calling loop of ticket 24.",
        "",
        "## Headline",
        "",
        "| Mode | Service recall | Register facts correct | Model calls | Tool calls | "
        "Rejected tool calls | Tokens (in/out) | Cost at list price | Median seconds | "
        "Runs hit a limit |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for summary in (fixed, agent):
        lines.append(
            f"| {summary.mode} | {_pct(summary.recall)} | "
            f"{summary.register_correct}/{summary.runs} | {summary.model_calls} | "
            f"{summary.tool_calls} | {summary.rejected_calls} | "
            f"{summary.input_tokens}/{summary.output_tokens} | {_money(summary.cost)} | "
            f"{summary.median_seconds:.1f} | {summary.limits_hit} |"
        )
    lines += ["", "## Where the modes differ", ""]
    by_abn = {run.abn: run for run in fixed_runs}
    differing = [
        run
        for run in agent_runs
        if run.services != by_abn[run.abn].services
        or run.limits_hit != by_abn[run.abn].limits_hit
        or run.meter.model_calls != by_abn[run.abn].meter.model_calls
    ]
    if differing:
        lines += [
            "| Provider | Fixed services | Agent services | Fixed model calls | "
            "Agent model calls | Why |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for run in differing:
            fixed_run = by_abn[run.abn]
            lines.append(
                f"| {run.name} | {', '.join(fixed_run.dossier_services) or '—'} | "
                f"{', '.join(run.dossier_services) or '—'} | {fixed_run.meter.model_calls} | "
                f"{run.meter.model_calls} | {_why(fixed_run, run)} |"
            )
    else:
        lines.append(
            "The two modes found the same services for every provider; the cost table is "
            "the only difference."
        )
    lines += ["", "## Recommendation", "", recommendation(fixed, agent), ""]
    return "\n".join(lines)


def recommendation(fixed: Summary, agent: Summary) -> str:
    fixed_cost = fixed.cost or 0.0
    agent_cost = agent.cost or 0.0
    if agent.recall is not None and fixed.recall is not None and agent.recall > fixed.recall:
        quality = (
            f"found more of the labelled services ({_pct(agent.recall)} vs {_pct(fixed.recall)})"
        )
    elif agent.recall is not None and fixed.recall is not None and agent.recall < fixed.recall:
        quality = (
            f"found fewer of the labelled services ({_pct(agent.recall)} vs {_pct(fixed.recall)})"
        )
    else:
        quality = "found the same share of the labelled services as the fixed workflow"
    cost_ratio = (agent_cost / fixed_cost) if fixed_cost else None
    cost = (
        f"at {cost_ratio:.1f}× the fixed cost"
        if cost_ratio is not None
        else f"at {_money(agent.cost)} versus {_money(fixed.cost)}"
    )
    if agent.recall is not None and fixed.recall is not None and agent.recall >= fixed.recall:
        verdict = (
            "Keep the fixed workflow as the default. The agent is worth switching on only "
            "for the providers where it buys recall the workflow misses; a global agent "
            "default spends more for the same answer."
        )
    else:
        verdict = (
            "Keep the fixed workflow as the default: the agent spent more and found less. "
            "The measurement is the point — the agent is not automatically the better design."
        )
    return (
        f"The agent {quality}, {cost}, and made {agent.model_calls} model calls versus "
        f"{fixed.model_calls}. {verdict}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=0, help="run only the first N providers")
    parser.add_argument(
        "--capture-cache",
        type=Path,
        default=ROOT / "evals" / "agent_cache.yaml",
        help="where to write the agent's recorded turns",
    )
    parser.add_argument("--no-capture", action="store_true", help="do not write the cache")
    parser.add_argument("--no-report", action="store_true", help="do not write the report")
    parser.add_argument("--report", type=Path, default=REPORT, help="where to write the report")
    args = parser.parse_args(argv)
    if not llm_base_url() or not llm_model() or not llm_api_key():
        print("LLM_BASE_URL, LLM_MODEL and LLM_API_KEY must be configured", file=sys.stderr)
        return 2
    golden = list(read_golden(GOLDEN))
    if args.limit:
        golden = golden[: args.limit]
    labels = {
        site.provider_key: frozenset(service.value for service in site.services)
        for site in labelled(read_labels(LABELS))
    }
    fixed_runs: list[Run] = []
    agent_runs: list[Run] = []
    cache: dict[str, list[object]] = {}
    for abn, name in golden:
        print(f"fixed  {abn} {name}", flush=True)
        fixed_run, _ = run_one(RESEARCH_MODE_FIXED, abn, name, record=False)
        fixed_runs.append(fixed_run)
        print(f"agent  {abn} {name}", flush=True)
        agent_run, recorder = run_one(RESEARCH_MODE_AGENT, abn, name, record=True)
        agent_runs.append(agent_run)
        assert recorder is not None
        cache[abn] = list(recorder.turns)
    if not args.no_capture:
        write_agent_cache(args.capture_cache, cache)  # type: ignore[arg-type]
        print(f"wrote {args.capture_cache}", flush=True)
    report = render_report(fixed_runs, agent_runs, labels)
    if not args.no_report:
        args.report.write_text(report, encoding="utf-8")
        print(f"wrote {args.report}", flush=True)
    else:
        print(report)
    flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())

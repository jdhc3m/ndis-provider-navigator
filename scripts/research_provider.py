"""Run one provider through the research graph: print each node's step as it finishes and
the composed dossier, or the ambiguous shortlist / not-on-register answer.

Usage: ``uv run python scripts/research_provider.py --abn 12345678901 [--refresh]`` or
``--name "Provider Name"``. The live wiring mirrors the API's composition root
(``ndis.api.dependencies``): the register and catalogue from ``NDIS_DB_PATH``, the polite
fetcher over the private pages directory, the findings cache from ``CHAT_DATABASE_URL``
(the no-op default), and the ABN Lookup registry from ``ABN_LOOKUP_GUID`` (absent, the
business-register source is skipped). The LLM environment must be configured as for the
API, since the run extracts each page through the configured endpoint.
"""

import argparse
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from ndis.adapters.graphs.research_graph import build_research_graph
from ndis.api.dependencies import (
    outlet_reader,
    provider_repository,
    research_abn_registry,
    research_findings_cache,
    research_llm_client,
    research_page_store,
    search_support_items_use_case,
    support_item_repository,
)
from ndis.application.research import RESEARCH_RUN_CONFIG, ResearchDeps, compose_result
from ndis.config import llm_model, research_ttl_days, token_price
from ndis.domain.research import merge_findings


def build_deps() -> ResearchDeps:
    return ResearchDeps(
        client=research_llm_client(),
        providers=provider_repository(),
        outlets=outlet_reader(),
        pages=research_page_store(),
        service_search=search_support_items_use_case(support_item_repository()),
        cache=research_findings_cache(),
        abn_registry=research_abn_registry(),
        ttl_days=research_ttl_days(),
        token_prices=token_price(llm_model()),
    )


def _accumulate(final: dict[str, Any], update: Mapping[str, Any]) -> None:
    """Fold a streamed node update into the final state, applying the state's reducers."""
    for key, value in update.items():
        if key == "steps":
            final.setdefault("steps", []).extend(value)
        elif key == "findings":
            final["findings"] = merge_findings(final.get("findings", []), value)
        else:
            final[key] = value


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--abn", default=None, help="the provider's ABN")
    parser.add_argument("--name", default=None, help="the provider's name")
    parser.add_argument("--refresh", action="store_true", help="bypass a fresh cache")
    args = parser.parse_args(argv)
    if bool(args.abn) == bool(args.name):
        parser.error("provide exactly one of --abn or --name")
    graph = build_research_graph(build_deps())
    final: dict[str, Any] = {}
    for chunk in graph.stream(
        {
            "query": args.abn or args.name,
            "abn": args.abn,
            "name": args.name,
            "refresh": args.refresh,
        },
        RESEARCH_RUN_CONFIG,
        stream_mode="updates",
        version="v2",
    ):
        for node, update in chunk["data"].items():
            if not isinstance(update, dict):
                continue
            _accumulate(final, update)
            kinds = [step.kind for step in update.get("steps", [])]
            print(f"{node}: {', '.join(kinds) or 'done'}")
    result = compose_result(final)  # type: ignore[arg-type]
    print(f"status: {result.status}")
    if result.candidates:
        for candidate in result.candidates:
            print(f"  candidate: {candidate.abn} {candidate.business_name}")
    if result.dossier is not None:
        dossier = result.dossier
        print(f"dossier: {dossier.business_name} ({dossier.abn}) {dossier.registration_status}")
        for flag in dossier.flags:
            print(f"  flag: {flag}")
        for finding in dossier.findings:
            print(f"  finding: {finding.source.value}/{finding.kind}={finding.value}")
        for group in dossier.prices:
            print(f"  price: {group.phrase} ({group.total} items)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

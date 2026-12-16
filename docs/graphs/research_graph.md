# The research graph

Generated from `build_research_graph` in `src/ndis/adapters/graphs/research_graph.py`; a
test fails when this file drifts from the diagram the code generates
(`tests/test_research_graph.py`). `resolve_provider` routes a not-on-register query and an
ambiguous shortlist straight to `END` (nothing is fetched), a fresh cache hit to
`price_context` (no fetch, no model call), and a research query through `start_research`
into `register_facts`, `abn_lookup` and `list_pages` in parallel. `list_pages` fans out one
`extract_page` per page through `Send`; the pages join at `assess`, which either stops or
loops through `pick_more_pages` for another bounded round. The tail is `price_context` →
`cross_check` → `save_findings` → `compose_dossier`. `abn_lookup` is an independent sources
branch (like `register_facts`): its own `RetryPolicy`, degrading to `abr_unavailable` after
its retries are spent and to `abr_not_configured` with no GUID, so one failing source can
never sink the run or the others.

An ambiguous name never leaves the graph as a result: the resolve node raises an
`interrupt` of kind `choose_provider` whose options are the candidates, and the
conditional edge loops back to `resolve_provider` while the answer names none of them
(the ticket 22 pause, resumed with an ABN). Every node also emits one custom `progress`
event for a streamed run.

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	resolve_provider(resolve_provider)
	start_research(start_research)
	register_facts(register_facts)
	abn_lookup(abn_lookup)
	list_pages(list_pages)
	extract_page(extract_page)
	assess(assess)
	pick_more_pages(pick_more_pages)
	price_context(price_context)
	cross_check(cross_check)
	save_findings(save_findings)
	compose_dossier(compose_dossier)
	__end__([<p>__end__</p>]):::last
	__start__ --> resolve_provider;
	assess -. &nbsp;fetch_more&nbsp; .-> pick_more_pages;
	assess -. &nbsp;stop&nbsp; .-> price_context;
	cross_check -. &nbsp;cached&nbsp; .-> compose_dossier;
	cross_check -. &nbsp;research&nbsp; .-> save_findings;
	extract_page --> assess;
	list_pages -.-> assess;
	list_pages -.-> extract_page;
	pick_more_pages -.-> assess;
	pick_more_pages -.-> extract_page;
	price_context --> cross_check;
	resolve_provider -. &nbsp;not_on_register&nbsp; .-> __end__;
	resolve_provider -. &nbsp;cached&nbsp; .-> price_context;
	resolve_provider -. &nbsp;research&nbsp; .-> start_research;
	save_findings --> compose_dossier;
	start_research --> abn_lookup;
	start_research --> list_pages;
	start_research --> register_facts;
	abn_lookup --> __end__;
	compose_dossier --> __end__;
	register_facts --> __end__;
	resolve_provider -. &nbsp;reask&nbsp; .-> resolve_provider;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc

```

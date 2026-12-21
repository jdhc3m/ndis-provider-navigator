# The model-driven research agent graph

Generated from `build_research_agent_graph` in
`src/ndis/adapters/graphs/research_agent_graph.py`; a test fails when this file drifts from
the diagram the code generates (`tests/test_research_agent_graph.py`). `resolve_provider`
routes a not-on-register query and an ambiguous shortlist straight to `END`, a fresh cache
hit to the deterministic `price_context` node (no fetch, no model call), and a research
query to the two-node ReAct loop: `agent` asks the tool-calling port to pick a tool or
finish, `tools` guards and runs each requested call, and the edge loops back to `agent`
until the model stops or `MAX_AGENT_STEPS` is reached. The shared tail is `cross_check` →
`save_findings` → `compose_dossier` — the same nodes and the same pure composer as the
fixed graph. Reaching a limit ends the run normally and the dossier names it.

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	resolve_provider(resolve_provider)
	agent(agent)
	tools(tools)
	price_context(price_context)
	cross_check(cross_check)
	save_findings(save_findings)
	compose_dossier(compose_dossier)
	__end__([<p>__end__</p>]):::last
	__start__ --> resolve_provider;
	agent -.-> cross_check;
	agent -. &nbsp;agent&nbsp; .-> tools;
	cross_check -. &nbsp;cached&nbsp; .-> compose_dossier;
	cross_check -. &nbsp;research&nbsp; .-> save_findings;
	price_context --> cross_check;
	resolve_provider -. &nbsp;not_on_register&nbsp; .-> __end__;
	resolve_provider -. &nbsp;research&nbsp; .-> agent;
	resolve_provider -. &nbsp;cached&nbsp; .-> price_context;
	save_findings --> compose_dossier;
	tools --> agent;
	compose_dossier --> __end__;
	resolve_provider -. &nbsp;reask&nbsp; .-> resolve_provider;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc

```

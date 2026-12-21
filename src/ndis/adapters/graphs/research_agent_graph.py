"""The model-driven research agent graph: the shape of ``docs/graphs/research_agent_graph.md``.

The only difference from the fixed graph is the middle: after ``resolve_provider`` the
``agent`` node asks the tool-calling port what to do next, the ``tools`` node validates
and runs each requested call, and the edge loops back to ``agent`` until the model stops
asking for tools or ``MAX_AGENT_STEPS`` is reached. The tail — ``cross_check``,
``save_findings``, ``compose_dossier`` — is the same wiring as the fixed graph, and the
dossier is composed by the same pure function. A fresh cache hit bypasses the loop and
goes through the deterministic ``price_context`` node, exactly as a fixed run does.

No business rule lives here: the guard is in :mod:`ndis.domain.agent`, tool execution and
the stages are in :mod:`ndis.application.agent`, and each node is a thin wrapper.
"""

import json
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

from ndis.application.agent import (
    AGENT_SYSTEM_PROMPT,
    agent_step,
    build_agent_messages,
    execute_tool,
    initial_transcript,
    tool_definitions,
    tool_record,
    tool_result_message,
)
from ndis.application.chat import INVALID_LOCALITY_OPTION, provider_pending_question
from ndis.application.extraction import BudgetExhausted
from ndis.application.research import (
    ResearchDeps,
    ResearchState,
    compose_dossier_stage,
    cross_check_stage,
    price_context_stage,
    resolve_stage,
    save_findings_stage,
)
from ndis.application.tool_calling import AgentMessage
from ndis.domain.agent import guard_tool_call
from ndis.domain.research import (
    LIMIT_MAX_AGENT_STEPS,
    LIMIT_TOKEN_BUDGET,
    ResearchStatus,
    provider_choice_of,
    website_services,
)


def build_research_agent_graph(
    deps: ResearchDeps, checkpointer: BaseCheckpointSaver | bool | None = None
) -> CompiledStateGraph:
    """The compiled agent graph over the given use-case dependencies.

    The checkpointer rule is the fixed graph's (ticket 22): ``False`` refuses any
    checkpointer because the state carries stored page text and raw HTML in the Send-style
    per-page work; the chat graph embeds this graph with ``False`` and pauses through the
    parent's checkpoint. Every node emits one custom ``progress`` event carrying counts and
    URLs only.
    """
    tool_client = deps.tool_client
    assert tool_client is not None, "the agent graph needs a tool-calling client"

    def resolve_provider_node(state: ResearchState) -> dict[str, Any]:
        writer = get_stream_writer()
        query = state.get("abn") or state.get("name") or ""
        writer({"message": f"Resolving {query}"})
        result = resolve_stage(
            deps, abn=state.get("abn"), name=state.get("name"), refresh=state.get("refresh", False)
        )
        if result.status is ResearchStatus.AMBIGUOUS:
            payload = provider_pending_question(result.candidates)
            error = state.get("provider_error")
            if error is not None:
                payload = {**payload, "reason": error}
            choice = interrupt(payload)
            chosen = provider_choice_of(choice, result.candidates)
            if chosen is None:
                return {"provider_error": INVALID_LOCALITY_OPTION}
            writer({"message": f"Resolving ABN {chosen.abn}"})
            result = resolve_stage(
                deps, abn=chosen.abn, name=None, refresh=state.get("refresh", False)
            )
        return {
            "status": result.status,
            "provider": result.provider,
            "candidates": result.candidates,
            "cached": result.cached,
            "findings": list(result.findings),
            "provider_error": None,
            "steps": [result.step],
        }

    def agent_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "agent runs only for a resolved provider"
        steps_taken = state.get("agent_steps", 0)
        if steps_taken >= deps.max_agent_steps:
            return {
                "agent_finished": True,
                "limits_hit": LIMIT_MAX_AGENT_STEPS,
                "steps": [
                    agent_step(
                        deps,
                        input_summary=f"{steps_taken} steps",
                        output_summary="step limit reached",
                        started=deps.clock(),
                    )
                ],
            }
        messages: tuple[AgentMessage, ...] = state.get("agent_messages") or initial_transcript(
            provider
        )
        get_stream_writer()({"message": f"Agent step {steps_taken + 1} of {deps.max_agent_steps}"})
        started = deps.clock()
        try:
            result = tool_client.complete_with_tools(
                system=AGENT_SYSTEM_PROMPT,
                messages=messages,
                tools=tool_definitions(),
            )
        except BudgetExhausted:
            return {
                "agent_finished": True,
                "limits_hit": LIMIT_TOKEN_BUDGET,
                "steps": [
                    agent_step(
                        deps,
                        input_summary=f"step {steps_taken + 1}",
                        output_summary="budget exhausted",
                        started=started,
                    )
                ],
            }
        transcript = build_agent_messages(previous=messages, result=result)
        calls = ", ".join(call.name for call in result.tool_calls) or "finished"
        step = agent_step(
            deps,
            input_summary=f"step {steps_taken + 1}",
            output_summary=calls,
            started=started,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
        )
        return {
            "agent_messages": transcript,
            "agent_steps": steps_taken + 1,
            "agent_finished": not result.tool_calls,
            "steps": [step],
        }

    def tools_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "tools run only for a resolved provider"
        messages: tuple[AgentMessage, ...] = state.get("agent_messages", ())
        calls = messages[-1].tool_calls if messages else ()
        allowed = set(state.get("allowed_urls", ()))
        findings: list[Any] = []
        prices: list[Any] = []
        records: list[Any] = []
        results: list[AgentMessage] = []
        rejected = 0
        for call in calls:
            started = deps.clock()
            get_stream_writer()({"message": f"Tool: {call.name}"})
            reason = guard_tool_call(
                call, website_domain=provider.website_domain, allowed_urls=tuple(allowed)
            )
            if reason is not None:
                milliseconds = max(0, round((deps.clock() - started) * 1000))
                records.append(
                    tool_record(call, accepted=False, reason=reason, milliseconds=milliseconds)
                )
                results.append(tool_result_message(call, _error_result(call.name, reason)))
                rejected += 1
                continue
            try:
                outcome = execute_tool(deps, provider, call)
            except BudgetExhausted:
                return {
                    "agent_finished": True,
                    "limits_hit": LIMIT_TOKEN_BUDGET,
                    "tool_calls": records,
                    "rejected_calls": rejected,
                }
            except Exception:
                milliseconds = max(0, round((deps.clock() - started) * 1000))
                records.append(
                    tool_record(call, accepted=True, reason=None, milliseconds=milliseconds)
                )
                results.append(tool_result_message(call, _error_result(call.name, "tool_failed")))
                continue
            milliseconds = max(0, round((deps.clock() - started) * 1000))
            records.append(tool_record(call, accepted=True, reason=None, milliseconds=milliseconds))
            results.append(tool_result_message(call, outcome.content))
            findings.extend(outcome.findings)
            prices.extend(outcome.prices)
            allowed.update(outcome.allowed_urls)
        update: dict[str, Any] = {
            "agent_messages": (*messages, *results),
            "findings": findings,
            "prices": prices,
            "tool_calls": records,
            "rejected_calls": rejected,
            "allowed_urls": tuple(sorted(allowed)),
        }
        return update

    def price_context_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "price_context runs only for a resolved provider"
        services = website_services(state.get("findings", ()))
        get_stream_writer()({"message": f"Pricing {len(services)} services from the catalogue"})
        result = price_context_stage(deps, provider.abn, services)
        return {"prices": result.prices, "findings": list(result.findings), "steps": [result.step]}

    def cross_check_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "cross_check runs only for a resolved provider"
        get_stream_writer()(
            {"message": f"Cross-checking {len(state.get('findings', ()))} findings"}
        )
        result = cross_check_stage(deps, provider, state.get("findings", ()))
        return {"flags": result.flags, "services": result.services, "steps": [result.step]}

    def save_findings_node(state: ResearchState) -> dict[str, Any]:
        provider = state["provider"]
        assert provider is not None, "save_findings runs only for a resolved provider"
        get_stream_writer()({"message": f"Saving {len(state.get('findings', ()))} findings"})
        result = save_findings_stage(deps, provider.abn, state.get("findings", ()))
        return {"steps": [result.step]}

    def compose_dossier_node(state: ResearchState) -> dict[str, Any]:
        dossier, step = compose_dossier_stage(deps, state)
        return {"dossier": dossier, "steps": [step]}

    def route_resolve(state: ResearchState) -> str:
        if state.get("provider_error"):
            return "reask"
        status = state.get("status")
        if status is ResearchStatus.NOT_ON_REGISTER:
            return "not_on_register"
        if status is ResearchStatus.AMBIGUOUS:
            return "ambiguous"
        return "cached" if state.get("cached") else "research"

    def route_agent(state: ResearchState) -> str:
        return "agent" if not state.get("agent_finished") else "cross_check"

    def route_save(state: ResearchState) -> str:
        return "cached" if state.get("cached") else "research"

    builder = StateGraph(ResearchState)
    builder.add_node("resolve_provider", resolve_provider_node)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_node("price_context", price_context_node)
    builder.add_node("cross_check", cross_check_node)
    builder.add_node("save_findings", save_findings_node)
    builder.add_node("compose_dossier", compose_dossier_node)

    builder.add_edge(START, "resolve_provider")
    builder.add_conditional_edges(
        "resolve_provider",
        route_resolve,
        {
            "reask": "resolve_provider",
            "not_on_register": END,
            "cached": "price_context",
            "research": "agent",
        },
    )
    builder.add_conditional_edges(
        "agent", route_agent, {"agent": "tools", "cross_check": "cross_check"}
    )
    builder.add_edge("tools", "agent")
    builder.add_edge("price_context", "cross_check")
    builder.add_conditional_edges(
        "cross_check", route_save, {"cached": "compose_dossier", "research": "save_findings"}
    )
    builder.add_edge("save_findings", "compose_dossier")
    builder.add_edge("compose_dossier", END)
    return builder.compile(checkpointer=checkpointer)


def _error_result(tool: str, reason: str) -> str:
    """The compact error result a rejected or failed call returns to the model."""
    return json.dumps({"tool": tool, "error": reason}, sort_keys=True, separators=(",", ":"))

"""Read and write ``evals/agent_cache.yaml``: the agent's recorded model turns.

The file is the same small, comment-headed JSON-compatible YAML the other eval files use,
parsed here without a YAML dependency. One entry per provider ABN holds the ordered turns
the model produced; a replay returns them in order and finishes after the last, so the
eval calls no model. The arguments are JSON-plain and carry no page text.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ndis.application.tool_calling import AgentMessage, ToolCallingLlm, ToolCallResult
from ndis.domain.agent import ToolCall, ToolSpec
from ndis.domain.extraction import TokenBudget

HEADER = (
    "# Recorded tool-calling turns for the model-driven research agent (ticket 24).\n"
    "# One entry per provider ABN, in the order the model produced them. The eval\n"
    "# (evals/test_agent_replay.py) replays these so CI calls no model. The body is\n"
    "# JSON, which is valid YAML; the comments above are skipped by the reader.\n"
)


class AgentCacheFormatError(ValueError):
    """The cache file does not follow the shape this module reads."""


@dataclass(frozen=True)
class RecordedTurn:
    """One recorded model turn: its text and the tool calls it chose."""

    content: str
    tool_calls: tuple[ToolCall, ...]


def read_agent_cache(path: Path) -> dict[str, tuple[RecordedTurn, ...]]:
    """Parse the cache; raises ``AgentCacheFormatError`` on a malformed entry."""
    body = "\n".join(
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    try:
        document = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AgentCacheFormatError(f"{path}: not readable JSON/YAML: {exc}") from exc
    if not isinstance(document, dict):
        raise AgentCacheFormatError(f"{path}: the top level must be a mapping of ABN to turns")
    cache: dict[str, tuple[RecordedTurn, ...]] = {}
    for abn, raw_turns in document.items():
        if not isinstance(abn, str) or not isinstance(raw_turns, list):
            raise AgentCacheFormatError(f"{path}: entry {abn!r} is not a list of turns")
        turns: list[RecordedTurn] = []
        for raw in raw_turns:
            if not isinstance(raw, dict):
                raise AgentCacheFormatError(f"{path}: a turn is not an object")
            content = raw.get("content", "")
            raw_calls = raw.get("tool_calls", [])
            if not isinstance(content, str) or not isinstance(raw_calls, list):
                raise AgentCacheFormatError(f"{path}: a turn has the wrong shape")
            calls: list[ToolCall] = []
            for raw_call in raw_calls:
                if not isinstance(raw_call, dict):
                    raise AgentCacheFormatError(f"{path}: a tool call is not an object")
                call_id = raw_call.get("id")
                name = raw_call.get("name")
                arguments = raw_call.get("arguments", {})
                extra = raw_call.get("extra", {})
                if (
                    not isinstance(call_id, str)
                    or not isinstance(name, str)
                    or not isinstance(arguments, dict)
                    or not isinstance(extra, dict)
                ):
                    raise AgentCacheFormatError(f"{path}: a tool call has the wrong shape")
                calls.append(ToolCall(call_id, name, arguments, extra))
            turns.append(RecordedTurn(content, tuple(calls)))
        cache[abn] = tuple(turns)
    return cache


def write_agent_cache(path: Path, cache: dict[str, Sequence[RecordedTurn]]) -> None:
    """Write the cache deterministically (sorted ABNs, one turn per line group)."""
    document = {
        abn: [
            {
                "content": turn.content,
                "tool_calls": [
                    {
                        "id": call.id,
                        "name": call.name,
                        "arguments": dict(call.arguments),
                    }
                    for call in turn.tool_calls
                ],
            }
            for turn in turns
        ]
        for abn, turns in sorted(cache.items())
    }
    path.write_text(
        HEADER + json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


class ReplayToolClient:
    """A tool-calling model that replays one provider's recorded turns and then finishes."""

    def __init__(self, turns: Sequence[RecordedTurn]) -> None:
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
        return ToolCallResult(turn.content, turn.tool_calls, 0, 0)

    @property
    def budget(self) -> TokenBudget:
        return TokenBudget(0)


class RecordingToolClient:
    """Wrap a real tool-calling client and record each turn for the cache."""

    def __init__(self, inner: ToolCallingLlm) -> None:
        self._inner = inner
        self.turns: list[RecordedTurn] = []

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
        self.turns.append(RecordedTurn(result.content, result.tool_calls))
        return result

    @property
    def budget(self) -> TokenBudget:
        return self._inner.budget

    def close(self) -> None:
        close = getattr(self._inner, "close", None)
        if close is not None:
            close()

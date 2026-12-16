"""The tool-calling port the model-driven research agent uses.

The port is deliberately framework-free: one chat turn that may answer with tool calls,
over plain dataclasses the adapter maps onto the endpoint's native ``tools`` parameter.
No LangChain chat-model class is involved, so every model call keeps going through the
project's single ``LlmClient`` adapter and its pacing, retries, budget and tracing.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from ndis.domain.agent import ToolCall, ToolSpec
from ndis.domain.extraction import TokenBudget


@dataclass(frozen=True)
class AgentMessage:
    """One transcript entry sent to the endpoint: a user instruction, an assistant turn
    (with zero or more tool calls) or a tool result paired by id. JSON-plain."""

    role: str
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class ToolCallResult:
    """The model's answer to one tool-calling turn: free text (ignored for the dossier),
    the tool calls it chose, and the token usage the endpoint reported."""

    content: str
    tool_calls: tuple[ToolCall, ...]
    input_tokens: int
    output_tokens: int


class ToolCallingLlm(Protocol):
    """The tool-calling port: one chat completion that may answer with tool calls."""

    def complete_with_tools(
        self,
        *,
        system: str,
        messages: Sequence[AgentMessage],
        tools: Sequence[ToolSpec],
        max_output_tokens: int = 512,
    ) -> ToolCallResult:
        """The model's chosen tool calls or finishing text; raises ``LlmError`` on
        permanent failures and ``BudgetExhausted`` when the budget cannot cover it."""
        ...

    @property
    def budget(self) -> TokenBudget:
        """The token budget this client has spent so far."""
        ...

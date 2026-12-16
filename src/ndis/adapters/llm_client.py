"""An ``LlmClient`` over any OpenAI-compatible chat endpoint, speaking the
``POST {base_url}/chat/completions`` wire format with JSON-object responses.

Run hygiene, all enforced here for every call:

- Requests are at least ``interval`` seconds apart (measured on a monotonic clock from the
  start of the previous request), because free-tier endpoints are rate-limited per minute.
- A transient answer (429, 5xx, timeout, dropped connection, or a 2xx whose body is not
  JSON) is retried up to ``max_attempts`` with exponential backoff (``backoff_base``
  doubling, capped at ``backoff_cap``); a ``Retry-After`` header is honoured when longer.
  A 4xx answer is permanent: ``LlmError`` with no retry.
- The per-run ``TokenBudget`` is checked before a request is sent (against the domain's
  deterministic character estimate) and debited with the endpoint's reported usage after
  it; ``BudgetExhausted`` is raised when the next request cannot fit.
- The API key travels only in the ``Authorization`` header and is never logged.
"""

import json
import time
from collections.abc import Callable, Sequence

import httpx

from ndis.application.extraction import BudgetExhausted, LlmError, LlmRequest, LlmResult
from ndis.application.pricing import EmbeddingClient, EmbeddingError, EmbeddingsResult
from ndis.application.tool_calling import AgentMessage, ToolCallResult
from ndis.domain.agent import ToolCall, ToolSpec
from ndis.domain.extraction import TokenBudget, estimated_tokens

DEFAULT_INTERVAL_SECONDS = 6.0
DEFAULT_TIMEOUT_SECONDS = 60.0
MAX_ATTEMPTS = 4
BACKOFF_BASE_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 30.0


class OpenAICompatibleClient(EmbeddingClient):
    """Paced, budgeted ``LlmClient`` and ``EmbeddingClient``; ``clock`` and ``sleep`` are
    injectable. Embeddings share the pacing, retry and budget machinery of completions."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        budget: TokenBudget,
        embed_model: str | None = None,
        interval: float = DEFAULT_INTERVAL_SECONDS,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_attempts: int = MAX_ATTEMPTS,
        backoff_base: float = BACKOFF_BASE_SECONDS,
        backoff_cap: float = BACKOFF_CAP_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/") + "/"
        self._model = model
        self._embed_model = (embed_model or "").strip() or None
        self._budget = budget
        self._interval = interval
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base
        self._backoff_cap = backoff_cap
        self._clock = clock
        self._sleep = sleep
        self._last_request_at: float | None = None
        self.last_endpoint_seconds: float | None = None
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    @property
    def model(self) -> str:
        """The completion model id this client asks the endpoint for."""
        return self._model

    @property
    def embed_model(self) -> str:
        """The embedding model id, or the empty string when none is configured."""
        return self._embed_model or ""

    @property
    def budget(self) -> TokenBudget:
        return self._budget

    def complete(self, request: LlmRequest) -> LlmResult:
        prompt_chars = len(request.system) + len(request.user)
        if self._budget.would_exceed(estimated_tokens("x" * prompt_chars)):
            raise BudgetExhausted(
                f"budget {self._budget.spent}/{self._budget.limit} cannot fit the request"
            )
        body = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": request.max_output_tokens,
        }
        for attempt in range(1, self._max_attempts + 1):
            if attempt == 1:
                self._pace()
            response = self._post(body, attempt)
            if response is None:
                continue
            outcome = _parse_success(response, prompt_chars)
            if outcome is None:
                continue  # undecodable 2xx body: one more attempt may spell it correctly
            text, input_tokens, output_tokens = outcome
            self._budget = self._budget.spend(input_tokens + output_tokens)
            return LlmResult(text, input_tokens, output_tokens)
        raise LlmError(f"endpoint failed after {self._max_attempts} attempts")

    def embed(self, texts: Sequence[str]) -> EmbeddingsResult:
        """One embedding vector per input text, in input order, from the embeddings
        endpoint; same pacing, retries and budget as ``complete``."""
        if not self._embed_model:
            raise EmbeddingError("no embed model configured")
        batch = list(texts)
        chars = sum(len(text) for text in batch)
        if self._budget.would_exceed(estimated_tokens("x" * chars)):
            raise BudgetExhausted(
                f"budget {self._budget.spent}/{self._budget.limit} cannot fit the batch"
            )
        body: dict[str, object] = {"model": self._embed_model, "input": batch}
        for attempt in range(1, self._max_attempts + 1):
            if attempt == 1:
                self._pace()
            response = self._post(body, attempt, path="embeddings", error=EmbeddingError)
            if response is None:
                continue
            outcome = _parse_embeddings(response, chars)
            if outcome is None:
                continue  # undecodable 2xx body: one more attempt may spell it correctly
            vectors, input_tokens = outcome
            self._budget = self._budget.spend(input_tokens)
            return EmbeddingsResult(vectors=tuple(vectors), input_tokens=input_tokens)
        raise EmbeddingError(f"embedding endpoint failed after {self._max_attempts} attempts")

    def _backoff(self, attempt: int) -> float:
        return min(self._backoff_cap, self._backoff_base * 2 ** (attempt - 1))

    def _pace(self) -> None:
        now = self._clock()
        if self._last_request_at is not None:
            delay = self._last_request_at + self._interval - now
            if delay > 0:
                self._sleep(delay)
        self._last_request_at = self._clock()

    def _wait_before_retry(self, attempt: int, at_least: float = 0.0) -> None:
        if attempt >= self._max_attempts:
            return
        delay = min(self._backoff_cap, max(self._backoff(attempt), at_least))
        self._sleep(delay)
        self._last_request_at = self._clock()

    def _post(
        self,
        body: dict[str, object],
        attempt: int,
        path: str = "chat/completions",
        error: type[Exception] = LlmError,
    ) -> httpx.Response | None:
        """One POST to ``{base_url}/{path}``; ``None`` means the failure was transient and
        worth another attempt.

        The backoff itself is the wait before the next attempt, so the pacing clock is
        advanced across it and the last attempt of a request sleeps no more."""
        try:
            started = self._clock()
            response = self._client.post(self._base_url + path, json=body)
            # The endpoint latency of the most recent POST — the successful attempt when
            # the call succeeded — excluding pacing waits and retry backoffs, which are
            # the adapter's own rhythm and not the endpoint's speed. Tracing and the cost
            # measurements report this, not the wall-clock around the whole call.
            self.last_endpoint_seconds = self._clock() - started
        except (httpx.TimeoutException, httpx.TransportError):
            self._wait_before_retry(attempt)
            return None
        if response.status_code == 429 or response.status_code >= 500:
            header = response.headers.get("Retry-After", "")
            try:
                retry_after = max(0.0, float(header))
            except ValueError:
                retry_after = 0.0
            self._wait_before_retry(attempt, at_least=retry_after)
            return None
        if response.status_code >= 400:
            raise error(f"endpoint rejected the request: HTTP {response.status_code}")
        return response

    def complete_with_tools(
        self,
        *,
        system: str,
        messages: Sequence["AgentMessage"],
        tools: Sequence["ToolSpec"],
        max_output_tokens: int = 512,
    ) -> "ToolCallResult":
        """One tool-calling turn: the endpoint's native ``tools`` parameter over the paced,
        retried and budgeted transport, returning the model's tool calls or its finishing
        text. The same pacing, retries, token budget and tracing as every completion."""
        wire = _wire_messages(system, messages)
        tool_payload = [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters(),
                },
            }
            for spec in tools
        ]
        prompt_chars = len(json.dumps(wire, ensure_ascii=False)) + len(
            json.dumps(tool_payload, ensure_ascii=False)
        )
        if self._budget.would_exceed(estimated_tokens("x" * prompt_chars)):
            raise BudgetExhausted(
                f"budget {self._budget.spent}/{self._budget.limit} cannot fit the request"
            )
        body: dict[str, object] = {
            "model": self._model,
            "messages": wire,
            "tools": tool_payload,
            "tool_choice": "auto",
            "max_tokens": max_output_tokens,
        }
        for attempt in range(1, self._max_attempts + 1):
            if attempt == 1:
                self._pace()
            response = self._post(body, attempt)
            if response is None:
                continue
            outcome = _parse_tool_success(response, prompt_chars)
            if outcome is None:
                continue
            content, tool_calls, input_tokens, output_tokens = outcome
            self._budget = self._budget.spend(input_tokens + output_tokens)
            return ToolCallResult(content, tool_calls, input_tokens, output_tokens)
        raise LlmError(f"endpoint failed after {self._max_attempts} attempts")


def _wire_messages(system: str, messages: Sequence[AgentMessage]) -> list[dict[str, object]]:
    """The endpoint's messages list from the port's transcript, including assistant tool
    calls and tool results paired by id."""
    wire: list[dict[str, object]] = [{"role": "system", "content": system}]
    for message in messages:
        entry: dict[str, object] = {"role": message.role, "content": message.content}
        if message.role == "assistant" and message.tool_calls:
            entry["content"] = message.content or None
            entry["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(
                            dict(call.arguments), ensure_ascii=False, sort_keys=True
                        ),
                    },
                    **({"extra_content": dict(call.extra)} if call.extra else {}),
                }
                for call in message.tool_calls
            ]
        elif message.role == "tool":
            entry["tool_call_id"] = message.tool_call_id
            if message.name is not None:
                entry["name"] = message.name
        wire.append(entry)
    return wire


def _parse_tool_success(
    response: httpx.Response, prompt_chars: int
) -> tuple[str, tuple[ToolCall, ...], int, int] | None:
    """``(content, tool_calls, input_tokens, output_tokens)`` from a 2xx tool-calling body,
    or ``None`` when the body is not the shape we asked for (worth one more attempt)."""
    try:
        document = json.loads(response.text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    choices = document.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if content is None:
        content = ""
    if not isinstance(content, str):
        return None
    raw_calls = message.get("tool_calls")
    calls: list[ToolCall] = []
    if raw_calls is not None:
        if not isinstance(raw_calls, list):
            return None
        for raw in raw_calls:
            if not isinstance(raw, dict):
                return None
            call_id = raw.get("id")
            function = raw.get("function")
            if not isinstance(call_id, str) or not isinstance(function, dict):
                return None
            name = function.get("name")
            raw_arguments = function.get("arguments")
            if not isinstance(name, str) or not isinstance(raw_arguments, str):
                return None
            raw_extra = raw.get("extra_content")
            extra = dict(raw_extra) if isinstance(raw_extra, dict) else {}
            calls.append(ToolCall(call_id, name, _parse_arguments(raw_arguments), extra))
    input_tokens = estimated_tokens("x" * prompt_chars)
    output_tokens = estimated_tokens(content)
    usage = document.get("usage")
    if isinstance(usage, dict):
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        if isinstance(prompt, int) and isinstance(completion, int):
            input_tokens, output_tokens = prompt, completion
    return content, tuple(calls), input_tokens, output_tokens


def _parse_arguments(raw: str) -> dict[str, object]:
    """The tool arguments as a mapping; malformed JSON becomes a sentinel key so the
    domain guard rejects the call instead of the endpoint failing the whole turn."""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {"__invalid_json__": raw[:200]}
    if not isinstance(parsed, dict):
        return {"__invalid_json__": raw[:200]}
    return parsed


def _parse_embeddings(response: httpx.Response, chars: int) -> tuple[list[list[float]], int] | None:
    """``(vectors, input_tokens)`` from a 2xx embeddings body, or ``None`` when the body
    is not the shape we asked for (worth one more attempt)."""
    try:
        document = json.loads(response.text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    data = document.get("data")
    if not isinstance(data, list) or not data:
        return None
    pairs: list[tuple[int, list[float]]] = []
    for position, item in enumerate(data):
        if not isinstance(item, dict):
            return None
        index = item.get("index")
        if index is None:
            index = position  # some OpenAI-compatible endpoints omit the index field
        embedding = item.get("embedding")
        if isinstance(index, bool) or not isinstance(index, int):
            return None
        if not isinstance(embedding, list) or not all(
            isinstance(value, int | float) and not isinstance(value, bool) for value in embedding
        ):
            return None
        pairs.append((index, [float(value) for value in embedding]))
    pairs.sort(key=lambda pair: pair[0])
    if [index for index, _ in pairs] != list(range(len(pairs))):
        return None
    input_tokens = estimated_tokens("x" * chars)
    usage = document.get("usage")
    if isinstance(usage, dict):
        prompt = usage.get("prompt_tokens")
        if isinstance(prompt, int) and not isinstance(prompt, bool):
            input_tokens = prompt
    return [tuple(vector) for _, vector in pairs], input_tokens


def _parse_success(response: httpx.Response, prompt_chars: int) -> tuple[str, int, int] | None:
    """``(text, input_tokens, output_tokens)`` from a 2xx body, or ``None`` when the body
    is not the JSON shape we asked for (worth one more attempt)."""
    try:
        document = json.loads(response.text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    choices = document.get("choices")
    usage = document.get("usage")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if not isinstance(content, str):
        return None
    input_tokens = estimated_tokens("x" * prompt_chars)
    output_tokens = estimated_tokens(content)
    if isinstance(usage, dict):
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        if isinstance(prompt, int) and isinstance(completion, int):
            input_tokens, output_tokens = prompt, completion
    return content, input_tokens, output_tokens

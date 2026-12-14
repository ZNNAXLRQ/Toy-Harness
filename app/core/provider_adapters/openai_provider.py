"""OpenAI-compatible chat-completions adapter.

This module only translates between the harness port and the SDK shape:

* ``CompletionRequest.prefix`` stays first, byte-for-byte, followed by
  ``messages`` (prefix-cache contract);
* tool definitions are forwarded unchanged, using the OpenAI function format;
* responses become :class:`ModelResponse` with finish reason, tool calls,
  reasoning content and normalized usage counters;
* SDK failures become :class:`ProviderError` so no vendor exception escapes.

No retries, streaming, environment lookup or configuration parsing live here.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from app.common.api.llm_provider import (
    CompletionRequest,
    ModelResponse,
    ModelToolCall,
)
from app.common.exception import ProviderError
from app.core.provider_adapters.response import AdapterModelResponse
from app.core.provider_adapters.usage import read_usage

DEFAULT_MODEL = "gpt-4o-mini"
"""Fallback model; ``llm.providers.<name>.model`` overrides it."""

DEFAULT_BASE_URL = "https://api.openai.com/v1"

# OpenAI's legacy function-call finish reason has the same meaning as tool_calls.
FINISH_REASON_MAP: dict[str, str] = {"function_call": "tool_calls"}


def _read(source: Any, name: str, default: Any = None) -> Any:
    if source is None:
        return default
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)


def normalize_finish_reason(value: Any) -> str | None:
    """Normalize legacy OpenAI-compatible finish reasons without guessing."""

    if value is None:
        return None
    return FINISH_REASON_MAP.get(str(value), str(value))


def _legacy_call_id(completion_id: Any, position: int, nonce: str) -> str:
    """Build a per-completion identifier for an id-less legacy function call.

    The run loop rejects duplicate, empty or reused IDs, so a constant
    ``"function_call"`` would make the second legacy call in one turn fail.
    The completion id (when the vendor sends one) plus a per-completion nonce
    and the call position keeps the value stable for the parsed response while
    staying unique across completions, even if a mock or gateway reuses ids.
    """

    base = str(completion_id or "").strip()
    prefix = f"{base}:{nonce}" if base else nonce
    return f"{prefix}:function_call:{position}"


def _tool_calls(
    message: Any,
    *,
    completion_id: Any = None,
    nonce: str | None = None,
) -> list[ModelToolCall]:
    calls: list[ModelToolCall] = []
    for call in _read(message, "tool_calls", None) or []:
        function = _read(call, "function")
        calls.append(
            ModelToolCall(
                id=str(_read(call, "id", "") or ""),
                name=str(_read(function, "name", "") or ""),
                arguments=str(_read(function, "arguments", "") or ""),
            )
        )

    # Older endpoints expose a single ``function_call`` instead of tool_calls.
    legacy = _read(message, "function_call")
    if not calls and legacy is not None:
        explicit_id = str(_read(legacy, "id", "") or "")
        calls.append(
            ModelToolCall(
                id=explicit_id
                or _legacy_call_id(
                    completion_id, 0, nonce if nonce is not None else uuid.uuid4().hex
                ),
                name=str(_read(legacy, "name", "") or ""),
                arguments=str(_read(legacy, "arguments", "") or ""),
            )
        )
    return calls


class OpenAIChatProvider:
    """Chat Completions shaped adapter shared by OpenAI and DeepSeek."""

    provider_name = "openai"

    def __init__(self, client: Any, *, model: str = DEFAULT_MODEL) -> None:
        self.client = client
        self.model = model

    async def complete(self, request: CompletionRequest) -> ModelResponse:
        messages: list[dict[str, Any]] = [dict(message) for message in request.prefix]
        messages.extend(dict(message) for message in request.messages)
        arguments: dict[str, Any] = {"model": self.model, "messages": messages}
        tools = [dict(tool) for tool in request.tools]
        if tools:
            arguments.update(tools=tools, tool_choice="auto")

        try:
            response = await self.client.chat.completions.create(**arguments)
        except Exception as error:  # vendor SDK errors are translated here
            raise ProviderError(
                f"{self.provider_name} request failed: {type(error).__name__}",
                detail={"provider": self.provider_name, "model": self.model},
            ) from error

        choices = getattr(response, "choices", None)
        if not choices:
            raise ProviderError(
                f"{self.provider_name} returned no choices",
                detail={"provider": self.provider_name, "model": self.model},
            )

        choice = choices[0]
        message = getattr(choice, "message", None)
        usage = getattr(response, "usage", None)
        response_id = getattr(response, "id", None)
        counters = read_usage(usage)
        calls = _tool_calls(
            message, completion_id=response_id, nonce=uuid.uuid4().hex
        )
        return AdapterModelResponse(
            content=getattr(message, "content", None),
            tool_calls=calls,
            finish_reason=normalize_finish_reason(
                getattr(choice, "finish_reason", None)
            ),
            tokens=counters.get("total_tokens") or 0,
            reasoning_content=getattr(message, "reasoning_content", None),
            usage=counters,
            request_id=response_id,
            provider=self.provider_name,
            model=getattr(response, "model", None) or self.model,
        )

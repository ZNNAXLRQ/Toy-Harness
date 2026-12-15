"""Claude (Anthropic Messages API) adapter.

Differences from the OpenAI-compatible shape are absorbed here:

* ``system`` is a top-level parameter, not a message;
* tool schemas use ``input_schema``;
* tool results are ``tool_result`` blocks inside user messages and may be
  merged into one message;
* tool calls are ``tool_use`` blocks whose ``input`` object is serialized back
  to the JSON text expected by the harness port;
* Anthropic ``stop_reason`` values are normalized to the finish reasons the
  engine already understands (``length`` / ``content_filter`` / ``tool_calls``).
"""

from __future__ import annotations

import json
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

DEFAULT_MODEL = "claude-sonnet-4-5"
"""Fallback model; ``llm.providers.<name>.model`` overrides it."""

DEFAULT_MAX_TOKENS = 4096
"""Anthropic requires an explicit ``max_tokens``; this is the safe default."""

STOP_REASON_MAP: dict[str, str] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    # Align with the OpenAI-compatible values the engine treats as incomplete
    # responses.  ``max_tokens`` may carry a truncated tool_use block, so the
    # engine must not execute it as a normal call.
    "max_tokens": "length",
    "refusal": "content_filter",
}
"""Anthropic ``stop_reason`` -> cross-provider ``finish_reason``."""


def _read(source: Any, name: str, default: Any = None) -> Any:
    if source is None:
        return default
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)


def _parse_arguments(arguments: Any) -> dict[str, Any]:
    """Anthropic returns objects; the port stores the original JSON text."""

    if isinstance(arguments, Mapping):
        return dict(arguments)
    if not isinstance(arguments, str):
        return {} if arguments is None else {"_value": arguments}
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return {"_raw": arguments}
    return parsed if isinstance(parsed, dict) else {"_value": parsed}


def _tool_result_blocks(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI ``role=tool`` message -> Anthropic ``tool_result`` block."""

    return [
        {
            "type": "tool_result",
            "tool_use_id": message.get("tool_call_id") or "",
            "content": message.get("content") or "",
        }
        for message in messages
    ]


def to_anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Translate OpenAI-shaped history into Anthropic messages.

    Consecutive ``role=tool`` messages become multiple ``tool_result`` blocks in
    one user message, and consecutive same-role messages are merged because
    Anthropic expects alternating turns.
    """

    result: list[dict[str, Any]] = []
    pending_tool_results: list[dict[str, Any]] = []

    def flush_tool_results() -> None:
        nonlocal pending_tool_results
        if pending_tool_results:
            result.append({"role": "user", "content": pending_tool_results})
            pending_tool_results = []

    for message in messages:
        role = message.get("role")
        if role == "tool":
            pending_tool_results.extend(_tool_result_blocks([message]))
            continue
        flush_tool_results()
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            if message.get("content"):
                blocks.append({"type": "text", "text": message["content"]})
            for call in message.get("tool_calls") or []:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["function"]["name"],
                        "input": _parse_arguments(
                            call["function"].get("arguments", "{}")
                        ),
                    }
                )
            if blocks:
                result.append({"role": "assistant", "content": blocks})
            continue
        text = message.get("content") or ""
        if role == "summary":
            text = f"[历史摘要] {text}"
        result.append({"role": "user", "content": [{"type": "text", "text": text}]})
    flush_tool_results()

    merged: list[dict[str, Any]] = []
    for message in result:
        if merged and merged[-1]["role"] == message["role"]:
            merged[-1]["content"].extend(message["content"])
        else:
            merged.append({"role": message["role"], "content": list(message["content"])})
    return merged


def to_anthropic_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert OpenAI function schemas to Anthropic tool schemas."""

    converted = []
    for tool in tools:
        spec = tool.get("function", tool)
        converted.append(
            {
                "name": spec["name"],
                "description": spec.get("description", ""),
                "input_schema": spec.get("parameters")
                or {"type": "object", "properties": {}},
            }
        )
    return converted



class ClaudeProvider:
    provider_name = "claude"

    def __init__(
        self,
        client: Any,
        *,
        model: str = DEFAULT_MODEL,
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ) -> None:
        self.client = client
        self.model = model
        self.max_tokens = max_tokens

    async def complete(self, request: CompletionRequest) -> ModelResponse:
        system_parts: list[str] = []
        leading: list[dict[str, Any]] = []
        for message in request.prefix:
            if message.get("role") == "system":
                system_parts.append(str(message.get("content") or ""))
            else:
                leading.append(dict(message))
        messages = to_anthropic_messages(
            leading + [dict(message) for message in request.messages]
        )

        arguments: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": messages,
        }
        system = "\n\n".join(part for part in system_parts if part)
        if system:
            arguments["system"] = system
        tools = to_anthropic_tools([dict(tool) for tool in request.tools])
        if tools:
            arguments["tools"] = tools

        try:
            response = await self.client.messages.create(**arguments)
        except Exception as error:  # vendor SDK errors are translated here
            raise ProviderError(
                f"claude request failed: {type(error).__name__}",
                detail={"provider": self.provider_name, "model": self.model},
            ) from error

        blocks = getattr(response, "content", None) or []
        text = "".join(
            str(_read(block, "text", "") or "")
            for block in blocks
            if _read(block, "type") == "text"
        )
        tool_calls = [
            ModelToolCall(
                id=str(_read(block, "id", "") or ""),
                name=str(_read(block, "name", "") or ""),
                arguments=json.dumps(
                    _read(block, "input", {}) or {}, ensure_ascii=False
                ),
            )
            for block in blocks
            if _read(block, "type") == "tool_use"
        ]
        usage = getattr(response, "usage", None)
        counters = read_usage(usage, claude=True)

        # Truncation/refusal wins over tool_use: a truncated response may carry
        # a partial tool_use block that must not be executed as a normal call.
        raw_stop = getattr(response, "stop_reason", None) or ""
        if raw_stop in {"max_tokens", "refusal"}:
            finish_reason = STOP_REASON_MAP[raw_stop]
        elif tool_calls:
            finish_reason = "tool_calls"
        else:
            finish_reason = STOP_REASON_MAP.get(raw_stop, raw_stop or None)

        return AdapterModelResponse(
            content=text or None,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            tokens=counters.get("total_tokens") or 0,
            usage=counters,
            request_id=getattr(response, "id", None),
            provider=self.provider_name,
            model=getattr(response, "model", None) or self.model,
        )

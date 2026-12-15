"""Offline tests for the independent provider adapters.

Every adapter test uses a real vendor SDK object wired to an ``httpx2`` mock
transport, so request serialization and response parsing are exercised without
opening a socket.  No Web entry point is imported or modified.
"""

from __future__ import annotations

import inspect
import json
from contextlib import asynccontextmanager

import httpx2
import pytest
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

from app.common.api.llm_provider import CompletionRequest, ModelResponse, ModelToolCall
from app.common.exception import ConfigError, ProviderError
from app.core.config.settings import ResolvedProvider
from app.core.provider_adapters import (
    AdapterModelResponse,
    ClaudeProvider,
    DeepSeekProvider,
    FakeProvider,
    OpenAIChatProvider,
    build_provider,
    create_provider,
    read_claude_usage,
    read_openai_usage,
    read_usage,
)
from app.core.provider_adapters.claude_provider import (
    STOP_REASON_MAP,
    to_anthropic_messages,
    to_anthropic_tools,
)
from app.core.provider_adapters.openai_provider import normalize_finish_reason


def _json(request: httpx2.Request) -> dict:
    return json.loads(request.content)


@asynccontextmanager
async def openai_transport(handler):
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
        yield AsyncOpenAI(
            api_key="sk-offline",
            base_url="https://offline.invalid/v1",
            http_client=http,
            max_retries=0,
        )


@asynccontextmanager
async def anthropic_transport(handler):
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
        yield AsyncAnthropic(
            api_key="sk-offline",
            base_url="https://offline.invalid",
            http_client=http,
            max_retries=0,
        )


def chat_payload(
    *,
    model="gpt-test",
    content=None,
    tool_calls=(),
    finish_reason="stop",
    reasoning_content=None,
    usage=None,
):
    message = {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
            for call_id, name, arguments in tool_calls
        ],
    }
    if reasoning_content is not None:
        message["reasoning_content"] = reasoning_content
    return {
        "id": "resp-test",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage,
    }


def message_payload(
    *,
    model="claude-test",
    blocks=(),
    stop_reason="end_turn",
    usage=None,
):
    return {
        "id": "msg-test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": list(blocks),
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage,
    }


async def test_openai_adapter_maps_request_tools_finish_and_cached_usage():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = _json(request)
        return httpx2.Response(
            200,
            json=chat_payload(
                model="gpt-test-2026",
                content="I will read it",
                tool_calls=[("call-1", "read_file", '{"file_path":"x"}')],
                finish_reason="tool_calls",
                reasoning_content="because",
                usage={
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "total_tokens": 120,
                    "prompt_tokens_details": {
                        "cached_tokens": 64,
                        "cache_write_tokens": 8,
                    },
                    "completion_tokens_details": {"reasoning_tokens": 5},
                },
            ),
        )

    async with openai_transport(handler) as client:
        provider = OpenAIChatProvider(client, model="gpt-test")
        result = await provider.complete(
            CompletionRequest(
                prefix=[{"role": "system", "content": "rules"}],
                messages=[{"role": "user", "content": "read x"}],
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "description": "read a file",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
            )
        )

    assert seen["url"] == "https://offline.invalid/v1/chat/completions"
    body = seen["body"]
    assert body["model"] == "gpt-test"
    assert body["messages"] == [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "read x"},
    ]
    assert body["tools"][0]["function"]["name"] == "read_file"
    assert body["tool_choice"] == "auto"

    assert isinstance(result, ModelResponse)
    assert isinstance(result, AdapterModelResponse)
    assert result.provider == "openai"
    assert result.model == "gpt-test-2026"
    assert result.request_id == "resp-test"
    assert result.content == "I will read it"
    assert result.reasoning_content == "because"
    assert result.finish_reason == "tool_calls"
    assert result.tool_calls == [
        ModelToolCall(id="call-1", name="read_file", arguments='{"file_path":"x"}')
    ]
    # Usage is additive: the adapter result still compares as the base contract.
    assert result == ModelResponse(
        content="I will read it",
        tool_calls=[ModelToolCall("call-1", "read_file", '{"file_path":"x"}')],
        finish_reason="tool_calls",
        tokens=120,
        reasoning_content="because",
    )
    assert result.tokens == 120
    assert result.usage == {
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": 120,
        "cached_input_tokens": 64,
        "cache_write_tokens": 8,
        "cache_miss_tokens": None,
        "reasoning_tokens": 5,
    }
    assert (result.input_tokens, result.output_tokens) == (100, 20)
    assert (result.cached_input_tokens, result.cache_write_tokens) == (64, 8)


async def test_openai_adapter_omits_empty_tools_and_preserves_plain_stop():
    seen = {}

    def handler(request):
        seen["body"] = _json(request)
        return httpx2.Response(200, json=chat_payload(content="ok"))

    async with openai_transport(handler) as client:
        result = await OpenAIChatProvider(client, model="gpt-test").complete(
            CompletionRequest(prefix=[], messages=[{"role": "user", "content": "hi"}])
        )

    assert "tools" not in seen["body"]
    assert "tool_choice" not in seen["body"]
    assert result.finish_reason == "stop"
    assert result.tool_calls == []
    assert result.tokens == 0



def legacy_chat_payload(
    *,
    model="gpt-test",
    name="read_file",
    arguments='{"file_path":"x"}',
    response_id="resp-legacy",
    call_id=None,
):
    """SDK-shaped legacy completion: ``message.function_call`` without tools."""

    function_call = {"name": name, "arguments": arguments}
    if call_id is not None:
        function_call["id"] = call_id
    return {
        "id": response_id,
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "function_call": function_call,
                },
                "finish_reason": "function_call",
            }
        ],
        "usage": None,
    }


@pytest.mark.parametrize("call_id", [None, "legacy-explicit"])
async def test_openai_legacy_function_call_response_is_rejected_before_dispatch(call_id):
    """A legacy-only response cannot be answered, so the adapter fails closed.

    This adapter always sends ``tools`` and can only replay ``tool_calls`` with
    ``role=tool`` results.  The legacy shape needs ``functions``,
    ``assistant.function_call`` and ``role=function``/``name`` on the follow-up,
    which it never sends, so dispatching the call would strand the run loop.
    The failure must happen before a ``ModelResponse`` exists and after exactly
    one request - with or without a vendor-supplied ``id``.
    """

    requests = []

    def handler(request):
        requests.append(_json(request))
        return httpx2.Response(200, json=legacy_chat_payload(call_id=call_id))

    request = CompletionRequest(
        prefix=[],
        messages=[{"role": "user", "content": "read x"}],
        tools=[{"type": "function", "function": {"name": "read_file", "parameters": {}}}],
    )

    async with openai_transport(handler) as client:
        provider = OpenAIChatProvider(client, model="gpt-test")
        with pytest.raises(ProviderError) as caught:
            await provider.complete(request)

    error = caught.value
    assert error.code == "provider_error"
    assert error.http_status == 502
    assert error.detail == {"provider": "openai", "model": "gpt-test"}
    assert "openai" in str(error)
    assert "function_call" in str(error)
    assert "tool_calls" in str(error)
    # No retry, no fallback request, and nothing dispatchable on the error.
    assert len(requests) == 1
    assert getattr(error, "tool_calls", None) is None


async def test_deepseek_legacy_function_call_response_is_also_rejected():
    """DeepSeek shares the parser, so it must reject the legacy shape too."""

    requests = []

    def handler(request):
        requests.append(_json(request))
        return httpx2.Response(200, json=legacy_chat_payload())

    async with openai_transport(handler) as client:
        provider = DeepSeekProvider(client, model="deepseek-chat")
        with pytest.raises(ProviderError) as caught:
            await provider.complete(
                CompletionRequest([], [{"role": "user", "content": "read x"}])
            )

    assert caught.value.detail == {"provider": "deepseek", "model": "deepseek-chat"}
    assert "deepseek" in str(caught.value)
    assert len(requests) == 1


async def test_openai_standard_tool_calls_keep_vendor_ids_unchanged():
    """Modern tool_calls keep vendor IDs all the way through the tool round trip."""

    requests = []
    payloads = [
        chat_payload(
            content=None,
            tool_calls=[("call-std", "read_file", '{"file_path":"x"}')],
            finish_reason="tool_calls",
        ),
        chat_payload(content="done"),
    ]

    def handler(request):
        requests.append(_json(request))
        return httpx2.Response(200, json=payloads.pop(0))

    async with openai_transport(handler) as client:
        provider = OpenAIChatProvider(client)
        result = await provider.complete(
            CompletionRequest([], [{"role": "user", "content": "read x"}])
        )
        call = result.tool_calls[0]
        follow_up = await provider.complete(
            CompletionRequest(
                prefix=[],
                messages=[
                    {"role": "user", "content": "read x"},
                    result.to_message(),
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": "file content",
                    },
                ],
            )
        )

    assert result.tool_calls == [
        ModelToolCall(id="call-std", name="read_file", arguments='{"file_path":"x"}')
    ]
    assert result.finish_reason == "tool_calls"
    assert follow_up.content == "done"
    assert follow_up.finish_reason == "stop"
    # The wire history still pairs the assistant call with its tool result, so
    # the dispatchable ID was neither replaced nor shifted by the adapter.
    sent = requests[1]["messages"]
    assert sent[1]["tool_calls"][0]["id"] == "call-std"
    assert sent[1]["tool_calls"][0]["function"] == {
        "name": "read_file",
        "arguments": '{"file_path":"x"}',
    }
    assert sent[2] == {
        "role": "tool",
        "tool_call_id": "call-std",
        "content": "file content",
    }


async def test_deepseek_adapter_maps_reasoning_tools_and_cache_usage():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = _json(request)
        return httpx2.Response(
            200,
            json=chat_payload(
                model="deepseek-chat",
                content=None,
                tool_calls=[("call-deep", "list_files", '{"path":"."}')],
                finish_reason="tool_calls",
                reasoning_content="deepseek reasoning",
                usage={
                    "prompt_tokens": 30,
                    "completion_tokens": 7,
                    "total_tokens": 37,
                    "prompt_cache_hit_tokens": 20,
                    "prompt_cache_miss_tokens": 10,
                    "completion_tokens_details": {"reasoning_tokens": 3},
                },
            ),
        )

    async with openai_transport(handler) as client:
        provider = DeepSeekProvider(client, model="deepseek-chat")
        result = await provider.complete(
            CompletionRequest(
                prefix=[{"role": "system", "content": "rules"}],
                messages=[{"role": "user", "content": "list"}],
                tools=[
                    {
                        "type": "function",
                        "function": {"name": "list_files", "parameters": {}},
                    }
                ],
            )
        )

    assert provider.provider_name == "deepseek"
    assert provider.model == "deepseek-chat"
    assert seen["url"] == "https://offline.invalid/v1/chat/completions"
    assert seen["body"]["tool_choice"] == "auto"
    assert result.provider == "deepseek"
    assert result.model == "deepseek-chat"
    assert result.reasoning_content == "deepseek reasoning"
    assert result.finish_reason == "tool_calls"
    assert result.tool_calls == [
        ModelToolCall(id="call-deep", name="list_files", arguments='{"path":"."}')
    ]
    assert result.tokens == 37
    assert result.usage == {
        "input_tokens": 30,
        "output_tokens": 7,
        "total_tokens": 37,
        "cached_input_tokens": 20,
        "cache_write_tokens": None,
        "cache_miss_tokens": 10,
        "reasoning_tokens": 3,
    }



async def test_claude_adapter_maps_system_tools_tool_use_and_cache_usage():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = _json(request)
        return httpx2.Response(
            200,
            json=message_payload(
                model="claude-test-2026",
                blocks=[
                    {"type": "text", "text": "let me read"},
                    {
                        "type": "tool_use",
                        "id": "toolu-1",
                        "name": "read_file",
                        "input": {"file_path": "x"},
                    },
                ],
                stop_reason="tool_use",
                usage={
                    "input_tokens": 100,
                    "cache_creation_input_tokens": 20,
                    "cache_read_input_tokens": 30,
                    "output_tokens": 15,
                },
            ),
        )

    async with anthropic_transport(handler) as client:
        provider = ClaudeProvider(client, model="claude-test", max_tokens=2048)
        result = await provider.complete(
            CompletionRequest(
                prefix=[
                    {"role": "system", "content": "rules"},
                    {"role": "system", "content": "more rules"},
                ],
                messages=[{"role": "user", "content": "read x"}],
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "description": "read a file",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
            )
        )

    assert seen["url"] == "https://offline.invalid/v1/messages"
    body = seen["body"]
    assert body["model"] == "claude-test"
    assert body["max_tokens"] == 2048
    assert body["system"] == "rules\n\nmore rules"
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "read x"}]}
    ]
    assert body["tools"] == [
        {
            "name": "read_file",
            "description": "read a file",
            "input_schema": {"type": "object", "properties": {}},
        }
    ]

    assert isinstance(result, AdapterModelResponse)
    assert result.provider == "claude"
    assert result.model == "claude-test-2026"
    assert result.request_id == "msg-test"
    assert result.content == "let me read"
    assert result.finish_reason == "tool_calls"
    assert result.tool_calls == [
        ModelToolCall(
            id="toolu-1",
            name="read_file",
            arguments=json.dumps({"file_path": "x"}),
        )
    ]
    assert result.tokens == 165
    assert result.usage == {
        "input_tokens": 150,
        "output_tokens": 15,
        "total_tokens": 165,
        "cached_input_tokens": 30,
        "cache_write_tokens": 20,
        "cache_miss_tokens": None,
        "reasoning_tokens": None,
    }



def test_anthropic_messages_convert_tool_calls_and_results():
    converted = to_anthropic_messages(
        [
            {"role": "user", "content": "read it"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "t1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"file_path": "x"}',
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "t1", "content": "content"},
            {"role": "tool", "tool_call_id": "t2", "content": "more"},
            {"role": "assistant", "content": "done"},
        ]
    )

    assert converted[0] == {
        "role": "user",
        "content": [{"type": "text", "text": "read it"}],
    }
    assert converted[1] == {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "t1",
                "name": "read_file",
                "input": {"file_path": "x"},
            }
        ],
    }
    # Two tool results must be merged into one user message.
    assert converted[2]["role"] == "user"
    assert [block["type"] for block in converted[2]["content"]] == [
        "tool_result",
        "tool_result",
    ]
    assert converted[2]["content"][0]["tool_use_id"] == "t1"
    assert converted[3] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "done"}],
    }


def test_anthropic_tools_convert_function_schema():
    assert to_anthropic_tools(
        [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "read a file",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                },
            }
        ]
    ) == [
        {
            "name": "read_file",
            "description": "read a file",
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        }
    ]



@pytest.mark.parametrize(
    ("raw", "expected", "with_tool"),
    [
        ("end_turn", "stop", False),
        ("stop_sequence", "stop", False),
        ("tool_use", "tool_calls", True),
        ("max_tokens", "length", True),
        ("refusal", "content_filter", False),
    ],
)
async def test_claude_adapter_normalizes_every_finish_reason(
    raw, expected, with_tool
):
    blocks = (
        [{"type": "tool_use", "id": "t1", "name": "read_file", "input": {}}]
        if with_tool
        else [{"type": "text", "text": "partial"}]
    )

    def handler(request):
        return httpx2.Response(
            200, json=message_payload(blocks=blocks, stop_reason=raw)
        )

    async with anthropic_transport(handler) as client:
        result = await ClaudeProvider(client, model="claude-test").complete(
            CompletionRequest(prefix=[], messages=[])
        )

    assert result.finish_reason == expected
    assert STOP_REASON_MAP[raw] == expected


def test_openai_finish_reason_normalization():
    assert normalize_finish_reason("function_call") == "tool_calls"
    assert normalize_finish_reason("tool_calls") == "tool_calls"
    assert normalize_finish_reason("length") == "length"
    assert normalize_finish_reason("content_filter") == "content_filter"
    assert normalize_finish_reason("stop") == "stop"
    assert normalize_finish_reason(None) is None


@pytest.mark.parametrize("adapter", ["openai", "deepseek", "claude"])
async def test_each_adapter_translates_transport_failure_to_provider_error(adapter):
    def handler(request):
        return httpx2.Response(
            500,
            json={
                "type": "error",
                "error": {"type": "api_error", "message": "offline boom"},
            },
        )

    request = CompletionRequest(prefix=[], messages=[{"role": "user", "content": "x"}])
    if adapter == "claude":
        async with anthropic_transport(handler) as client:
            provider = ClaudeProvider(client, model="claude-test")
            with pytest.raises(ProviderError) as caught:
                await provider.complete(request)
    else:
        async with openai_transport(handler) as client:
            provider = (
                OpenAIChatProvider(client)
                if adapter == "openai"
                else DeepSeekProvider(client)
            )
            with pytest.raises(ProviderError) as caught:
                await provider.complete(request)

    assert caught.value.code == "provider_error"
    assert caught.value.http_status == 502
    assert caught.value.detail == {"provider": adapter, "model": provider.model}
    assert type(caught.value.__cause__).__name__ != "ProviderError"


async def test_openai_adapter_rejects_empty_choices_as_failure_terminal():
    def handler(request):
        return httpx2.Response(
            200,
            json={
                "id": "empty",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-test",
                "choices": [],
                "usage": None,
            },
        )

    async with openai_transport(handler) as client:
        with pytest.raises(ProviderError, match="returned no choices"):
            await OpenAIChatProvider(client).complete(CompletionRequest([], []))


async def test_claude_adapter_omits_empty_tools_and_system():
    seen = {}

    def handler(request):
        seen["body"] = _json(request)
        return httpx2.Response(
            200,
            json=message_payload(blocks=[{"type": "text", "text": "ok"}]),
        )

    async with anthropic_transport(handler) as client:
        result = await ClaudeProvider(client, model="claude-test").complete(
            CompletionRequest([], [])
        )

    assert "tools" not in seen["body"]
    assert "system" not in seen["body"]
    assert result.content == "ok"
    assert result.tokens == 0



def test_usage_parser_handles_missing_and_partial_counters():
    assert read_usage(None) == {}
    assert read_openai_usage(None) == {}
    assert read_claude_usage(None) == {}

    fallback = read_openai_usage(
        {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": None}
    )
    assert fallback["total_tokens"] == 10
    assert fallback["cached_input_tokens"] is None

    details = read_openai_usage(
        {
            "prompt_tokens": 4,
            "completion_tokens": 6,
            "total_tokens": 10,
            "prompt_tokens_details": {"cached_tokens": 3},
            "completion_tokens_details": {"reasoning_tokens": 2},
        }
    )
    assert details["cached_input_tokens"] == 3
    assert details["reasoning_tokens"] == 2

    deepseek = read_usage(
        {
            "prompt_tokens": 9,
            "completion_tokens": 1,
            "total_tokens": 10,
            "prompt_cache_hit_tokens": 5,
            "prompt_cache_miss_tokens": 4,
        }
    )
    assert deepseek["cached_input_tokens"] == 5
    assert deepseek["cache_miss_tokens"] == 4

    claude = read_usage(
        {
            "input_tokens": 10,
            "cache_read_input_tokens": 2,
            "cache_creation_input_tokens": 3,
            "output_tokens": 5,
        },
        claude=True,
    )
    assert claude["input_tokens"] == 15
    assert claude["total_tokens"] == 20
    assert claude["cached_input_tokens"] == 2
    assert claude["cache_write_tokens"] == 3


def _resolved(adapter: str, *, model=None, base_url=None) -> ResolvedProvider:
    return ResolvedProvider(
        name="test",
        adapter=adapter,
        api_key="sk-test",
        base_url=base_url,
        model=model,
        timeout_seconds=30,
        max_retries=1,
    )


def test_factory_builds_all_three_adapters_with_defaults_and_overrides():
    captured = []

    def factory(adapter, resolved):
        captured.append((adapter, resolved))
        return object()

    providers = {
        adapter: build_provider(_resolved(adapter), client_factory=factory)
        for adapter in ("openai", "deepseek", "claude")
    }

    assert isinstance(providers["openai"], OpenAIChatProvider)
    assert isinstance(providers["deepseek"], DeepSeekProvider)
    assert isinstance(providers["claude"], ClaudeProvider)
    assert [item[0] for item in captured] == ["openai", "deepseek", "claude"]
    for provider in providers.values():
        assert isinstance(provider.provider_name, str)
        assert inspect.iscoroutinefunction(provider.complete)
    assert providers["openai"].model == "gpt-4o-mini"
    assert providers["deepseek"].model == "deepseek-flash"
    assert providers["claude"].model == "claude-sonnet-4-5"

    custom = build_provider(
        _resolved("deepseek", model="deepseek-reasoner"), client_factory=factory
    )
    assert custom.model == "deepseek-reasoner"


def test_factory_rejects_unknown_adapter_before_building_a_client():
    calls = []

    def factory(adapter, resolved):
        calls.append(adapter)
        return object()

    with pytest.raises(ConfigError) as caught:
        build_provider(_resolved("bogus", model="anything"), client_factory=factory)

    assert caught.value.code == "config_error"
    assert calls == []


def test_create_provider_resolves_settings_lazily():
    class Settings:
        def __init__(self):
            self.resolved = 0

        def resolve_provider(self):
            self.resolved += 1
            return _resolved("claude", model="claude-custom")

    settings = Settings()
    provider = create_provider(
        settings, client_factory=lambda adapter, resolved: object()
    )

    assert isinstance(provider, ClaudeProvider)
    assert provider.model == "claude-custom"
    assert settings.resolved == 1



def test_default_client_factory_uses_resolved_endpoint_timeout_and_retries(monkeypatch):
    calls = []

    class Client:
        def __init__(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr("openai.AsyncOpenAI", Client)
    monkeypatch.setattr("anthropic.AsyncAnthropic", Client)

    build_provider(_resolved("openai"))
    build_provider(_resolved("deepseek", base_url="https://gateway.invalid/v1"))
    build_provider(_resolved("claude"))
    build_provider(_resolved("claude", base_url="https://claude.invalid"))

    assert calls[0] == {
        "api_key": "sk-test",
        "base_url": "https://api.openai.com/v1",
        "timeout": 30,
        "max_retries": 1,
    }
    assert calls[1]["base_url"] == "https://gateway.invalid/v1"
    assert calls[2] == {
        "api_key": "sk-test",
        "timeout": 30,
        "max_retries": 1,
    }
    assert calls[3]["base_url"] == "https://claude.invalid"


async def test_fake_provider_offline_contract_records_and_scripts_calls():
    response = AdapterModelResponse(content="offline", tokens=2)
    provider = FakeProvider([response, ProviderError("scripted failure")])
    request = CompletionRequest(
        prefix=[{"role": "system", "content": "rules"}],
        messages=[{"role": "user", "content": "hello"}],
        tools=[],
    )

    first = await provider.complete(request)
    assert isinstance(first, ModelResponse)
    assert inspect.iscoroutinefunction(provider.complete)
    assert provider.provider_name == "fake"
    assert first.content == "offline"
    assert first is not response  # deep-copied so callers cannot mutate scripts
    assert provider.requests[0] == request

    with pytest.raises(ProviderError, match="scripted failure"):
        await provider.complete(request)

    with pytest.raises(RuntimeError, match="no more scripted responses"):
        await provider.complete(request)


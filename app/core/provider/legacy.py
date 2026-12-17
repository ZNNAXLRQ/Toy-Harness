"""Legacy OpenAI-compatible / scripted providers kept by the Web runtime.

The canonical async adapters live in :mod:`app.core.provider` (PR2 / main).
The Web runtime is synchronous and builds scripted/offline providers and a
``SyncProviderAdapter`` bridge; these compatibility pieces are kept here so
``from app.core.provider import FakeProvider, ...`` keeps working without the
old ``provider.py`` module (whose name is now owned by this package).
"""

import asyncio
import inspect
import os
from copy import deepcopy
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import urlsplit

from app.common.api.llm_provider import CompletionRequest
from app.common.model.runtime import ModelResponse, ToolCall

DEFAULT_MODEL = "deepseek-flash"


def normalize_base_url(value, *, append_default=True):
    value = value.strip().rstrip("/")
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("BASE_URL must be an absolute HTTP(S) URL")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("BASE_URL must not contain credentials, a query or a fragment")
    return value if parts.path or not append_default else value + "/v1"


def create_client(env_file=None, *, append_default=True):
    """Create the CLI client using the established process-environment contract.

    The CLI deliberately remains separate from the Web settings snapshot.  Its
    existing redaction path depends on the credential being present in the
    process environment, and ``load_dotenv`` preserves explicit environment
    variables while loading the project's fixed ``.env`` file.
    """
    from dotenv import load_dotenv
    from openai import OpenAI

    load_dotenv(env_file or Path(__file__).resolve().parents[3] / ".env", override=False)
    api_key, base_url = os.getenv("OPENAI_API_KEY"), os.getenv("BASE_URL")
    if not api_key or api_key == "replace-with-your-own-key" or not base_url:
        raise ValueError("Configure OPENAI_API_KEY and BASE_URL in the process environment or Project/.env")
    client = OpenAI(api_key=api_key, base_url=normalize_base_url(base_url, append_default=append_default), timeout=60.0, max_retries=0)
    return client


class OpenAIProvider:
    def __init__(self, client, model=DEFAULT_MODEL):
        self.client, self.model = client, model

    def complete(self, messages, tools):
        arguments = {"model": self.model, "messages": messages}
        if tools:
            arguments.update(tools=tools, tool_choice="auto")
        response = self.client.chat.completions.create(**arguments)
        if not response.choices:
            raise ValueError("Model returned no choices")
        choice = response.choices[0]
        message = choice.message
        return ModelResponse(
            content=message.content,
            tool_calls=[ToolCall(call.id, call.function.name, call.function.arguments)
                        for call in message.tool_calls or []],
            finish_reason=choice.finish_reason,
            tokens=getattr(getattr(response, "usage", None), "total_tokens", 0) or 0,
            reasoning_content=getattr(message, "reasoning_content", None),
        )


class FakeProvider:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def complete(self, messages, tools):
        self.requests.append({"messages": deepcopy(messages), "tools": deepcopy(tools)})
        try:
            return next(self.responses)
        except StopIteration as error:
            raise RuntimeError("FakeProvider has no more scripted responses") from error


_LOOP_LOCK = Lock()
_LOOP = None


def _adapter_loop():
    """One long-lived loop for every async adapter client in this process.

    The Web turn engine and its subagent scheduler are synchronous.  A fresh
    loop per call would leave the SDK's pooled async HTTP client bound to a
    closed loop, so all adapter coroutines (including ``close``) run on one
    background loop owned by this module.
    """

    global _LOOP
    with _LOOP_LOCK:
        if _LOOP is None or _LOOP.is_closed():
            loop = asyncio.new_event_loop()
            thread = Thread(target=loop.run_forever, name="provider-adapter-loop",
                            daemon=True)
            thread.start()
            _LOOP = loop
        return _LOOP


def run_adapter(coroutine):
    """Run an adapter coroutine from synchronous Web code."""

    return asyncio.run_coroutine_threadsafe(coroutine, _adapter_loop()).result()


def _legacy_response(response) -> ModelResponse:
    """Project the async adapter contract onto the synchronous Web contract."""

    legacy = ModelResponse(
        content=getattr(response, "content", None),
        tool_calls=[ToolCall(str(getattr(call, "id", "") or ""),
                             str(getattr(call, "name", "") or ""),
                             str(getattr(call, "arguments", "") or ""))
                    for call in (getattr(response, "tool_calls", None) or ())],
        finish_reason=getattr(response, "finish_reason", None),
        tokens=getattr(response, "tokens", 0) or 0,
        reasoning_content=getattr(response, "reasoning_content", None),
    )
    # Keep vendor metadata available to the usage recorder without adding it to
    # the historical message shape.  The dataclass accepts dynamic attributes.
    for name in ("usage", "request_id", "provider", "model"):
        if hasattr(response, name):
            setattr(legacy, name, getattr(response, name))
    return legacy


class SyncProviderAdapter:
    """Expose an async ``LLMProvider`` adapter to the synchronous Web loop.

    The parent turn, its approval resume and every delegated subagent each own
    one of these wrappers.  Configuration is never read here; the caller passes
    the already-resolved adapter instance.
    """

    def __init__(self, provider, *, model=None, adapter=None):
        self._provider = provider
        self.adapter = (adapter or getattr(provider, "provider_name", None)
                        or type(provider).__name__)
        self.provider = self.adapter
        self.provider_name = self.adapter
        self.model = model or getattr(provider, "model", None)
        self.client = provider

    def complete(self, messages, tools):
        history = [dict(message) for message in (messages or ())]
        prefix = []
        while history and history[0].get("role") == "system":
            prefix.append(history.pop(0))
        request = CompletionRequest(prefix=prefix, messages=history,
                                    tools=list(tools or ()))
        return _legacy_response(run_adapter(self._provider.complete(request)))

    def close(self):
        client = getattr(self._provider, "client", None)
        closer = getattr(client, "close", None)
        if callable(closer):
            result = closer()
            if inspect.isawaitable(result):
                run_adapter(result)
        self._provider = None
        self.client = None

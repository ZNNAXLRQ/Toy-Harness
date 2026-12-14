"""Assemble concrete provider adapters from resolved configuration.

Input is the configuration layer's ``ResolvedProvider`` (name, adapter, key,
endpoint, model, timeout, retries).  This module never reads environment
variables or parses placeholders; it only chooses an adapter and, when no
factory is injected, builds the matching SDK client.

Tests inject ``client_factory(adapter, resolved)`` so no network or vendor SDK
initialization is required.
"""

from __future__ import annotations

from typing import Any, Callable

from app.common.api.llm_provider import LLMProvider
from app.common.exception import ConfigError
from app.core.config.settings import ResolvedProvider
from app.core.provider_adapters.claude_provider import DEFAULT_MODEL as CLAUDE_MODEL
from app.core.provider_adapters.claude_provider import ClaudeProvider
from app.core.provider_adapters.deepseek_provider import (
    DEFAULT_BASE_URL as DEEPSEEK_BASE_URL,
)
from app.core.provider_adapters.deepseek_provider import DEFAULT_MODEL as DEEPSEEK_MODEL
from app.core.provider_adapters.deepseek_provider import DeepSeekProvider
from app.core.provider_adapters.openai_provider import DEFAULT_BASE_URL as OPENAI_BASE_URL
from app.core.provider_adapters.openai_provider import DEFAULT_MODEL as OPENAI_MODEL
from app.core.provider_adapters.openai_provider import OpenAIChatProvider

ADAPTERS = ("openai", "deepseek", "claude")

DEFAULT_BASE_URLS: dict[str, str] = {
    "openai": OPENAI_BASE_URL,
    "deepseek": DEEPSEEK_BASE_URL,
}

DEFAULT_MODELS: dict[str, str] = {
    "openai": OPENAI_MODEL,
    "deepseek": DEEPSEEK_MODEL,
    "claude": CLAUDE_MODEL,
}

ClientFactory = Callable[[str, ResolvedProvider], Any]


def _default_client_factory(adapter: str, resolved: ResolvedProvider) -> Any:
    """Build the real async SDK client for the selected adapter.

    Imports stay inside the function so unit tests and offline mode do not need
    to initialize a vendor SDK just to import this module.
    """

    if adapter in {"openai", "deepseek"}:
        from openai import AsyncOpenAI

        return AsyncOpenAI(
            api_key=resolved.api_key,
            base_url=resolved.base_url or DEFAULT_BASE_URLS[adapter],
            timeout=resolved.timeout_seconds,
            max_retries=resolved.max_retries,
        )
    if adapter == "claude":
        from anthropic import AsyncAnthropic

        options: dict[str, Any] = {
            "api_key": resolved.api_key,
            "timeout": resolved.timeout_seconds,
            "max_retries": resolved.max_retries,
        }
        if resolved.base_url:
            options["base_url"] = resolved.base_url
        return AsyncAnthropic(**options)
    raise ConfigError(f"unknown adapter: {adapter!r}", detail={"adapter": adapter})


def build_provider(
    resolved: ResolvedProvider, *, client_factory: ClientFactory | None = None
) -> LLMProvider:
    """Turn one resolved provider profile into an ``LLMProvider``."""

    adapter = getattr(resolved, "adapter", None)
    if adapter not in ADAPTERS:
        raise ConfigError(
            f"unknown adapter: {adapter!r}",
            detail={"adapter": adapter, "available": list(ADAPTERS)},
        )

    model = getattr(resolved, "model", None) or DEFAULT_MODELS[adapter]
    factory = client_factory or _default_client_factory
    client = factory(adapter, resolved)
    if adapter == "openai":
        return OpenAIChatProvider(client, model=model)
    if adapter == "deepseek":
        return DeepSeekProvider(client, model=model)
    return ClaudeProvider(client, model=model)


def create_provider(
    settings: Any, *, client_factory: ClientFactory | None = None
) -> LLMProvider:
    """Resolve settings lazily and build the active provider.

    Deliberately lazy: a Web process must be able to start and browse history
    before a key is configured, because the provider is only needed on the
    first real model call.
    """

    return build_provider(settings.resolve_provider(), client_factory=client_factory)

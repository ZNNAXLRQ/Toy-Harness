"""Independent model adapters for the harness ``LLMProvider`` port.

Only this package knows vendor SDK shapes.  Configuration is resolved before
entering it; callers use :func:`build_provider` / :func:`create_provider` and
receive an object satisfying ``app.common.api.llm_provider.LLMProvider``.
"""

from app.core.provider_adapters.claude_provider import ClaudeProvider
from app.core.provider_adapters.deepseek_provider import DeepSeekProvider
from app.core.provider_adapters.factory import (
    ADAPTERS,
    DEFAULT_BASE_URLS,
    DEFAULT_MODELS,
    build_provider,
    create_provider,
)
from app.core.provider_adapters.fake import FakeProvider, ScriptedProvider
from app.core.provider_adapters.openai_provider import OpenAIChatProvider
from app.core.provider_adapters.response import AdapterModelResponse
from app.core.provider_adapters.usage import (
    USAGE_KEYS,
    UsageCounters,
    read_claude_usage,
    read_openai_usage,
    read_usage,
    total_tokens,
)

__all__ = [
    "ADAPTERS",
    "DEFAULT_BASE_URLS",
    "DEFAULT_MODELS",
    "USAGE_KEYS",
    "AdapterModelResponse",
    "ClaudeProvider",
    "DeepSeekProvider",
    "FakeProvider",
    "OpenAIChatProvider",
    "ScriptedProvider",
    "UsageCounters",
    "build_provider",
    "create_provider",
    "read_claude_usage",
    "read_openai_usage",
    "read_usage",
    "total_tokens",
]

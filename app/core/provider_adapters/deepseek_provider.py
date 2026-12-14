"""DeepSeek adapter.

DeepSeek exposes an OpenAI-compatible chat completions interface, so request
and response mapping is shared with :class:`OpenAIChatProvider`.  Only the
vendor name and defaults differ.  Usage parsing additionally understands
``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``.
"""

from __future__ import annotations

from typing import Any

from app.core.provider_adapters.openai_provider import OpenAIChatProvider

DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com"


class DeepSeekProvider(OpenAIChatProvider):
    provider_name = "deepseek"

    def __init__(self, client: Any, *, model: str = DEFAULT_MODEL) -> None:
        super().__init__(client, model=model)

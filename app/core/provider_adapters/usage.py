"""Normalize the usage counters returned by each provider.

The public ``LLMProvider`` contract only exposes a single ``tokens`` integer.
Different vendors report cache hits/writes under different names, so adapters
keep the normalized counters here and attach them to their response subtype.
Keeping this parsing in one place makes the three adapters agree on the meaning
of ``input_tokens`` / ``total_tokens`` even when the raw shapes differ.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

UsageCounters = dict[str, int | None]

# Claude reports cached input separately, while OpenAI-compatible endpoints
# usually fold it into prompt_tokens.  These are the common, normalized keys.
USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "cache_miss_tokens",
    "reasoning_tokens",
)


def _value(source: Any, name: str) -> Any:
    """Read a counter from either an SDK object or a plain mapping."""

    if source is None:
        return None
    if isinstance(source, Mapping):
        return source.get(name)
    return getattr(source, name, None)


def _as_int(value: Any) -> int | None:
    # bool is an int subclass, but a boolean is never a meaningful token count.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _empty_usage() -> UsageCounters:
    return {key: None for key in USAGE_KEYS}


def read_openai_usage(usage: Any) -> UsageCounters:
    """Parse OpenAI-compatible usage, including DeepSeek cache counters."""

    if usage is None:
        return {}

    counters = _empty_usage()
    details = _value(usage, "prompt_tokens_details")
    completion_details = _value(usage, "completion_tokens_details")

    cached = _as_int(_value(details, "cached_tokens"))
    if cached is None:
        # DeepSeek exposes cache hits as a top-level counter.
        cached = _as_int(_value(usage, "prompt_cache_hit_tokens"))
    cache_write = _as_int(_value(details, "cache_write_tokens"))
    cache_miss = _as_int(_value(usage, "prompt_cache_miss_tokens"))

    prompt = _as_int(_value(usage, "prompt_tokens"))
    completion = _as_int(_value(usage, "completion_tokens"))
    total = _as_int(_value(usage, "total_tokens"))
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion

    counters.update(
        input_tokens=prompt,
        output_tokens=completion,
        total_tokens=total,
        cached_input_tokens=cached,
        cache_write_tokens=cache_write,
        cache_miss_tokens=cache_miss,
        reasoning_tokens=_as_int(_value(completion_details, "reasoning_tokens")),
    )
    return counters


def read_claude_usage(usage: Any) -> UsageCounters:
    """Parse Anthropic usage, folding cache reads/writes back into input."""

    if usage is None:
        return {}

    counters = _empty_usage()
    uncached = _as_int(_value(usage, "input_tokens"))
    cache_read = _as_int(_value(usage, "cache_read_input_tokens"))
    cache_write = _as_int(_value(usage, "cache_creation_input_tokens"))
    output = _as_int(_value(usage, "output_tokens"))

    prompt = None
    if uncached is not None:
        prompt = uncached + (cache_read or 0) + (cache_write or 0)
    total = prompt + output if prompt is not None and output is not None else None

    counters.update(
        input_tokens=prompt,
        output_tokens=output,
        total_tokens=total,
        cached_input_tokens=cache_read,
        cache_write_tokens=cache_write,
    )
    return counters


def read_usage(usage: Any, *, claude: bool = False) -> UsageCounters:
    """Backward-compatible entry point used by the individual adapters.

    ``claude=True`` selects the Anthropic shape; otherwise the OpenAI-compatible
    shape is used (it also understands DeepSeek's cache hit/miss counters).
    """

    return read_claude_usage(usage) if claude else read_openai_usage(usage)


def total_tokens(usage: Any, *, claude: bool = False) -> int:
    """Return the normalized total, falling back to the sum of known parts."""

    counters = read_usage(usage, claude=claude)
    total = counters.get("total_tokens")
    if total is not None:
        return total
    input_tokens = counters.get("input_tokens") or 0
    output_tokens = counters.get("output_tokens") or 0
    return input_tokens + output_tokens

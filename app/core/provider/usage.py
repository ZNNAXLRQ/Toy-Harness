"""Normalize the counters actually returned by each provider."""


def read_usage(usage, *, claude=False):
    if usage is None:
        return {}
    if claude:
        uncached = getattr(usage, "input_tokens", None)
        read = getattr(usage, "cache_read_input_tokens", None)
        written = getattr(usage, "cache_creation_input_tokens", None)
        output = getattr(usage, "output_tokens", None)
        # Anthropic reports cached input separately. OpenAI includes it in prompt_tokens.
        prompt = None if uncached is None else uncached + (read or 0) + (written or 0)
        total = prompt + output if prompt is not None and output is not None else None
        return {
            "input_tokens": prompt,
            "output_tokens": output,
            "total_tokens": total,
            "cached_input_tokens": read,
            "cache_write_tokens": written,
        }
    details = getattr(usage, "prompt_tokens_details", None)
    completion = getattr(usage, "completion_tokens_details", None)
    cached = getattr(details, "cached_tokens", None)
    if cached is None:
        cached = getattr(usage, "prompt_cache_hit_tokens", None)
    return {
        "input_tokens": getattr(usage, "prompt_tokens", None),
        "output_tokens": getattr(usage, "completion_tokens", None),
        "total_tokens": getattr(usage, "total_tokens", None),
        "cached_input_tokens": cached,
        "reasoning_tokens": getattr(completion, "reasoning_tokens", None),
    }

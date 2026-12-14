"""Additive response type used by the concrete adapters.

``ModelResponse`` is the frozen cross-module port and deliberately only carries
``tokens``.  Adapters need the per-vendor usage breakdown (cache hits, cache
writes, reasoning tokens) to satisfy accounting and diagnostics without
changing that shared contract, so they return this subclass.  It remains a
valid ``ModelResponse`` for every existing caller and for ``LLMProvider``.
"""

from dataclasses import dataclass, field

from app.common.api.llm_provider import ModelResponse


@dataclass
class AdapterModelResponse(ModelResponse):
    """``ModelResponse`` plus normalized usage metadata for one model call."""

    usage: dict[str, int | None] = field(default_factory=dict)
    request_id: str | None = None
    provider: str | None = None
    model: str | None = None

    @property
    def cached_input_tokens(self) -> int | None:
        return self.usage.get("cached_input_tokens")

    @property
    def cache_write_tokens(self) -> int | None:
        return self.usage.get("cache_write_tokens")

    @property
    def input_tokens(self) -> int | None:
        return self.usage.get("input_tokens")

    @property
    def output_tokens(self) -> int | None:
        return self.usage.get("output_tokens")

    def __eq__(self, other: object) -> bool:
        """Compare like the base contract; usage metadata is additive.

        Callers that compare a result with a hand-built ``ModelResponse`` should
        not start failing merely because the adapter attached accounting data.
        """

        if not isinstance(other, ModelResponse):
            return NotImplemented
        return (
            self.content,
            self.tool_calls,
            self.finish_reason,
            self.tokens,
            self.reasoning_content,
        ) == (
            other.content,
            other.tool_calls,
            other.finish_reason,
            other.tokens,
            other.reasoning_content,
        )

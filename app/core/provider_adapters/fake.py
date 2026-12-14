"""In-memory provider for offline contract tests.

The adapters themselves are tested against mock HTTP transports.  This fake
satisfies the same ``LLMProvider`` port and lets callers script whole turns
without any SDK or network access.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Iterable

from app.common.api.llm_provider import CompletionRequest, ModelResponse


class FakeProvider:
    provider_name = "fake"

    def __init__(self, responses: Iterable[ModelResponse | Exception] = ()) -> None:
        self._responses = list(responses)
        self.requests: list[CompletionRequest] = []

    async def complete(self, request: CompletionRequest) -> ModelResponse:
        self.requests.append(
            CompletionRequest(
                prefix=deepcopy(list(request.prefix)),
                messages=deepcopy(list(request.messages)),
                tools=deepcopy(list(request.tools)),
            )
        )
        if not self._responses:
            raise RuntimeError("FakeProvider has no more scripted responses")
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return deepcopy(response)


# Mirrors the tests/fakes naming used by the wider harness.
ScriptedProvider = FakeProvider

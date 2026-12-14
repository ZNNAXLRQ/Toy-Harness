"""Rebuild provider wire messages from persisted SQLite rows.

The store keeps the assistant message and its tool calls in one transaction, and
the tool observation in another transaction together with the ``role="tool"``
message.  This module reverses that projection without inventing anything: every
assistant tool call is re-attached to its message, and every tool result keeps
the persisted (per-turn namespaced) call id so a later request remains a legal
provider transcript.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Mapping, Sequence

from app.common.api.context_manager import HistoryInfo


def wire_messages(
    messages: Sequence[Any], tool_calls: Sequence[Any]
) -> tuple[list[dict[str, Any]], list[tuple[int, str, str]]]:
    calls_by_message: dict[str, list[Any]] = defaultdict(list)
    for call in tool_calls:
        message_id = getattr(call, "message_id", None)
        if message_id:
            calls_by_message[message_id].append(call)

    wire: list[dict[str, Any]] = []
    sources: list[tuple[int, str, str]] = []
    for message in messages:
        role = str(getattr(message, "role", "") or "")
        message_id = str(getattr(message, "id", "") or "")
        seq = int(getattr(message, "seq", 0) or 0)
        content = getattr(message, "content", None)
        if role == "system":
            # The stable prefix owns the system prompt.  Persisted system rows
            # are not part of the model transcript.
            continue
        if role == "tool":
            item = {
                "role": "tool",
                "tool_call_id": getattr(message, "tool_call_id", None) or "",
                "content": content or "",
            }
        elif role == "assistant":
            item = {"role": "assistant", "content": content or ""}
            calls = calls_by_message.get(message_id, ())
            if calls:
                item["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.tool_name,
                            "arguments": call.arguments or "{}",
                        },
                    }
                    for call in calls
                ]
        elif role == "summary":
            item = {
                "role": "user",
                "content": "[历史摘要] " + (content or ""),
            }
        else:
            item = {"role": "user", "content": content or ""}
        wire.append(item)
        sources.append((seq, role, message_id))
    return wire, sources


def history_info(
    sources: Sequence[tuple[int, str, str]], tools: Sequence[Mapping[str, Any]] = ()
) -> HistoryInfo:
    return HistoryInfo(tuple(sources), {}, tuple(tools))


def sources_for_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    start_seq: int = 1,
) -> list[tuple[int, str, str]]:
    """Synthetic, monotonic sources for in-turn messages without persisted rows.

    They are only used for budget selection inside one turn; the durable rows
    are still the source of truth on the next turn.
    """

    sources: list[tuple[int, str, str]] = []
    for offset, message in enumerate(messages):
        content = str(message.get("content") or "")
        role = "summary" if content.startswith("[历史摘要]") else str(
            message.get("role") or "user"
        )
        seq = start_seq + offset
        sources.append((seq, role, f"turn-{seq}"))
    return sources

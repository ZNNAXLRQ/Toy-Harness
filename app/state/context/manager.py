"""Select complete call/result groups for each request without changing its prefix."""

from __future__ import annotations

import asyncio
from app.core.context_history import active_rules
import json
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Mapping, Sequence

from app.common.api.context_manager import (
    ContextBudgetExceeded,
    HistoryInfo,
    PreparedContext,
)


def encoded_size(value: Any) -> int:
    """Conservative offline token estimate, including framing overhead."""

    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()) + 8


def referenced_terms(text: str) -> set[str]:
    """File-like references that may identify old evidence after many turns."""

    return {
        term for term in re.findall(r"[\w./-]+", text)
        if re.fullmatch(r"[\w./-]+\.[A-Za-z0-9]+|[\w.-]+/[\w./-]+", term)
    }


SUMMARY_MARKER = "[历史摘要]"


def summary_text(message: Mapping[str, Any]) -> str:
    """Return the stored summary text without the wire marker."""

    content = str(message.get("content") or "")
    if content.startswith(SUMMARY_MARKER):
        content = content[len(SUMMARY_MARKER):]
        if content.startswith(" "):
            content = content[1:]
    return content


def summary_coverage(text: str) -> str | None:
    """Extract the covered source-sequence ranges from a summary record."""

    match = re.match(r"消息 ([^；]+)；", text)
    return match.group(1) if match else None


def prepare_sync(context, *args, **kwargs) -> PreparedContext:
    """Run ``ContextManager.prepare`` from the synchronous Web turn engine.

    The production manager is pure computation.  A caller may still be on a
    thread with a running loop, so a nested fresh-thread loop is used in that
    case instead of ``asyncio.run`` (which refuses a running loop).
    """

    prepare = getattr(context, "prepare_sync", None)
    if callable(prepare):
        return prepare(*args, **kwargs)
    coroutine = context.prepare(*args, **kwargs)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coroutine).result()


class BudgetedContext:
    """Budgeted history selection that never detaches a tool result from its call."""

    def __init__(self, budget: int = 32000, *, reserved_ratio: int = 8) -> None:
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
            raise ValueError("budget must be a positive integer")
        if reserved_ratio < 1:
            raise ValueError("reserved_ratio must be positive")
        self.budget = budget
        self.reserved_ratio = reserved_ratio
        self.total_usage = 0

    # --- port ---------------------------------------------------------
    def record_usage(self, tokens: int) -> None:
        if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0:
            self.total_usage += tokens

    def should_compact(self) -> bool:
        # Selection is driven by this request's input size, independent of other
        # sessions.  A summary is produced only when messages are actually cut.
        return False

    async def build_summary(
        self, session_id: str, messages: Sequence[Mapping[str, Any]]
    ) -> str:
        excerpts = []
        for message in messages[:3]:
            role = str(message.get("role") or "?")
            text = str(message.get("content") or "").replace("\n", " ")[:80]
            excerpts.append(f"{role}:{text}")
        return "历史节选：" + " / ".join(excerpts)

    async def prepare(
        self,
        session_id: str,
        prefix: Sequence[Mapping[str, Any]],
        messages: Sequence[Mapping[str, Any]],
        *,
        budget: int | None = None,
        history: HistoryInfo | None = None,
    ) -> PreparedContext:
        return await self._prepare(session_id, prefix, messages, budget=budget,
                                   history=history)

    def prepare_sync(
        self,
        session_id: str,
        prefix: Sequence[Mapping[str, Any]],
        messages: Sequence[Mapping[str, Any]],
        *,
        budget: int | None = None,
        history: HistoryInfo | None = None,
    ) -> PreparedContext:
        # ``build_summary`` is deliberately pure; run the same coroutine locally.
        coroutine = self._prepare(session_id, prefix, messages, budget=budget,
                                  history=history)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coroutine)
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coroutine).result()

    # --- selection ----------------------------------------------------
    @staticmethod
    def _fit_summary_text(text: str, limit: int) -> str | None:
        """Bound one summary record to the dedicated summary budget."""

        if limit < 1:
            return None

        def size(value: str) -> int:
            return encoded_size({
                "role": "user",
                "content": SUMMARY_MARKER + " " + value,
            })

        if size(text) <= limit:
            return text
        low, high, best = 0, len(text), None
        while low <= high:
            middle = (low + high) // 2
            if size(text[:middle]) <= limit:
                best = text[:middle]
                low = middle + 1
            else:
                high = middle - 1
        return best

    async def _prepare(
        self,
        session_id: str,
        prefix: Sequence[Mapping[str, Any]],
        messages: Sequence[Mapping[str, Any]],
        *,
        budget: int | None = None,
        history: HistoryInfo | None = None,
    ) -> PreparedContext:
        if history is None:
            history = HistoryInfo(
                [(n, str(m.get("role") or "user"), f"wire-{n}")
                 for n, m in enumerate(messages, 1)]
            )
        if len(history.sources) != len(messages):
            raise ValueError("history metadata must match wire messages")

        # System rows inside the wire transcript are in-turn observations (for
        # example a background subagent result), not the stable prefix.  They
        # must stay selectable; persisted system rows never reach this list.
        rows = [
            (seq, role, mid, msg)
            for (seq, role, mid), msg in zip(history.sources, messages)
        ]
        # Previously saved summaries are traceable records, not mandatory model
        # input.  The raw source messages stay in SQLite, so this request is
        # rebuilt from them and only one bounded summary is inserted.  Keeping
        # every old summary would eventually exhaust the budget forever.
        # Only explicit summary-role metadata identifies a prior summary; a
        # user prompt that happens to start with the marker is ordinary input.
        summary_rows = [row for row in rows if row[1] == "summary"]
        prior_summaries = [summary_text(row[3]) for row in summary_rows]
        raw_rows = [row for row in rows if row[1] != "summary"]
        current = next((row for row in reversed(raw_rows) if row[1] == "user"), None)
        reviewed = set(history.requirements.get("reviewed_seqs", ()))
        rules = active_rules(history)
        header = []
        if rules:
            header.append({
                "role": "user",
                "content": "用户已确认的有效要求\n"
                + json.dumps(rules, ensure_ascii=False, separators=(",", ":")),
            })

        window = self.budget if budget is None else budget
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            raise ValueError("budget must be a positive integer")
        reserved = max(1, window // self.reserved_ratio)
        room = (
            window
            - reserved
            - encoded_size([*prefix, *header])
            - encoded_size(history.tools)
        )
        terms = referenced_terms(str(current[3].get("content") or "")) if current else set()

        # A tool message belongs to the assistant message that requested it.
        # Groups are atomic: dropping one drops the whole pair, keeping one keeps
        # every result of that assistant turn.
        groups: list[list[tuple[int, str, str, Mapping[str, Any]]]] = []
        for row in raw_rows:
            if row[1] == "tool" and groups and groups[-1][0][3].get("tool_calls"):
                groups[-1].append(row)
            else:
                groups.append([row])
        sizes = [sum(encoded_size(row[3]) for row in group) for group in groups]

        selected: set[int] = set()
        for index, group in enumerate(groups):
            if any(
                (current and seq >= current[0])
                or (role == "user" and seq not in reviewed)
                for seq, role, _, _ in group
            ):
                selected.add(index)
        protected = selected.copy()
        # Explicit file references can identify old evidence even after many turns.
        for index, group in enumerate(groups):
            if terms and any(
                terms & referenced_terms(json.dumps(row[3], ensure_ascii=False))
                for row in group
            ):
                selected.add(index)

        referenced = selected - protected
        required_size = sum(sizes[i] for i in selected)
        available = room - required_size
        if available < 0:
            raise ContextBudgetExceeded(
                "有效要求、未审阅原文或当前任务依赖超过预算；请审阅历史或增加上下文预算后恢复。"
            )

        # Reserve a bounded, independent slot for the summary used by this
        # request.  Current input, the stable prefix and complete tool groups
        # keep their existing space; older optional groups must fit beside it.
        summary_limit = max(128, min(2048, window // self.reserved_ratio))
        has_optional = any(index not in selected for index in range(len(groups)))
        summary_reserve = min(summary_limit, available) if has_optional else 0
        optional_remaining = available - summary_reserve
        for index in reversed(range(len(groups))):
            if index not in selected and sizes[index] <= optional_remaining:
                selected.add(index)
                optional_remaining -= sizes[index]

        dropped = [
            row for i, group in enumerate(groups) if i not in selected for row in group
        ]
        summary = None
        notes = []
        summary_note_size = 0
        if dropped:
            ranges = []
            for seq, *_ in dropped:
                if ranges and seq == ranges[-1][1] + 1:
                    ranges[-1][1] = seq
                else:
                    ranges.append([seq, seq])
            coverage = ",".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)
            excerpt = await self.build_summary(
                session_id, [row[3] for row in dropped]
            )
            raw_text = f"消息 {coverage}；" + excerpt
            bounded_text = self._fit_summary_text(raw_text, summary_limit)
            if bounded_text is not None:
                note_limit = min(
                    summary_limit, optional_remaining + summary_reserve
                )
                note_text = self._fit_summary_text(bounded_text, note_limit)
                if note_text is not None:
                    note = {"role": "user", "content": SUMMARY_MARKER + " " + note_text}
                    summary_note_size = encoded_size(note)
                    notes.append(note)
                previous = prior_summaries[-1] if prior_summaries else None
                same_text = previous == bounded_text
                same_coverage = (
                    previous is not None
                    and summary_coverage(previous) is not None
                    and summary_coverage(previous) == coverage
                )
                if not same_text and not same_coverage:
                    summary = bounded_text
        elif prior_summaries:
            # A legacy transcript may only carry saved summary rows.  Prefer
            # one bounded latest summary over forcing every old record in.
            note_limit = min(summary_limit, optional_remaining + summary_reserve)
            for candidate in reversed(prior_summaries):
                fitted = self._fit_summary_text(candidate, note_limit)
                if fitted is not None:
                    note = {"role": "user", "content": SUMMARY_MARKER + " " + fitted}
                    summary_note_size = encoded_size(note)
                    notes.append(note)
                    break

        output = (
            header
            + notes
            + [row[3] for i, group in enumerate(groups) if i in selected for row in group]
        )
        used = sum(sizes[i] for i in selected) + summary_note_size
        remaining = room - used
        return PreparedContext(
            prefix,
            output,
            window - reserved - remaining,
            trimmed_messages=len(dropped),
            summary=summary,
            excluded_seqs=tuple(row[0] for row in dropped),
            summary_included=bool(notes),
            selection={key: [row[0] for i in sorted(indices) for row in groups[i]
                             if row[0] < 1_000_000_000]
                       for key, indices in (("protected", protected), ("referenced", referenced))},
        )

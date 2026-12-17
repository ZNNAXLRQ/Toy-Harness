"""Select complete call/result groups for each request without changing its prefix."""

import json
import re

from app.common.api.context_manager import (
    ContextBudgetExceeded,
    HistoryInfo,
    PreparedContext,
)


def encoded_size(value):
    # Offline, conservative estimate for byte-based tokenizers, including framing.
    return (
        len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()) + 8
    )


def referenced_terms(text):
    # Scan each token once, even when a long message has no file references.
    return {
        term
        for term in re.findall(r"[\w./-]+", text)
        if re.fullmatch(r"[\w./-]+\.[A-Za-z0-9]+|[\w.-]+/[\w./-]+", term)
    }


class BudgetedContext:
    def __init__(self, budget):
        self.budget = budget
        self.total_usage = 0

    def record_usage(self, tokens):
        self.total_usage += tokens

    def should_compact(self):
        # Selection is driven by this request's input size, independent of other sessions.
        return False

    async def build_summary(self, session_id, messages):
        excerpts = [str(m.get("content") or "")[:48] for m in messages[:2]]
        return "历史节选：" + " / ".join(excerpts)

    async def prepare(self, session_id, prefix, messages, *, budget=None, history=None):
        if history is None:
            history = HistoryInfo(
                [(n, m["role"], str(n)) for n, m in enumerate(messages, 1)]
            )
        if len(history.sources) != len(messages):
            raise ValueError("history metadata must match wire messages")

        # Keep source ids out of provider-specific message dictionaries.
        rows = [
            (seq, role, mid, msg)
            for (seq, role, mid), msg in zip(history.sources, messages)
            if role != "summary"
        ]
        current = next((row for row in reversed(rows) if row[1] == "user"), None)
        reviewed = set(history.requirements.get("reviewed_seqs", ()))
        rules = [
            r
            for r in history.requirements.get("requirements", ())
            if r["status"] == "active"
            and (
                r["scope"] == "session"
                or (current and r["task_id"] in (current[2], history.turn_id))
            )
        ]
        header = []
        if rules:
            header.append(
                {
                    "role": "user",
                    "content": "用户已确认的有效要求\n"
                    + json.dumps(rules, ensure_ascii=False, separators=(",", ":")),
                }
            )

        window = self.budget if budget is None else budget
        room = (
            window
            - max(1, window // 8)
            - encoded_size([*prefix, *header])
            - encoded_size(history.tools)
        )
        terms = referenced_terms(current[3]["content"] or "") if current else set()
        groups = []
        for row in rows:
            if row[1] == "tool" and groups and groups[-1][0][3].get("tool_calls"):
                groups[-1].append(row)
            else:
                groups.append([row])
        sizes = [sum(encoded_size(r[3]) for r in group) for group in groups]
        selected = set()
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
                terms & referenced_terms(json.dumps(r[3], ensure_ascii=False))
                for r in group
            ):
                selected.add(index)
        referenced = selected - protected
        remaining = room - sum(sizes[i] for i in selected)
        if remaining < 0:
            raise ContextBudgetExceeded(
                "有效要求、未审阅原文或当前任务依赖超过预算；请审阅历史或增加上下文预算后恢复。"
            )
        for index in reversed(range(len(groups))):
            if index not in selected and sizes[index] <= remaining:
                selected.add(index)
                remaining -= sizes[index]

        dropped = [
            row for i, group in enumerate(groups) if i not in selected for row in group
        ]
        summary = None
        notes = []
        if dropped:
            ranges = []
            for seq, *_ in dropped:
                if ranges and seq == ranges[-1][1] + 1:
                    ranges[-1][1] = seq
                else:
                    ranges.append([seq, seq])
            coverage = ",".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)
            text = f"消息 {coverage}；" + await self.build_summary(
                session_id, [r[3] for r in dropped]
            )
            note = {"role": "assistant", "content": text}
            if encoded_size(note) <= remaining:
                notes.append(note)
                remaining -= encoded_size(note)
            previous = next(
                (
                    msg["content"]
                    for (_, role, _), msg in reversed(
                        list(zip(history.sources, messages))
                    )
                    if role == "summary"
                ),
                None,
            )
            if previous != "[历史摘要] " + text:
                summary = text

        output = (
            header
            + notes
            + [r[3] for i, group in enumerate(groups) if i in selected for r in group]
        )
        return PreparedContext(
            prefix,
            output,
            window - max(1, window // 8) - remaining,
            trimmed_messages=len(dropped),
            summary=summary,
            excluded_seqs=tuple(row[0] for row in dropped),
            summary_included=bool(notes),
            selection={
                "protected": [groups[i][0][0] for i in sorted(protected)],
                "referenced": [groups[i][0][0] for i in sorted(referenced)],
            },
        )

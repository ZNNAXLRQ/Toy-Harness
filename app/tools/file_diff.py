"""Build a bounded display diff from the exact bytes used for a file write."""

from collections.abc import Callable
from difflib import SequenceMatcher
from io import StringIO
from typing import Any

from app.common.security import redact


MAX_DIFF_BYTES = 128 * 1024
_MAX_LINES = 2_000
_MAX_ROWS = 160
_MAX_LINE_CHARS = 400


def build_file_diff(
    before: bytes | None, after: bytes, *, redact_text: Callable[[str], str] = redact,
) -> dict[str, Any]:
    change: dict[str, Any] = {
        "operation": "create" if before is None else "update",
        "status": "ready",
        "added": 0,
        "removed": 0,
        "rows": [],
        "truncated": False,
    }
    if before == after:
        return {**change, "status": "unchanged"}
    start = before if before is not None else b""
    if max(len(start), len(after)) > MAX_DIFF_BYTES:
        return {**change, "status": "unavailable", "reason": "too_large"}
    try:
        if b"\x00" in start or b"\x00" in after:
            return {**change, "status": "unavailable", "reason": "not_text"}
        old_text, new_text = start.decode("utf-8"), after.decode("utf-8")
    except UnicodeDecodeError:
        return {**change, "status": "unavailable", "reason": "not_text"}
    old_lines = list(StringIO(old_text, newline=""))
    new_lines = list(StringIO(new_text, newline=""))
    if max(len(old_lines), len(new_lines)) > _MAX_LINES:
        return {**change, "status": "unavailable", "reason": "too_large"}
    public_old = list(StringIO(redact_text(old_text), newline=""))
    public_new = list(StringIO(redact_text(new_text), newline=""))
    if (len(public_old), len(public_new)) != (len(old_lines), len(new_lines)):
        return {**change, "status": "unavailable", "reason": "redacted"}

    matcher = SequenceMatcher(None, old_lines, new_lines)
    for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if tag != "equal":
            change["removed"] += old_end - old_start
            change["added"] += new_end - new_start

    def append(kind: str, line: str, old_number: int | None, new_number: int | None) -> bool:
        if len(change["rows"]) >= _MAX_ROWS:
            change["truncated"] = True
            return False
        if line.endswith("\r\n"):
            text, ending = line[:-2], "CRLF"
        elif line.endswith("\n"):
            text, ending = line[:-1], "LF"
        elif line.endswith("\r"):
            text, ending = line[:-1], "CR"
        else:
            text, ending = line, "none"
        clipped = len(text) > _MAX_LINE_CHARS
        change["truncated"] |= clipped
        change["rows"].append({
            "kind": kind, "old_line": old_number, "new_line": new_number,
            "text": text[:_MAX_LINE_CHARS], "ending": ending, "clipped": clipped,
        })
        return True

    for group in matcher.get_grouped_opcodes(n=3):
        if change["rows"]:
            if len(change["rows"]) == _MAX_ROWS:
                change["truncated"] = True
                break
            change["rows"].append({"kind": "gap"})
        for tag, old_start, old_end, new_start, new_end in group:
            if tag == "equal":
                for old_index, new_index in zip(range(old_start, old_end), range(new_start, new_end), strict=True):
                    if not append("context", public_old[old_index], old_index + 1, new_index + 1):
                        return change
            if tag in {"replace", "delete"}:
                for old_index in range(old_start, old_end):
                    if not append("removed", public_old[old_index], old_index + 1, None):
                        return change
            if tag in {"replace", "insert"}:
                for new_index in range(new_start, new_end):
                    if not append("added", public_new[new_index], None, new_index + 1):
                        return change
    return change

"""Audit adapter for the lifetime of one local Web run."""

from dataclasses import dataclass
import time
from uuid import uuid4


@dataclass(frozen=True)
class RunAuditEntry:
    id: str
    session_id: str | None
    actor: str
    action: str
    detail: str | None
    created_at: int


class RunAuditStore:
    def __init__(self):
        self.entries: list[RunAuditEntry] = []

    async def record_audit(
        self, *, action: str, actor: str, session_id: str | None = None, detail: str | None = None,
    ) -> RunAuditEntry:
        entry = RunAuditEntry(uuid4().hex, session_id, actor, action, detail, int(time.time() * 1000))
        self.entries.append(entry)
        return entry

    async def query_audits(
        self, *, session_id: str | None = None, limit: int = 100,
    ) -> list[RunAuditEntry]:
        return [row for row in self.entries if session_id is None or row.session_id == session_id][-limit:]

"""Thread-safe, process-local approval queue with an immutable audit trail.

The contract mirrors the ``approvals`` and ``audit_logs`` tables in
``schema.sql`` and the ports in :mod:`app.common.api`, but the records live in
memory for the lifetime of the Web process.  Two invariants matter most:

1. one call id has exactly one approval record;
2. a decision is written once, together with its ``approval_decided`` audit
   entry, under one lock.  A second decision raises ``ApprovalConflict``.

Everything the Web layer reads back is a frozen snapshot, so callers cannot
mutate the queue by accident.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, replace
from threading import RLock
from typing import Iterable
from uuid import uuid4

from app.common.security import redact, redact_values

PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"
# A background subagent approval can end without a human decision: the run was
# cancelled, or the gate waited longer than its approval timeout.  Those states
# are terminal exactly like approved/denied, so a late decision must not win.
EXPIRED = "expired"
CANCELLED = "cancelled"
DECISIONS = frozenset({APPROVED, DENIED})
# Terminal states written by the subagent gate when a pending write can no longer
# be approved (the run was cancelled, or the human decision window expired).
CLOSURES = frozenset({EXPIRED, CANCELLED})


def now_ms() -> int:
    """Milliseconds since the epoch, matching the repository state contract."""

    return int(time.time() * 1000)


class ApprovalConflict(Exception):
    """The approval is no longer pending or does not belong to the caller."""


class ApprovalNotFound(Exception):
    """No approval exists for the requested id/call."""


@dataclass(frozen=True)
class ProcessApproval:
    id: str
    session_id: str
    run_id: str
    call_id: str
    tool_name: str
    arguments: str | None
    description: str | None
    status: str
    decided_by: str | None
    created_at: int
    decided_at: int | None
    # True for a row rebuilt from the durable approvals table.  A persisted row
    # written before the public projection existed only exposes its sensitive
    # values while the owning process can still mask them.
    persisted: bool = False


@dataclass(frozen=True)
class ProcessAudit:
    id: str
    session_id: str | None
    actor: str
    action: str
    detail: str | None
    created_at: int


class ProcessApprovalStore:
    """In-process implementation of the approval/audit part of ``StateStore``."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._approvals: dict[str, ProcessApproval] = {}
        # A model may reuse a call id in a later run (the offline script does).
        # The one-shot key is therefore (run_id, call_id), not call_id alone.
        self._by_call: dict[tuple[str, str], str] = {}
        self._audits: list[ProcessAudit] = []

    # --- approvals -----------------------------------------------------
    def request(
        self,
        *,
        session_id: str,
        run_id: str,
        call_id: str,
        tool_name: str,
        arguments: str,
        description: str,
    ) -> ProcessApproval:
        """Create (or return the existing) approval for ``call_id``.

        Idempotence by call id is the first half of the one-shot guarantee: a
        retry of the same model/tool call must not queue a second decision.
        """

        with self._lock:
            key = (run_id, call_id)
            existing_id = self._by_call.get(key)
            if existing_id is not None:
                return self._approvals[existing_id]
            approval = ProcessApproval(
                id=uuid4().hex,
                session_id=session_id,
                run_id=run_id,
                call_id=call_id,
                tool_name=tool_name,
                arguments=arguments,
                description=description,
                status=PENDING,
                decided_by=None,
                created_at=now_ms(),
                decided_at=None,
            )
            self._approvals[approval.id] = approval
            self._by_call[key] = approval.id
            return approval

    def decide(self, approval_id: str, decision: str, *, actor: str) -> ProcessApproval:
        """Record one decision and its audit entry inside the same lock."""

        if decision not in DECISIONS:
            raise ApprovalConflict("Unsupported approval decision")
        actor = redact(actor or "web-user")
        with self._lock:
            approval = self._approvals.get(approval_id)
            if approval is None:
                raise ApprovalNotFound(approval_id)
            if approval.status != PENDING:
                raise ApprovalConflict(approval_id)
            decided_at = now_ms()
            updated = replace(
                approval,
                status=decision,
                decided_by=actor,
                decided_at=decided_at,
            )
            # Audit values are redacted *before* serialisation; reversing the
            # order makes escaped quotes/newlines hide the original value.
            detail = redact_values({
                "approval_id": updated.id,
                "session_id": updated.session_id,
                "run_id": updated.run_id,
                "call_id": updated.call_id,
                "tool_name": updated.tool_name,
                "decision": decision,
            })
            self._audits.append(ProcessAudit(
                id=uuid4().hex,
                session_id=updated.session_id,
                actor=actor,
                action="approval_decided",
                detail=json.dumps(detail, ensure_ascii=False),
                created_at=decided_at,
            ))
            self._approvals[approval.id] = updated
            return updated

    def close(
        self,
        approval_id: str,
        *,
        status: str,
        actor: str = "system",
        reason: str | None = None,
    ) -> ProcessApproval:
        """Atomically end a still-pending approval without a human decision.

        The conversion and its audit entry happen under the same lock as
        :meth:`decide`, so exactly one terminal state wins: once the row is
        ``expired``/``cancelled`` a late ``decide`` raises ``ApprovalConflict``
        and the row is no longer listed as pending.  Closing an already-closed
        row is idempotent (the cancellation and timeout paths may race); any
        other terminal state is a conflict.
        """

        if status not in CLOSURES:
            raise ValueError("Unsupported approval close status")
        actor = redact(actor or "system")
        with self._lock:
            approval = self._approvals.get(approval_id)
            if approval is None:
                raise ApprovalNotFound(approval_id)
            if approval.status == status:
                return approval
            if approval.status != PENDING:
                raise ApprovalConflict(approval_id)
            closed_at = now_ms()
            updated = replace(
                approval,
                status=status,
                decided_by=actor,
                decided_at=closed_at,
            )
            detail = redact_values({
                "approval_id": updated.id,
                "session_id": updated.session_id,
                "run_id": updated.run_id,
                "call_id": updated.call_id,
                "tool_name": updated.tool_name,
                "decision": status,
                "reason": reason,
            })
            self._audits.append(ProcessAudit(
                id=uuid4().hex,
                session_id=updated.session_id,
                actor=actor,
                action=f"approval_{status}",
                detail=json.dumps(detail, ensure_ascii=False),
                created_at=closed_at,
            ))
            self._approvals[approval.id] = updated
            return updated

    def get(self, approval_id: str) -> ProcessApproval | None:
        with self._lock:
            return self._approvals.get(approval_id)

    def find_for_call(self, call_id: str) -> ProcessApproval | None:
        with self._lock:
            matches = [row for row in self._approvals.values() if row.call_id == call_id]
            return matches[-1] if matches else None

    def list_all(self, session_id: str | None = None) -> list[ProcessApproval]:
        with self._lock:
            rows: Iterable[ProcessApproval] = self._approvals.values()
            if session_id is not None:
                rows = (row for row in rows if row.session_id == session_id)
            return sorted(rows, key=lambda row: (row.created_at, row.id))

    def list_pending(self, session_id: str | None = None) -> list[ProcessApproval]:
        return [row for row in self.list_all(session_id) if row.status == PENDING]

    def session_exists(self, session_id: str) -> bool:
        with self._lock:
            return any(row.session_id == session_id for row in self._approvals.values())

    # --- audit ---------------------------------------------------------
    def record_audit(
        self,
        *,
        action: str,
        actor: str,
        session_id: str | None = None,
        detail: dict | str | None = None,
    ) -> ProcessAudit:
        with self._lock:
            if isinstance(detail, dict):
                detail = json.dumps(redact_values(detail), ensure_ascii=False)
            entry = ProcessAudit(
                id=uuid4().hex,
                session_id=session_id,
                actor=actor,
                action=action,
                detail=detail,
                created_at=now_ms(),
            )
            self._audits.append(entry)
            return entry

    def list_audits(
        self, session_id: str | None = None, *, limit: int = 100
    ) -> list[ProcessAudit]:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be >= 1")
        with self._lock:
            rows = [row for row in self._audits if session_id is None or row.session_id == session_id]
            # Latest ``limit`` entries, returned oldest -> newest (the contract
            # used by the audit page).
            return rows[-limit:]

"""Process-local turn and approval primitives used by the Web entry point.

The production ports in :mod:`app.common.api` describe a persistent state
store.  The Web application intentionally keeps a single-process state machine
for the current server run: approvals, decisions and their audit entries must
be queryable after a browser refresh, but they do not need to survive a server
restart yet.  Keeping that state here (instead of in a request handler) makes
the suspend/resume path explicit and testable.
"""

from app.core.loop.approval_store import (
    ApprovalConflict,
    ApprovalNotFound,
    ProcessApproval,
    ProcessApprovalStore,
    ProcessAudit,
)
from app.core.loop.web_turn import TurnConflict, TurnOutcome, WebTurnEngine

__all__ = [
    "ApprovalConflict",
    "ApprovalNotFound",
    "ProcessApproval",
    "ProcessApprovalStore",
    "ProcessAudit",
    "TurnConflict",
    "TurnOutcome",
    "WebTurnEngine",
]

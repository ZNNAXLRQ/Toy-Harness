"""SQLite-backed Web state: a synchronous bridge, read models and restart recovery.

The Web entry point is synchronous (FastAPI runs blocking routes in worker
threads, and the SSE producer is a plain thread), while the SQLite state store
port is ``async``.  This module owns one dedicated asyncio loop and submits
every store call to it, so the API and the turn engine can keep their present
contracts without mixing event loops.

It also owns the decisions that are specific to a *Web process*:

- the database is assembled at startup and the launch root is registered as a
  workspace, but a session is only created when the first non-empty prompt is
  accepted;
- a session's fixed ``sessions.cwd`` (never a request value) drives the parent
  turn and every subagent it delegates to;
- unfinished turns found at startup are settled through the storage contract
  (``load_open_turn`` -> ``unknown``/``failed`` for in-flight side effects) and
  are then marked non-resumable instead of being replayed;
- the history read model reuses the persisted event/message cursors and passes
  every public string through the Web redaction helpers.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
from dataclasses import replace
from pathlib import Path
from threading import Lock, Thread
from typing import Any, Sequence

from app.common.api.state_store import ApprovalDecision, ToolCallStatus
from app.common.exception import ApprovalError, ConflictError, NotFoundError, StateError
from app.common.model.runtime import ModelResponse, ToolResult
from app.core.loop.approval_store import (
    APPROVED,
    CANCELLED,
    CLOSURES,
    DENIED,
    EXPIRED,
    PENDING,
    ApprovalConflict,
    ApprovalNotFound,
    ProcessApproval,
    ProcessAudit,
)
from app.core.subagent import ProcessSubagentRun
from app.state.persistence.store import SqliteStore
from app.state.persistence.workspaces import WorkspaceError
from app.web.redaction import public_data, public_text

OPEN_TURN_STATUSES = frozenset({"running", "waiting_approval", "paused", "queued"})
TERMINAL_SESSION_STATUSES = frozenset({"failed", "abandoned"})
DEFAULT_PAGE = 100
MAX_PAGE = 1000


# --- one loop for every Web state in this process ----------------------
_loop_lock = Lock()
_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: Thread | None = None


def _shared_loop() -> asyncio.AbstractEventLoop:
    global _loop, _loop_thread
    with _loop_lock:
        if _loop is None or _loop.is_closed():
            loop = asyncio.new_event_loop()

            def serve() -> None:
                asyncio.set_event_loop(loop)
                loop.run_forever()

            thread = Thread(target=serve, name="web-sqlite-state", daemon=True)
            thread.start()
            _loop, _loop_thread = loop, thread
        return _loop


def default_database_path(workspace) -> Path:
    """Stable default database for one workspace.

    ``app.web.__main__`` always passes a configured, stable path.  Embedders and
    tests that call ``create_app`` directly get a private file keyed by the
    canonical workspace path, so restarting the app for the same workspace
    reads its committed history, while two different workspaces never share
    sessions.  The file lives outside the workspace so tools cannot list or read
    the state database as workspace content.
    """

    key = hashlib.sha256(
        os.path.normcase(os.path.abspath(str(workspace))).encode("utf-8")
    ).hexdigest()[:24]
    directory = Path(tempfile.gettempdir()) / "toy-harness-web-state"
    return directory / f"{key}.db"


def original_call_id(call_id: str | None, turn_id: str | None) -> str | None:
    """Undo the per-turn namespace used for persisted tool call ids.

    The store contract keeps tool call ids unique across the database; a model
    is free to reuse ``call-1`` in the next turn.  Persisted ids therefore carry
    the owning turn id as a prefix.  The Web API keeps exposing the id the model
    and the live SSE events use.
    """

    if isinstance(call_id, str) and isinstance(turn_id, str) and turn_id:
        prefix = f"{turn_id}:"
        if call_id.startswith(prefix):
            return call_id[len(prefix):]
    return call_id


def _page(limit: int, default: int = DEFAULT_PAGE) -> int:
    if limit is None:
        return default
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE:
        raise StateError("limit must be between 1 and 1000")
    return limit


def _json(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except (TypeError, ValueError):
        return None


# A write call's body and target path can carry a credential.  The durable row
# keeps only a public projection: the already-redacted path, an explicit
# ``[REDACTED]`` body and the original body length.  The live engine keeps the
# raw arguments for execution; the approval boundary stores the very same
# projection, so its structured match against the persisted call stays exact.
#
# The projection is wrapped in an envelope carrying a backend-written version
# marker.  That marker -- not the shape or the body markers of the call -- is
# what tells a later process that the row was redacted at the write boundary.
# Raw model arguments that merely imitate the projection are still unverified
# data and are redacted again on every write.
_SENSITIVE_TOOL_NAMES = frozenset({"write_file"})
_REDACTED_BODY = "[REDACTED]"
_PUBLIC_ARGUMENTS_FIELD = "__web_public_arguments__"
_PUBLIC_ARGUMENTS_VERSION = 1


def _sensitive_projection(parsed: dict[str, Any],
                          private_values: Sequence[str] = ()) -> dict[str, Any]:
    """Build the conservative public projection of one write call."""

    path = parsed.get("file_path")
    body = parsed.get("content")
    return {
        "file_path": public_text(path, private_values) if isinstance(path, str) else "",
        "content": _REDACTED_BODY,
        # A model-supplied length describes the unverified body, so it is never
        # trusted: the value is recomputed from the body this call actually has.
        "content_characters": len(body) if isinstance(body, str) else 0,
    }


def _public_projection_value(parsed: Any) -> dict[str, Any] | None:
    """Return the backend-written projection, or ``None`` for an untrusted row."""

    if (isinstance(parsed, dict)
            and set(parsed) == {_PUBLIC_ARGUMENTS_FIELD, "value"}
            and parsed.get(_PUBLIC_ARGUMENTS_FIELD) == _PUBLIC_ARGUMENTS_VERSION
            and isinstance(parsed.get("value"), dict)):
        return parsed["value"]
    return None


def stored_public_arguments(arguments: str | None) -> dict[str, Any] | None:
    """Recognise a durable row already written as a backend public projection."""

    return _public_projection_value(_json(arguments))


def _redacted_arguments(arguments: str | None, private_values: Sequence[str] = ()) -> str:
    """Redact a tool-call argument string before it becomes public history."""

    parsed = _json(arguments)
    if parsed is None:
        return public_text(arguments or "", private_values)
    return json.dumps(public_data(parsed, private_values), ensure_ascii=False)


def public_tool_arguments(tool_name: str | None, arguments: str | None,
                          private_values: Sequence[str] = (),
                          *, trust_raw: bool = False) -> Any:
    """Project one call's arguments for the public read model.

    A write row written by this process carries an independent, versioned
    projection, so the read model is identical before and after a restart.  A
    legacy row still holds the raw body: only a process-local queue that
    genuinely owns the value may project it with ``trust_raw``; durable history
    hides the path rather than expose a value it can no longer verify.
    """

    parsed = _json(arguments)
    if isinstance(parsed, dict) and tool_name in _SENSITIVE_TOOL_NAMES:
        if trust_raw:
            # A live process-local queue still owns the raw model arguments; an
            # envelope-looking object in them is unverified input, not a marker.
            return _sensitive_projection(parsed, private_values)
        trusted = _public_projection_value(parsed)
        if trusted is not None:
            return trusted
        # No trusted marker: the stored path may embed a value this process can
        # no longer recognise, so keep the conservative projection and length.
        body = parsed.get("content")
        return {"file_path": _REDACTED_BODY, "content": _REDACTED_BODY,
                "content_characters": len(body) if isinstance(body, str) else 0}
    return public_data(parsed, private_values)


def safe_tool_arguments(tool_name: str | None, arguments: str | None,
                        private_values: Sequence[str] = ()) -> str:
    """Return the durable public projection stored in ``tool_calls.arguments``.

    The input is always treated as unverified model data: fields that imitate
    the public projection are ignored, the path is redacted again and the body
    length is recomputed from the body the call actually carries.
    """

    parsed = _json(arguments)
    if isinstance(parsed, dict) and tool_name in _SENSITIVE_TOOL_NAMES:
        return json.dumps({
            _PUBLIC_ARGUMENTS_FIELD: _PUBLIC_ARGUMENTS_VERSION,
            "value": _sensitive_projection(parsed, private_values),
        }, ensure_ascii=False)
    if parsed is None and arguments:
        return public_text(str(arguments), private_values)
    return json.dumps(public_data(parsed, private_values), ensure_ascii=False)


def _public_response(response: ModelResponse,
                     private_values: Sequence[str] = ()) -> ModelResponse:
    """Project one model response at the durable public-history boundary.

    The credential and endpoint of the owning run only exist in this process.
    A new process cannot recover them, so every field that will be exposed as
    history is redacted *before* it is stored.  Approval/compensation data that
    genuinely needs the raw form keeps its backend channel (the approval table
    and the live engine), never a public read model.
    """

    values = tuple(private_values or ())
    content = public_text(response.content, values) if response.content else response.content
    calls = [
        replace(call, arguments=safe_tool_arguments(call.name, call.arguments, values))
        if call.name in _SENSITIVE_TOOL_NAMES
        else replace(call, arguments=_redacted_arguments(call.arguments, values))
        for call in response.tool_calls
    ]
    return replace(response, content=content, tool_calls=calls)


def _public_result(result: ToolResult,
                   private_values: Sequence[str] = ()) -> ToolResult:
    """Redact a tool observation before it is stored as a public message."""

    return replace(result, data=public_data(result.data, tuple(private_values or ())))


def _interrupted_subagent_result(run, *, status, summary, approval_status=None):
    """Keep one leaked run's usage/tools/ids and settle its approval state."""

    result = _json(run.result_json)
    result = dict(result) if isinstance(result, dict) else {}
    detail = result.get("detail")
    detail = dict(detail) if isinstance(detail, dict) else {}
    approval = detail.get("approval")
    if approval_status is not None and isinstance(approval, dict):
        approval = dict(approval)
        approval["status"] = approval_status
        detail["approval"] = approval
    result.update({
        "status": status,
        "summary": summary,
        "tokens": result.get("tokens", 0)
        if isinstance(result.get("tokens", 0), int) and not isinstance(result.get("tokens", 0), bool)
        else 0,
        "steps": result.get("steps", 0)
        if isinstance(result.get("steps", 0), int) and not isinstance(result.get("steps", 0), bool)
        else 0,
        "detail": detail,
    })
    return result


def public_session(row, *, workspace_id: str | None = None, resumable: bool = False,
                   active: bool = False, private_values: Sequence[str] = ()) -> dict[str, Any]:
    return {
        "id": row.id,
        "title": public_text(row.title, private_values) if row.title else None,
        "status": row.status,
        "cwd": public_text(row.cwd, private_values) if row.cwd else None,
        "workspace_id": workspace_id,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "resumable": bool(resumable),
        "active": bool(active),
    }


def public_turn(row, private_values: Sequence[str] = ()) -> dict[str, Any]:
    return {
        "id": row.id,
        "session_id": row.session_id,
        "turn_no": row.turn_no,
        "workspace_id": getattr(row, "workspace_id", None),
        "status": row.status,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "finish_reason": public_text(row.finish_reason, private_values)
        if row.finish_reason else None,
        "total_tokens": row.total_tokens or 0,
        "call_count": row.call_count or 0,
        "unknown_calls": row.unknown_calls or 0,
        "duration_ms": row.duration_ms,
    }


def public_message(row, private_values: Sequence[str] = ()) -> dict[str, Any]:
    content = row.content or ""
    if row.role == "tool":
        parsed = _json(content)
        if isinstance(parsed, dict):
            parsed.pop("receipt", None)
            content = json.dumps(parsed, ensure_ascii=False)
    return {
        "id": row.id,
        "session_id": row.session_id,
        "turn_id": row.turn_id,
        "seq": row.seq,
        "role": row.role,
        "content": public_text(content, private_values),
        "tool_call_id": original_call_id(row.tool_call_id, row.turn_id),
        "created_at": row.created_at,
    }


def public_tool_call(row, private_values: Sequence[str] = ()) -> dict[str, Any]:
    return {
        "id": original_call_id(row.id, getattr(row, "turn_id", None)),
        "stored_id": row.id,
        "session_id": row.session_id,
        "turn_id": getattr(row, "turn_id", None),
        "tool_name": row.tool_name,
        "arguments": public_tool_arguments(row.tool_name, row.arguments, private_values),
        "status": row.status,
        "reversible": getattr(row, "reversible", None),
        "approval_id": getattr(row, "approval_id", None),
        "approval_status": getattr(row, "approval_status", None),
        "error_code": getattr(row, "error_code", None),
        "error_message": public_text(row.error_message, private_values) if getattr(row, "error_message", None) else None,
        "exit_code": getattr(row, "exit_code", None),
        "risk_level": getattr(row, "risk_level", None),
        "is_truncated": getattr(row, "is_truncated", None),
        "created_at": row.created_at,
        "finished_at": getattr(row, "finished_at", None),
        "duration_ms": getattr(row, "duration_ms", None),
    }


def public_event(row, private_values: Sequence[str] = ()) -> dict[str, Any]:
    payload = _json(row.payload_json) or {}
    item: dict[str, Any] = {
        "seq": row.event_seq,
        "run_id": row.turn_id,
        "timestamp": row.created_at,
        "kind": row.event_type,
    }
    if isinstance(payload, dict):
        item.update(public_data(payload, private_values))
    for name in ("tool_call_id", "approval_id", "subagent_run_id", "model_call_id",
                 "message_seq", "step_id", "turn_id"):
        value = getattr(row, name, None)
        if value is not None:
            item[name] = value
    if "tool_call_id" in item:
        item["tool_call_id"] = original_call_id(item["tool_call_id"], row.turn_id)
    return item


def public_usage(row) -> dict[str, Any]:
    if row is None:
        return {"session_id": None, "call_count": 0, "known_calls": 0,
                "unknown_calls": 0, "input_tokens": 0, "output_tokens": 0,
                "total_tokens": 0, "cached_input_tokens": 0,
                "cache_write_tokens": 0, "reasoning_tokens": 0}
    fields = ("session_id", "call_count", "known_calls", "unknown_calls", "input_tokens",
              "output_tokens", "total_tokens", "cached_input_tokens",
              "cache_write_tokens", "reasoning_tokens")
    return {field: getattr(row, field, None) if field == "session_id"
            else (getattr(row, field, None) or 0) for field in fields}


class DispatchConflict(ConflictError):
    """The persisted call is no longer dispatchable (already consumed/terminal)."""


class WebState:
    """Synchronous facade over one ``SqliteStore`` for the Web process."""

    def __init__(self, database_path, workspace):
        self.workspace = str(workspace)
        self.path = Path(database_path) if database_path else default_database_path(self.workspace)
        self.store = SqliteStore(self.path, workspace=self.workspace)
        self.workspace_id = None
        try:
            # Resolve the root from within itself so relative paths and Windows
            # aliases go through the same canonicalization as session roots.
            self.workspace_id = self.call("register_workspace", ".").id
        except (WorkspaceError, OSError, ValueError):
            # History stays browseable even when the launch root disappeared;
            # session_directory() then refuses new execution explicitly.
            self.workspace_id = None
        self.recover()

    # --- bridge --------------------------------------------------------
    def call(self, method, *args, **kwargs):
        future = asyncio.run_coroutine_threadsafe(
            getattr(self.store, method)(*args, **kwargs), _shared_loop()
        )
        return future.result()

    # --- startup recovery ---------------------------------------------
    def recover(self) -> None:
        """Settle turns that cannot be continued by the new process.

        ``load_open_turn`` is the storage contract's only recovery write: a
        dispatched call without an observation becomes ``unknown`` and the
        session becomes ``failed``.  Everything else that is still open is
        settled as failed too, because the in-memory engine that owned its
        message history is gone; replaying an approved side effect here would
        be exactly the automatic re-dispatch the contract forbids.
        """

        for row in self.call("list_sessions", 100_000) or ():
            if row.status in TERMINAL_SESSION_STATUSES:
                continue
            last = self.call("latest_turn", row.id)
            if last is not None and last.status not in OPEN_TURN_STATUSES:
                continue
            open_state = None
            try:
                open_state = self.call("load_open_turn", row.id)
            except StateError:
                # An inconsistent open projection is still an unfinished turn;
                # it is settled below and never resumed.
                open_state = True
            if last is None and open_state is None:
                # No turn and no projected open boundary: nothing to settle.
                continue
            try:
                self.call("expire_pending_approvals", row.id, actor="system:restart")
            except (ConflictError, StateError, NotFoundError):
                pass
            fresh = self.call("load_session", row.id)
            if fresh is not None and fresh.status not in TERMINAL_SESSION_STATUSES:
                try:
                    self.call("update_session", row.id, status="failed",
                              finish_reason="process_restart")
                except (ConflictError, StateError, NotFoundError):
                    pass

        for run in self.call("list_all_runs") or ():
            if run.status not in {"running", "waiting_approval"}:
                continue
            waiting = run.status == "waiting_approval"
            result = _interrupted_subagent_result(
                run,
                status="failed",
                summary=("Subagent interrupted by a process restart while waiting "
                         "for host approval." if waiting
                         else "Subagent interrupted by a process restart."),
                approval_status="expired" if waiting else None,
            )
            detail = result.get("detail") or {}
            approval = detail.get("approval") if isinstance(detail, dict) else None
            audit = {
                "subagent_run_id": run.id,
                "status": "failed",
                "reason": "process_restart",
            }
            if isinstance(approval, dict) and approval.get("id"):
                audit["approval_id"] = approval["id"]
                audit["decision"] = approval.get("status")
            try:
                # One transaction updates the run and writes the interruption
                # audit.  Already-terminal runs are skipped, so repeated starts
                # never add a second audit.
                self.call(
                    "settle_interrupted_run", run.id, status="failed",
                    result_json=json.dumps(result, ensure_ascii=False),
                    audit_action=("approval_expired" if waiting
                                  else "subagent_interrupted"),
                    actor="system:restart", audit_detail=audit,
                )
            except (ConflictError, StateError, NotFoundError):
                pass

    # --- sessions ------------------------------------------------------
    def create_session(self, *, session_id=None, title=None, workspace_id=None,
                       private_values=()):
        public_title = title
        if public_title:
            public_title = public_text(public_title, tuple(private_values or ()))
        return self.call("create_session", session_id=session_id, title=public_title,
                         workspace_id=workspace_id)

    def load_session(self, session_id):
        return self.call("load_session", session_id)

    def update_session(self, session_id, **fields):
        return self.call("update_session", session_id, **fields)

    def session_directory(self, session_id):
        return self.call("session_directory", session_id)

    def session_runnable(self, session_id):
        return self.call("session_runnable", session_id)

    def session_workspace_id(self, session_id):
        try:
            row = self.call("workspace_for_session", session_id)
        except (WorkspaceError, NotFoundError, StateError):
            return None
        return row.id if row is not None else None

    def list_workspaces(self):
        return self.call("list_workspaces")

    def get_workspace(self, workspace_id):
        return self.call("get_workspace", workspace_id)

    def default_workspace(self):
        return self.call("default_workspace")

    def register_workspace(self, path, name=None, *, create=False):
        """Register one directory below the launch root (repeat is idempotent)."""

        return self.call("register_workspace", path, name=name, create=create)

    def rename_workspace(self, workspace_id, name):
        return self.call("rename_workspace", workspace_id, name)

    def set_default_workspace(self, workspace_id):
        return self.call("set_default_workspace", workspace_id)

    def clear_default_workspace(self, workspace_id=None):
        if workspace_id is None:
            return self.call("clear_default_workspace")
        # The default is unique; clearing one specific row equals clearing the
        # current default only when that row owns it.  A missing id is reported
        # by the store (NotFoundError) instead of silently succeeding.
        row = self.call("get_workspace", workspace_id)
        if row is None or not row.is_default:
            return 0
        return self.call("clear_default_workspace")

    def list_session_rows(self, *, workspace_id=None, limit=50):
        limit = _page(limit, default=50)
        if workspace_id is not None:
            self.call("get_workspace", workspace_id)
            return self.call("list_workspace_sessions", workspace_id, limit=limit)
        return self.call("list_sessions", limit)

    # --- turn / model / tool persistence -------------------------------
    def start_turn(self, session_id, content, private_values=()):
        # The live engine keeps the original prompt for the model; the durable
        # user message is public history and is redacted at this boundary.
        public_content = public_text(content, tuple(private_values or ()))
        return self.call("start_turn", session_id, public_content)

    def append_message(self, session_id, role, content, private_values=()):
        return self.call("append_message", session_id, role,
                         public_text(content, tuple(private_values or ())))

    def begin_model(self, session_id, provider, model, *, run_id=None):
        return self.call("begin_model", session_id, provider, model, run_id=run_id)

    def finish_model(self, call_id, response=None, error=None):
        return self.call("finish_model", call_id, response, error)

    def record_assistant_turn(self, session_id, response, *, model_call_id=None,
                              private_values=()):
        return self.call("record_assistant_turn", session_id,
                         _public_response(response, private_values),
                         model_call_id=model_call_id)

    def complete_turn(self, session_id, reason=None):
        return self.call("complete_turn", session_id, reason)

    def fail_turn(self, session_id, reason=None):
        # ``fail_turn`` distinguishes an ordinary settled failure (the session
        # stays promptable) from one with an unknown or in-flight side effect
        # (the session stays failed).  It is one SQLite transaction.
        return self.call("fail_turn", session_id, reason or "turn_failed")

    def list_tool_calls(self, session_id):
        return self.call("list_tool_calls", session_id)

    # --- checkpoints / write compensation ledger ----------------------
    def latest_message_seq(self, session_id):
        return self.call("latest_message_seq", session_id)

    def save_checkpoint(self, session_id, *, seq, state_json=None, description=None):
        return self.call("save_checkpoint", session_id, seq=seq, state_json=state_json,
                         description=description)

    def list_checkpoints(self, session_id):
        return self.call("list_checkpoints", session_id)

    def load_checkpoint(self, checkpoint_id):
        return self.call("load_checkpoint", checkpoint_id)

    def start_write(self, session_id, **fields):
        return self.call("start_write", session_id, **fields)

    def finish_write(self, compensation_id, *, status, receipt=None, detail=None):
        return self.call("finish_write", compensation_id, status=status,
                         receipt=receipt, detail=detail)

    def load_compensation(self, compensation_id):
        return self.call("load_compensation", compensation_id)

    def list_compensations(self, session_id):
        return self.call("list_compensations", session_id)

    def list_prepared_compensations(self):
        return self.call("list_prepared_compensations")

    def get_receipt(self, call_id):
        return self.call("get_receipt", call_id)

    def record_rollback_action(self, action_id, **fields):
        return self.call("record_rollback_action", action_id, **fields)

    def finish_rollback_action(self, action_id, **fields):
        return self.call("finish_rollback_action", action_id, **fields)

    def list_rollback_actions(self, session_id, *, checkpoint_id=None):
        return self.call("list_rollback_actions", session_id, checkpoint_id=checkpoint_id)

    def open_rollback_action(self, compensation_id):
        return self.call("open_rollback_action", compensation_id)

    def list_open_rollback_actions(self):
        return self.call("list_open_rollback_actions")

    def record_rollback(self, *, session_id, actor, detail=None, payload=None,
                        private_values=()):
        values = tuple(private_values or ())
        detail_text = (json.dumps(public_data(detail, values), ensure_ascii=False)
                       if isinstance(detail, dict) else
                       (public_text(str(detail), values) if detail is not None else None))
        payload_value = public_data(payload or {}, values)
        return self.call("record_rollback", session_id=session_id, actor=actor,
                         detail=detail_text, payload=payload_value)

    def dispatch_call(self, session_id, run_id, call_id):
        stored = f"{run_id}:{call_id}"
        row = next((item for item in self.list_tool_calls(session_id) if item.id == stored), None)
        if row is None:
            raise DispatchConflict("tool call is not persisted")
        try:
            if row.status == "pending":
                claimed = self.call(
                    "claim_tool_call", stored,
                    from_status=ToolCallStatus.PENDING,
                    to_status=ToolCallStatus.DISPATCHED,
                )
            elif row.status == "awaiting_approval":
                self.call(
                    "claim_tool_call", stored,
                    from_status=ToolCallStatus.AWAITING_APPROVAL,
                    to_status=ToolCallStatus.APPROVED,
                )
                claimed = self.call(
                    "claim_tool_call", stored,
                    from_status=ToolCallStatus.APPROVED,
                    to_status=ToolCallStatus.DISPATCHED,
                )
            elif row.status == "approved":
                claimed = self.call(
                    "claim_tool_call", stored,
                    from_status=ToolCallStatus.APPROVED,
                    to_status=ToolCallStatus.DISPATCHED,
                )
            else:
                raise DispatchConflict("tool call is not dispatchable")
        except (ConflictError, StateError) as error:
            raise DispatchConflict(str(error)) from None
        if not claimed:
            raise DispatchConflict("another executor already dispatched this call")
        return stored

    def finish_call(self, session_id, run_id, call_id, result):
        stored = f"{run_id}:{call_id}"
        try:
            return self.call("finish_tool_call", stored, result)
        except StateError:
            if result.status == "denied":
                # ``denied`` is only legal for a call that was never dispatched.
                # A dispatched call that still reported denial is recorded as a
                # failed dispatch, never as a second authorization boundary.
                try:
                    return self.call("finish_tool_call", stored, ToolResult(
                        "error", result.data))
                except (ConflictError, StateError):
                    return None
            return None
        except ConflictError:
            # A terminal outcome is already recorded (for example a cleanup ran
            # twice); never fabricate a second observation for the side effect.
            return None

    def close_turn(self, session_id, run_id, success, reason=None):
        """Finish one Web turn and settle calls that were never dispatched."""

        try:
            if success:
                return self.complete_turn(session_id, reason)
            for row in self.list_tool_calls(session_id):
                if row.turn_id != run_id or row.status not in {"pending", "awaiting_approval"}:
                    continue
                try:
                    self.call("finish_tool_call", row.id, ToolResult(
                        "denied", "Turn ended before this operation was dispatched.", False))
                except (ConflictError, StateError, NotFoundError):
                    pass
            return self.fail_turn(session_id, reason or "turn_failed")
        except (ConflictError, StateError, NotFoundError):
            # The session may already have been settled by the approval denial
            # path or by startup recovery; never reopen it.
            return None

    def turn_recorder(self, session_id, run_id, provider, model, private_values=()):
        return PersistentTurnRecorder(self, session_id, run_id, provider, model,
                                      private_values)

    # --- approvals / audit ---------------------------------------------
    def record_approval_request(self, session_id, call_id, tool_name, arguments, description):
        return self.call("record_approval_request", session_id, call_id, tool_name,
                         arguments, description)

    def decide_approval(self, approval_id, decision, actor):
        return self.call("decide_approval", approval_id, ApprovalDecision(decision),
                         actor=actor)

    def close_approval(self, approval_id, status, *, actor="system", reason=None):
        return self.call("close_approval", approval_id, status=status, actor=actor,
                         reason=reason)

    def get_approval(self, approval_id):
        return self.call("get_approval", approval_id)

    def list_approvals(self, session_id=None, *, pending_only=False):
        if pending_only:
            return self.call("list_pending_approvals", session_id)
        return self.call("list_approvals", session_id)

    def record_audit(self, *, action, actor, session_id=None, detail=None,
                     private_values=()):
        values = tuple(private_values or ())
        if isinstance(detail, dict):
            projected = public_data(detail, values)
            text = json.dumps(projected, ensure_ascii=False)
        elif detail is not None:
            text = public_text(str(detail), values)
        else:
            text = None
        return self.call("record_audit", action=action, actor=actor,
                         session_id=session_id, detail=text)

    def list_audits(self, session_id=None, *, limit=100):
        return self.call("query_audits", session_id=session_id, limit=limit)

    # --- history read model --------------------------------------------
    def messages(self, session_id, *, after_seq=0, limit=MAX_PAGE):
        return self.call("list_messages", session_id, after_seq=after_seq,
                         limit=_page(limit))

    def tool_history(self, session_id):
        return self.call("list_tool_history", session_id)

    def events(self, session_id, *, after_event_seq=0, limit=DEFAULT_PAGE, turn_id=None):
        return self.call("list_events", session_id, after_event_seq, _page(limit), turn_id=turn_id)

    def turns(self, session_id, *, after_turn_no=0, limit=DEFAULT_PAGE):
        return self.call("list_turns", session_id, after_turn_no=after_turn_no,
                         limit=_page(limit))

    def usage(self, session_id):
        return self.call("get_session_usage", session_id)

    def model_calls(self, session_id, *, turn_id=None):
        return self.call("list_model_calls", session_id, turn_id=turn_id)

    def find_turn(self, turn_id):
        return self.call("find_turn", turn_id)

    def tool_calls_for_turn(self, session_id, turn_id):
        return [row for row in self.list_tool_calls(session_id) if row.turn_id == turn_id]

    # --- subagent run persistence --------------------------------------
    def save_run(self, run_id, session_id, *, parent_task_id=None, status="running",
                 context_json=None):
        return self.call("save_run", run_id, session_id, parent_task_id=parent_task_id,
                         status=status, context_json=context_json)

    def update_run(self, run_id, *, status, result_json=None):
        return self.call("update_run", run_id, status=status, result_json=result_json)

    def load_run(self, run_id):
        return self.call("load_run", run_id)

    def list_runs(self, session_id=None):
        if session_id is None:
            return self.call("list_all_runs")
        return self.call("list_runs", session_id)

    # --- detail projections --------------------------------------------
    def public_session_row(self, row, *, resumable=False, active=False, private_values=()):
        return public_session(row, workspace_id=self.session_workspace_id(row.id),
                              resumable=resumable, active=active,
                              private_values=private_values)

    def session_detail(self, session_id, *, resumable=False, active=False,
                       private_values=()):
        row = self.load_session(session_id)
        if row is None:
            return None
        # Use the latest persisted turn (also the resumable turn), not the
        # last item of the paginated history or the current workspace files.
        turn = self.call("latest_turn", session_id)
        resume = self.call("load_turn_resume", turn.id) if turn is not None else None
        version = getattr(resume, "agents_md_version", None)
        prefix_hash = getattr(resume, "prefix_hash", None)
        skills = _json(getattr(resume, "skills_json", None))
        # Session-level values cannot establish which turn produced the hash.
        # Legacy/incomplete records remain browsable without inventing context.
        automatic = []
        for write in self.call("automatic_writes", session_id):
            info = _json(write.detail)
            if not isinstance(info, dict) or not isinstance(info.get("public_call_id"), str):
                continue
            automatic.append({
                "checkpoint_id": write.checkpoint_id, "turn_id": write.turn_id,
                "call_id": info["public_call_id"], "permission": write.permission,
                "target": info.get("public_file_path"), "created_at": write.created_at,
            })
        restored = {item.call_id for item in self.list_compensations(session_id)
                    if item.status == "reverted"}
        recorded = (getattr(resume, "session_id", None) == session_id
                    and isinstance(version, str) and bool(version)
                    and isinstance(prefix_hash, str) and bool(prefix_hash)
                    and isinstance(skills, list)
                    and all(isinstance(name, str) for name in skills))
        latest = self.call("latest_context", session_id)
        return {
            "latest_context": vars(latest) if latest else None,
            "project_context": {
                "agents_md_version": public_data(version, private_values) if recorded else None,
                "prefix_hash": public_data(prefix_hash, private_values) if recorded else None,
                "turn_id": turn.id if recorded else None,
                "selected_skills": public_data(skills, private_values) if recorded else None,
            },
            "session": self.public_session_row(row, resumable=resumable,
                                               active=active,
                                               private_values=private_values),
            "workspace_id": self.session_workspace_id(session_id),
            "resumable": bool(resumable),
            "active": bool(active),
            "turns": [public_turn(item, private_values) for item in self.turns(session_id)],
            "messages": [public_message(item, private_values)
                         for item in self.messages(session_id)],
            "automatic_writes": automatic,
            "tool_calls": [{**public_tool_call(item, private_values),
                            **({"reverted": True} if item.id in restored else {})}
                           for item in self.tool_history(session_id)],
            "events": [public_event(item, private_values)
                       for item in self.events(session_id, limit=MAX_PAGE)],
            "usage": public_usage(self.usage(session_id)),
        }


class PersistentTurnRecorder:
    """Persist one Web turn's model calls, messages, tool events and usage."""

    def __init__(self, state: WebState, session_id: str, run_id: str,
                 provider: str | None, model: str | None,
                 private_values: Sequence[str] = ()):
        self.state = state
        self.session_id = session_id
        self.run_id = run_id
        self.provider = provider
        self.model = model
        self.private_values = tuple(private_values)
        self.last_finish_reason = None
        self._finished = False

    def requirements(self):
        turn = self.state.find_turn(self.run_id)
        return self.state.call("load_requirements", self.session_id, version=turn.requirements_version)

    def blocked_context(self, snapshot):
        self.state.call("record_blocked_context", self.session_id, self.run_id, snapshot)

    def begin_model(self, snapshot=None):
        return self.state.call("begin_model", self.session_id, self.provider, self.model,
                               snapshot=snapshot)

    def fail_model(self, model_call_id: str) -> None:
        try:
            self.state.finish_model(model_call_id, None, "failed")
        except (ConflictError, StateError, NotFoundError):
            pass

    def record_response(self, response: ModelResponse, model_call_id: str) -> None:
        self.last_finish_reason = response.finish_reason
        # Project exactly once, at the durable write boundary.  Projecting here
        # and again in ``record_assistant_turn`` would feed the already-public
        # envelope back through the unverified-model path.
        if response.tool_calls:
            namespaced = replace(response, tool_calls=[
                replace(call, id=f"{self.run_id}:{call.id}")
                for call in response.tool_calls
            ])
            self.state.record_assistant_turn(
                self.session_id, namespaced, model_call_id=model_call_id,
                private_values=self.private_values)
            return
        self.state.append_message(self.session_id, "assistant", response.content or "",
                                  private_values=self.private_values)
        self.state.finish_model(model_call_id, response)

    def begin_call(self, call_id: str) -> None:
        self.state.dispatch_call(self.session_id, self.run_id, call_id)

    def finish_call(self, call_id: str, result: ToolResult) -> None:
        self.state.finish_call(self.session_id, self.run_id, call_id,
                               _public_result(result, self.private_values))

    def deny_call(self, call_id: str, message: str) -> None:
        self.state.finish_call(self.session_id, self.run_id, call_id,
                               ToolResult("denied",
                                          public_text(message, self.private_values), False))

    def finish(self, success: bool, error: str | None = None) -> None:
        if self._finished:
            return
        self._finished = True
        reason = self.last_finish_reason if success else (error or "turn_failed")
        public_reason = (public_text(str(reason), self.private_values)
                         if reason is not None else None)
        self.state.close_turn(self.session_id, self.run_id, success, public_reason)


class PersistentApprovalStore:
    """Parent Web approval queue backed by SQLite, with process-level resume ids."""

    def __init__(self, state: WebState, private_values_for_turn=None):
        self.state = state
        self._run_ids: dict[str, str] = {}
        # The owning turn's credential/endpoint are process-private.  The
        # approval row itself keeps only a public projection so a restart
        # cannot expose what only this process knew how to redact.
        self._private_values_for_turn = (private_values_for_turn
                                         or (lambda run_id: ()))

    def _values(self, run_id: str) -> tuple[str, ...]:
        merged: list[str] = []
        for value in self._private_values_for_turn(run_id) or ():
            if isinstance(value, str) and value and value not in merged:
                merged.append(value)
        return tuple(merged)

    def _stored_arguments(self, session_id, run_id, call_id, tool_name, arguments):
        """Reuse the call row's already redacted public projection."""

        stored_id = f"{run_id}:{call_id}"
        row = next((item for item in self.state.list_tool_calls(session_id)
                    if item.id == stored_id), None)
        if row is not None and row.tool_name == tool_name:
            return row.arguments
        return safe_tool_arguments(tool_name, arguments, self._values(run_id))

    def _to_process(self, row) -> ProcessApproval:
        return ProcessApproval(
            id=row.id,
            session_id=row.session_id,
            run_id=self._run_ids.get(row.id, ""),
            call_id=original_call_id(row.call_id, row.turn_id) or row.call_id,
            tool_name=row.tool_name,
            arguments=row.arguments,
            description=row.description,
            status=row.status,
            decided_by=row.decided_by,
            created_at=row.created_at,
            decided_at=row.decided_at,
            persisted=True,
        )

    def request(self, *, session_id, run_id, call_id, tool_name, arguments,
                description) -> ProcessApproval:
        # Persist only the public projection: the approval boundary compares it
        # with the tool-call row (which holds the same projection) and the live
        # engine keeps the raw arguments for execution.
        public_arguments = self._stored_arguments(
            session_id, run_id, call_id, tool_name, arguments)
        values = self._values(run_id)
        public_description = (public_text(description, values)
                              if description else description)
        row = self.state.record_approval_request(
            session_id, f"{run_id}:{call_id}", tool_name,
            public_arguments, public_description)
        self._run_ids[row.id] = run_id
        return self._to_process(row)

    def decide(self, approval_id, decision, *, actor):
        try:
            row = self.state.decide_approval(approval_id, decision, actor)
        except (ApprovalError, ConflictError, StateError):
            raise ApprovalConflict(approval_id) from None
        except NotFoundError:
            raise ApprovalNotFound(approval_id) from None
        return self._to_process(row)

    def close(self, approval_id, *, status, actor="system", reason=None):
        if status not in CLOSURES:
            raise ValueError("Unsupported approval close status")
        row = self.state.get_approval(approval_id)
        if row is None:
            raise ApprovalNotFound(approval_id)
        if row.status == status:
            return self._to_process(row)
        if row.status != PENDING:
            raise ApprovalConflict(approval_id)
        try:
            row = self.state.close_approval(approval_id, status, actor=actor, reason=reason)
        except (ApprovalError, ConflictError, StateError):
            raise ApprovalConflict(approval_id) from None
        except NotFoundError:
            raise ApprovalNotFound(approval_id) from None
        return self._to_process(row)

    def get(self, approval_id):
        row = self.state.get_approval(approval_id)
        return self._to_process(row) if row is not None else None

    def find_for_call(self, call_id):
        return None

    def list_all(self, session_id=None):
        return [self._to_process(row) for row in self.state.list_approvals(session_id)]

    def list_pending(self, session_id=None):
        return [self._to_process(row) for row in self.state.list_approvals(
            session_id, pending_only=True)]

    def session_exists(self, session_id):
        return self.state.load_session(session_id) is not None

    def record_audit(self, *, action, actor, session_id=None, detail=None):
        row = self.state.record_audit(action=action, actor=actor,
                                      session_id=session_id, detail=detail)
        return ProcessAudit(id=row.id, session_id=row.session_id, actor=row.actor,
                            action=row.action, detail=row.detail,
                            created_at=row.created_at)

    def list_audits(self, session_id=None, *, limit=100):
        return [ProcessAudit(id=row.id, session_id=row.session_id, actor=row.actor,
                             action=row.action, detail=row.detail,
                             created_at=row.created_at)
                for row in self.state.list_audits(session_id, limit=limit)]


class SqliteSubagentRunStore:
    """``SubagentRunStore`` shape over the persisted ``subagent_runs`` table."""

    def __init__(self, state: WebState, private_values_for=None,
                 private_values_for_turn=None):
        self.state = state
        # The parent run's credential and endpoint are process-private.  They
        # are applied at this write boundary so a restart cannot expose a value
        # that only the owning process knew how to redact.
        self._private_values_for = private_values_for or (lambda session_id: ())
        self._private_values_for_turn = (private_values_for_turn
                                         or (lambda run_id: ()))

    @staticmethod
    def _parent_run_id(context_json):
        try:
            parsed = json.loads(context_json) if context_json else {}
        except (TypeError, ValueError):
            return None
        if isinstance(parsed, dict):
            return parsed.get("parent_run_id")
        return None

    def _values(self, session_id, parent_run_id=None):
        """Session values plus the values locked by the owning parent turn."""

        values = list(self._private_values_for(session_id) or ())
        if parent_run_id:
            values.extend(self._private_values_for_turn(parent_run_id) or ())
        merged: list[str] = []
        for value in values:
            if isinstance(value, str) and value and value not in merged:
                merged.append(value)
        return tuple(merged)

    def _redact_json(self, session_id, text, parent_run_id=None):
        if text is None:
            return None
        values = self._values(session_id, parent_run_id)
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return public_text(str(text), values)
        return json.dumps(public_data(parsed, values), ensure_ascii=False)

    @staticmethod
    def _wrap(row):
        return ProcessSubagentRun(
            id=row.id,
            session_id=row.session_id,
            parent_task_id=row.parent_task_id,
            status=row.status,
            context_json=row.context_json,
            result_json=row.result_json,
            created_at=row.created_at,
            updated_at=getattr(row, "finished_at", None) or row.created_at,
        )

    def tool_event(self, run_id, call_id, name, status):
        self.state.call("subagent_tool_event", run_id, call_id, name, status)

    def save_run(self, run_id, session_id, *, parent_task_id=None, status="running",
                 context_json=None):
        parent_run_id = self._parent_run_id(context_json)
        return self._wrap(self.state.save_run(
            run_id, session_id, parent_task_id=parent_task_id, status=status,
            context_json=self._redact_json(session_id, context_json, parent_run_id)))

    def update_run(self, run_id, *, status, result_json=None):
        row = self.state.load_run(run_id)
        session_id = row.session_id if row is not None else None
        parent_run_id = self._parent_run_id(row.context_json) if row is not None else None
        return self._wrap(self.state.update_run(
            run_id, status=status,
            result_json=self._redact_json(session_id, result_json, parent_run_id)))

    def load_run(self, run_id):
        row = self.state.load_run(run_id)
        return self._wrap(row) if row is not None else None

    def list_runs(self, session_id=None):
        return [self._wrap(row) for row in self.state.list_runs(session_id)]

    def list_for_parent(self, parent_run_id):
        return [row for row in self.list_runs() if row.parent_run_id == parent_run_id]


__all__ = [
    "DispatchConflict",
    "OPEN_TURN_STATUSES",
    "PersistentApprovalStore",
    "PersistentTurnRecorder",
    "SqliteSubagentRunStore",
    "WebState",
    "default_database_path",
    "original_call_id",
    "public_event",
    "public_message",
    "public_session",
    "public_tool_arguments",
    "public_tool_call",
    "public_turn",
    "public_usage",
    "safe_tool_arguments",
    "stored_public_arguments",
]

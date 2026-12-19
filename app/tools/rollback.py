"""SQLite-backed checkpoints and provable file-write compensation.

Design boundaries
-----------------

* A checkpoint is a message-sequence boundary.  A write that starts after the
  checkpoint is part of its compensation set; read-only tools, pending
  approvals and denied calls never create a compensation row.
* Before the filesystem tool runs, ``prepare_write`` commits **both** the
  checkpoint and a ``prepared`` compensation row.  The row records the target,
  the pre-write version and the expected content hash.  It deliberately does
  not store file content.
* After the tool returns, ``record_result`` stores the tool's backend-only
  compensation receipt (which may contain pre-write bytes) in SQLite.  The
  receipt is never projected by the Web API.
* If the process dies between those two steps, startup reconciliation compares
  the current target with the pre-write version.  An unchanged target is
  ``not_applied``; anything else is ``unknown`` and is never executed or
  retried automatically.
* Rollback selects the same compensation rows for preview and execution, walks
  them in reverse order, re-checks every target against the receipt before
  writing, and records one ``rollback_actions`` row per item.  A repeated
  rollback records skips for already-reverted items instead of compensating
  twice.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from dataclasses import dataclass
from os.path import normcase
from threading import RLock
from uuid import uuid4

from app.common.security import redact
from app.tools.file_diff import build_file_diff
from app.tools.file_write import FileWrite, _snapshot, workspace_identifier
from app.tools.workspace import Workspace

REVERSIBLE_TOOLS = frozenset({"write_file"})


class CheckpointError(Exception):
    """Base class for checkpoint/rollback request failures."""


class CheckpointNotFound(CheckpointError):
    def __init__(self, checkpoint_id):
        super().__init__(f"checkpoint {checkpoint_id} not found")
        self.checkpoint_id = checkpoint_id


class CheckpointConflict(CheckpointError):
    def __init__(self, code, message=None):
        super().__init__(message or code)
        self.code = code


class RollbackBusy(CheckpointConflict):
    def __init__(self, message="a workspace target is busy"):
        super().__init__("rollback_busy", message)


class WriteCheckpointError(Exception):
    """The write must not start because its recovery record could not be saved."""

    def __init__(self, code, message=None):
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class RollbackPlanItem:
    """One compensation candidate; public shape, never a receipt."""

    compensation_id: str
    call_id: str
    tool_name: str
    file_path: str | None
    action: str | None
    status: str
    code: str | None = None
    receipt: str | None = None


_HEX = frozenset("0123456789abcdef")


def _display_call_id(call_id):
    """Strip the internal 32-hex run prefix for public summaries."""
    if isinstance(call_id, str) and len(call_id) > 33 and call_id[32] == ":":
        head = call_id[:32]
        if all(char in _HEX for char in head):
            return call_id[33:]
    return call_id


def _loads(value):
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value) if value else None
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


class RollbackManager:
    """Checkpoint creation, preview and reverse-order compensation."""

    def __init__(
        self,
        storage,
        workspace,
        *,
        workspace_for=None,
        claims=None,
        text_for=None,
        audit_sink=None,
        claim_timeout: float = 5.0,
    ):
        self.storage = storage
        self.workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
        # Kept for compatibility only: session writes/rollbacks always resolve
        # the owning session's canonical directory and never fall back to the
        # launch root.
        self.writer = FileWrite(self.workspace)
        self._workspace_for = workspace_for
        self.claims = claims
        self._text_for = text_for or (lambda session_id, value: redact(str(value)))
        self._audit_sink = audit_sink
        self._claim_timeout = claim_timeout
        self._lock = RLock()

    # --- session workspace binding ------------------------------------
    def _resolve_workspace(self, session_id, workspace=None):
        if workspace is not None:
            try:
                return workspace if isinstance(workspace, Workspace) else Workspace(workspace)
            except (OSError, TypeError, ValueError):
                return None
        if self._workspace_for is not None:
            try:
                resolved = self._workspace_for(session_id)
            except Exception:  # noqa: BLE001 - unavailable stays unavailable
                return None
            if isinstance(resolved, Workspace):
                return resolved
            if not resolved:
                return None
            try:
                return Workspace(resolved)
            except (OSError, TypeError, ValueError):
                return None
        resolver = getattr(self.storage, "session_directory", None)
        if not callable(resolver):
            return None
        try:
            directory = resolver(session_id)
        except Exception:  # noqa: BLE001 - never fall back to the launch root
            return None
        if not directory:
            return None
        try:
            return Workspace(directory)
        except (OSError, TypeError, ValueError):
            return None

    def _writer_for(self, session_id, workspace=None):
        target = self._resolve_workspace(session_id, workspace)
        return FileWrite(target) if target is not None else None

    def _row_writer(self, row):
        session_id = getattr(row, "session_id", None)
        if not session_id:
            return None
        return self._writer_for(session_id)

    # --- public projections -------------------------------------------
    def _text(self, session_id, value, run_id=None):
        if value is None:
            return None
        try:
            if run_id is not None:
                return self._text_for(session_id, str(value), run_id=run_id)
            return self._text_for(session_id, str(value))
        except TypeError:
            try:
                return self._text_for(session_id, str(value))
            except Exception:  # noqa: BLE001 - a redactor failure must not leak
                return "[REDACTED]"
        except Exception:  # noqa: BLE001 - a redactor failure must not leak
            return "[REDACTED]"

    @staticmethod
    def _detail(row):
        detail = _loads(getattr(row, "detail", None)) or {}
        return detail

    @staticmethod
    def _state(row):
        return _loads(getattr(row, "state_json", None)) or {}

    def _stored_public_call_id(self, row):
        """The persisted, server-safe call identifier; legacy rows have none."""

        if row is None:
            return None
        detail = self._detail(row)
        value = detail.get("public_call_id")
        if isinstance(value, str) and value:
            return value
        state = self._state(row)
        value = state.get("public_call_id")
        if isinstance(value, str) and value:
            return value
        return None

    def _public_call_id(self, row):
        """Never fall back to the raw model call id."""

        value = self._stored_public_call_id(row)
        if value:
            return value
        row_id = getattr(row, "id", None)
        return row_id if isinstance(row_id, str) and row_id else None

    def _public_path(self, row):
        """The persisted, server-redacted path; legacy rows hide it."""

        detail = self._detail(row)
        if "public_file_path" in detail:
            value = detail.get("public_file_path")
            return value if isinstance(value, str) and value else None
        state = self._state(row)
        if "public_target" in state:
            value = state.get("public_target")
            return value if isinstance(value, str) and value else None
        return None

    def _merge_public(self, row, detail):
        """Keep a safe public path in backend detail and drop legacy raw paths."""

        merged = dict(detail or {})
        merged.pop("file_path", None)
        public = self._public_path(row)
        if public is not None:
            merged["public_file_path"] = public
        else:
            merged.pop("public_file_path", None)
        public_call_id = self._stored_public_call_id(row)
        if public_call_id is not None:
            merged["public_call_id"] = public_call_id
        else:
            merged.pop("public_call_id", None)
        return merged

    def checkpoint_view(self, row):
        state = self._state(row)
        public_call_id = state.get("public_call_id")
        if not isinstance(public_call_id, str) or not public_call_id:
            public_call_id = None
        kind = state.get("kind") or "checkpoint"
        if kind == "write":
            target = state.get("public_target")
            if not isinstance(target, str) or not target:
                target = None
            # A legacy write row without a persisted safe path hides both the
            # target and the description that may embed it.
            description = row.description if target is not None else None
        else:
            target = None
            description = (self._text(row.session_id, row.description)
                           if row.description else None)
        return {
            "id": row.id,
            "session_id": row.session_id,
            "seq": row.seq,
            "context_snapshot_id": getattr(row, "context_snapshot_id", None),
            "description": description,
            "created_at": row.created_at,
            "kind": kind,
            "phase": getattr(row, "next_phase", None),
            "target": target,
            **({"before_exists": state["before_exists"]}
               if kind == "write" and isinstance(state.get("before_exists"), bool) else {}),
            "call_id": public_call_id,
            "tool_name": state.get("tool_name"),
        }

    def list_checkpoints(self, session_id):
        writes = self.storage.list_compensations(session_id)
        restored = {item.checkpoint_id for item in writes if item.status == "reverted"}
        used = {action.checkpoint_id for action in self.storage.list_rollback_actions(session_id)
                if action.status == "reverted"}
        points = []
        for row in self.storage.list_checkpoints(session_id):
            point = self.checkpoint_view(row)
            if row.id in restored or (
                    row.id in used and point["kind"] == "manual"
                    and all(item.status in {"reverted", "not_applied"}
                            for item in self._selection(row, writes))):
                point["archived"] = True
            points.append(point)
        return points

    def create_checkpoint(self, session_id, description=None, *, actor=None):
        row = self.storage.load_session(session_id)
        if row is None:
            raise CheckpointNotFound(session_id)
        description = self._text(session_id, description) if description else None
        checkpoint_row = self.storage.save_checkpoint(
            session_id,
            seq=self.storage.latest_message_seq(session_id),
            state_json=json.dumps({"kind": "manual"}, ensure_ascii=False),
            description=description,
        )
        return self.checkpoint_view(checkpoint_row)

    # --- write-before / write-after ledger ----------------------------
    def prepare_write(self, session_id, *, run_id, call_id, tool_name, arguments,
                      workspace=None):
        """Persist a checkpoint + prepared recovery row before a write runs."""
        if tool_name not in REVERSIBLE_TOOLS:
            return None
        if not isinstance(arguments, dict):
            raise WriteCheckpointError("invalid_write_arguments")
        file_path = arguments.get("file_path")
        content = arguments.get("content")
        if not isinstance(file_path, str) or not file_path:
            raise WriteCheckpointError("invalid_write_arguments")
        if not isinstance(content, str):
            raise WriteCheckpointError("invalid_write_arguments")
        writer = self._writer_for(session_id, workspace)
        if writer is None:
            raise WriteCheckpointError("session_workspace_unavailable")
        prepared = writer.prepare(file_path)
        if prepared.status != "success" or not isinstance(prepared.data, dict):
            raise WriteCheckpointError("write_target_unavailable")
        target = prepared.data.get("file_path")
        if not isinstance(target, str) or not target:
            raise WriteCheckpointError("write_target_unavailable")
        before_version = prepared.data.get("version")
        public_target = self._text(session_id, target, run_id=run_id)
        if not isinstance(public_target, str) or not public_target:
            public_target = "[REDACTED]"
        compensation_id = uuid4().hex
        display_call_id = _display_call_id(call_id)
        if isinstance(display_call_id, str) and display_call_id:
            redacted_call_id = self._text(session_id, display_call_id, run_id=run_id)
            public_call_id = (display_call_id
                              if redacted_call_id == display_call_id
                              else compensation_id)
        else:
            public_call_id = compensation_id
        state = {
            "kind": "write",
            "call_id": call_id,
            "public_call_id": public_call_id,
            "tool_name": tool_name,
            "target": target,
            "public_target": public_target,
            "before_version": before_version,
            "before_exists": prepared.data.get("exists"),
            "expected_content_hash": hashlib.sha256(
                content.encode("utf-8")).hexdigest(),
        }
        description = f"before write {public_target}"
        try:
            _, compensation = self.storage.start_write(
                session_id,
                compensation_id=compensation_id,
                run_id=run_id,
                call_id=call_id,
                tool_name=tool_name,
                target=target,
                pre_version=before_version,
                state_json=json.dumps(state, ensure_ascii=False),
                description=description,
                detail=json.dumps({"public_file_path": public_target,
                                   "public_call_id": public_call_id},
                                  ensure_ascii=False),
            )
        except Exception as error:  # noqa: BLE001 - never write without a ledger row
            raise WriteCheckpointError("checkpoint_unavailable") from error
        return compensation.id

    def record_result(self, compensation_id, result, *, workspace=None):
        """Persist the receipt / non-applied outcome of one prepared write."""
        if not compensation_id:
            return None
        row = None
        try:
            row = self.storage.load_compensation(compensation_id)
        except Exception:  # noqa: BLE001 - fall through to a conservative outcome
            row = None
        session_id = getattr(row, "session_id", None) if row is not None else None
        existing = self._merge_public(row, {}) if row is not None else {}
        public_path = existing.get("public_file_path")
        writer = (self._writer_for(session_id, workspace)
                  if session_id else None)
        receipt = getattr(result, "receipt", None)
        data = result.data if isinstance(result.data, dict) else {}
        if result.status == "success" and receipt:
            if writer is None:
                status = "unknown"
                detail = {"code": "workspace_unavailable"}
            else:
                preview = writer.preview_rollback(receipt)
                if preview.status == "success" and isinstance(preview.data, dict):
                    # Never derive the public path from the raw receipt when a
                    # legacy row lacks the persisted safe field; it stays hidden.
                    detail = {"action": preview.data.get("action")}
                else:
                    code = (preview.data.get("code")
                            if isinstance(preview.data, dict) else "unverified_write")
                    detail = {"code": code or "unverified_write"}
                status = "applied"
        elif result.status == "success":
            status = "unknown"
            detail = {"code": "missing_receipt"}
        else:
            status, detail = self._failed_result_status(
                compensation_id, data.get("code") or "write_not_applied")
        detail = self._merge_public(row, detail)
        if public_path:
            detail["public_file_path"] = public_path
        diff_source = getattr(result, "diff_source", None)
        if status == "applied" and diff_source is not None:
            run_id = getattr(row, "run_id", None)
            detail["file_change"] = build_file_diff(
                *diff_source, redact_text=lambda text: self._text(session_id, text, run_id))
        try:
            return self.storage.finish_write(
                compensation_id, status=status, receipt=receipt,
                detail=json.dumps(detail, ensure_ascii=False))
        except Exception:  # noqa: BLE001 - reconciliation classifies a crash
            return None

    def _failed_result_status(self, compensation_id, code):
        """A failed tool call is only ``not_applied`` if the file is unchanged."""
        try:
            row = self.storage.load_compensation(compensation_id)
        except Exception:  # noqa: BLE001 - cannot inspect means do not claim success
            return "unknown", {"code": "unverified_write"}
        if row is None:
            return "unknown", {"code": "unverified_write"}
        existing = self._merge_public(row, {})
        writer = self._row_writer(row)
        target = getattr(row, "target", None)
        if writer is None:
            detail = {"code": "workspace_unavailable"}
            detail.update(existing)
            return "unknown", detail
        if not isinstance(target, str) or not target:
            detail = {"code": "unverified_write"}
            detail.update(existing)
            return "unknown", detail
        prepared = writer.prepare(target)
        if prepared.status == "success" and isinstance(prepared.data, dict):
            if prepared.data.get("version") == getattr(row, "pre_version", None):
                detail = {"code": code}
                detail.update(existing)
                return "not_applied", detail
        detail = {"code": "unverified_write"}
        detail.update(existing)
        return "unknown", detail

    def reconcile(self):
        """Classify write-before rows and settle open rollback attempts."""
        for row in self.storage.list_prepared_compensations():
            try:
                status, detail, receipt = self._reconcile_row(row)
                detail = self._merge_public(row, detail)
                self.storage.finish_write(
                    row.id, status=status, receipt=receipt,
                    detail=json.dumps(detail, ensure_ascii=False))
            except Exception:  # noqa: BLE001 - best effort at startup
                continue
        self._reconcile_attempts()

    def _reconcile_row(self, row):
        state = self._state(row)
        target = state.get("target") or getattr(row, "target", None)
        before_version = state.get("before_version") or getattr(row, "pre_version", None)
        writer = self._row_writer(row)
        if writer is None:
            return "unknown", {"code": "workspace_unavailable"}, None
        if not isinstance(target, str) or not target:
            return "unknown", {"code": "target_unavailable"}, None
        prepared = writer.prepare(target)
        if prepared.status != "success" or not isinstance(prepared.data, dict):
            return "unknown", {"code": "target_unavailable"}, None
        current = prepared.data.get("version")
        if current == before_version:
            return "not_applied", {"code": "not_applied"}, None
        # The file changed.  If the tool result was committed before the crash
        # its receipt proves this write; otherwise the result is unknown and is
        # never executed or retried automatically.
        receipt = None
        getter = getattr(self.storage, "get_receipt", None)
        if callable(getter):
            try:
                receipt = getter(row.call_id)
            except Exception:  # noqa: BLE001 - absence means unknown
                receipt = None
        if receipt:
            preview = writer.preview_rollback(receipt)
            if preview.status == "success" and isinstance(preview.data, dict):
                return "applied", {
                    "action": preview.data.get("action"),
                }, receipt
            code = (preview.data.get("code")
                    if isinstance(preview.data, dict) else "unverified_write")
            if code != "invalid_receipt":
                # The write is provable; an external edit simply forces the
                # later rollback to report a conflict instead of overwriting.
                return "applied", {"code": code or "rollback_conflict"}, receipt
        return "unknown", {"code": "unverified_write"}, None

    # --- interrupted rollback attempts --------------------------------
    @staticmethod
    def _matches_before(current, before):
        if before is None:
            return current is None
        return current is not None and (
            current.data, current.mode, current.modified_ns
        ) == (before.data, before.mode, before.modified_ns)

    def _action_detail(self, action, status, code):
        try:
            parsed = _loads(getattr(action, "detail", None)) or {}
        except Exception:  # noqa: BLE001
            parsed = {}
        detail = dict(parsed)
        detail["action_id"] = getattr(action, "id", None)
        if getattr(action, "compensation_id", None):
            detail["compensation_id"] = action.compensation_id
        detail["status"] = status
        detail["code"] = code
        return detail

    def _finish_action(self, action_id, *, status, code=None, detail=None):
        finisher = getattr(self.storage, "finish_rollback_action", None)
        if not callable(finisher):
            return None
        return finisher(action_id, status=status, code=code, detail=detail)

    def _reconcile_attempt(self, action):
        """Resolve one persisted compensation attempt without touching files."""

        compensation_id = getattr(action, "compensation_id", None)
        if not compensation_id:
            return "unknown"
        try:
            row = self.storage.load_compensation(compensation_id)
        except Exception:  # noqa: BLE001
            return "unknown"
        if row is None:
            return "unknown"
        if getattr(row, "status", None) == "reverted":
            detail = self._action_detail(action, "reverted", None)
            try:
                self._finish_action(action.id, status="reverted", code=None,
                                    detail=json.dumps(detail, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                pass
            return "reverted"
        if getattr(row, "status", None) != "applied":
            return "unknown"
        receipt = self._receipt(row)
        writer = self._row_writer(row)
        if not receipt or writer is None:
            return "unknown"
        try:
            path, before, written = writer._read_receipt(receipt)
            current = _snapshot(path)
        except Exception:  # noqa: BLE001 - leave the attempt open and unknown
            return "unknown"
        if self._matches_before(current, before):
            detail = self._merge_public(row, self._detail(row))
            detail["reverted"] = True
            try:
                self.storage.finish_write(
                    compensation_id, status="reverted",
                    detail=json.dumps(detail, ensure_ascii=False))
            except Exception:  # noqa: BLE001 - retry can conclude later
                return "unknown"
            return "reverted"
        if current is not None and current.fingerprint() == written:
            # The previous attempt never changed the file; it stays applied and
            # a later rollback may safely try again.
            code = "rollback_interrupted"
            detail = self._action_detail(action, "failed", code)
            try:
                self._finish_action(action.id, status="failed", code=code,
                                    detail=json.dumps(detail, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                pass
            return "retryable"
        # External modification after an unconfirmed attempt: keep unknown and
        # never overwrite.
        if (getattr(action, "status", None) != "unknown"
                or getattr(action, "code", None) != "rollback_unverified"):
            code = "rollback_unverified"
            detail = self._action_detail(action, "unknown", code)
            try:
                self._finish_action(action.id, status="unknown", code=code,
                                    detail=json.dumps(detail, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                pass
        return "unknown"

    def _reconcile_attempts(self, session_id=None):
        lister = getattr(self.storage, "list_open_rollback_actions", None)
        if not callable(lister):
            return
        try:
            attempts = lister()
        except Exception:  # noqa: BLE001 - history stays available
            return
        for action in attempts:
            if session_id is not None and getattr(action, "session_id", None) != session_id:
                continue
            try:
                self._reconcile_attempt(action)
            except Exception:  # noqa: BLE001 - one failed row must not block others
                continue

    def _open_attempt(self, row):
        compensation_id = getattr(row, "id", None)
        if not compensation_id:
            return None
        getter = getattr(self.storage, "open_rollback_action", None)
        if callable(getter):
            try:
                return getter(compensation_id)
            except Exception:  # noqa: BLE001
                return None
        return None

    # --- checkpoint ownership and selection ---------------------------
    def _checkpoint(self, session_id, checkpoint_id):
        row = self.storage.load_checkpoint(checkpoint_id)
        if row is None:
            raise CheckpointNotFound(checkpoint_id)
        if row.session_id != session_id:
            raise CheckpointConflict(
                "checkpoint_session_mismatch",
                "checkpoint belongs to another session",
            )
        return row

    def _selection(self, checkpoint, writes=None):
        selected = []
        boundary_event = getattr(checkpoint, "event_seq", None)
        for row in writes if writes is not None else self.storage.list_compensations(checkpoint.session_id):
            if row.checkpoint_id == checkpoint.id:
                selected.append(row)
                continue
            write_event = getattr(row, "checkpoint_event_seq", None)
            if (isinstance(write_event, int) and write_event > 0
                    and isinstance(boundary_event, int) and boundary_event > 0):
                if write_event > boundary_event:
                    selected.append(row)
                continue
            # Legacy rows without event order require a strict advance in at
            # least one of the old boundary fields, with neither going back.
            if (all(isinstance(value, int) for value in (
                    row.seq, checkpoint.seq, row.created_at, checkpoint.created_at))
                    and row.seq >= checkpoint.seq
                    and row.created_at >= checkpoint.created_at
                    and (row.seq > checkpoint.seq or row.created_at > checkpoint.created_at)):
                selected.append(row)
        return selected

    def _receipt(self, row):
        receipt = getattr(row, "receipt", None)
        if receipt:
            return receipt
        getter = getattr(self.storage, "get_receipt", None)
        if callable(getter):
            try:
                return getter(row.call_id)
            except Exception:  # noqa: BLE001 - missing receipt means unknown
                return None
        return None

    def _plan_item(self, row) -> RollbackPlanItem:
        detail = self._detail(row)
        file_path = self._public_path(row)
        call_id = self._public_call_id(row)
        action = detail.get("action")
        code = detail.get("code")
        status = getattr(row, "status", None)
        if status == "reverted":
            return RollbackPlanItem(row.id, call_id, row.tool_name,
                                    file_path, action, "skipped", "already_reverted")
        if status == "prepared":
            return RollbackPlanItem(row.id, call_id, row.tool_name,
                                    file_path, action, "unknown", "unverified_write")
        if status in {"not_applied", "failed"}:
            return RollbackPlanItem(row.id, call_id, row.tool_name,
                                    file_path, action, "not_applied",
                                    code or "write_not_applied")
        if status != "applied":
            return RollbackPlanItem(row.id, call_id, row.tool_name,
                                    file_path, action, "unknown",
                                    code or "unverified_write")
        attempt = self._open_attempt(row)
        if attempt is not None:
            attempt_code = (getattr(attempt, "code", None)
                            or "rollback_unverified")
            return RollbackPlanItem(row.id, call_id, row.tool_name,
                                    file_path, action, "unknown",
                                    attempt_code, self._receipt(row))
        receipt = self._receipt(row)
        if not receipt:
            return RollbackPlanItem(row.id, call_id, row.tool_name,
                                    file_path, action, "unknown", "missing_receipt")
        writer = self._row_writer(row)
        if writer is None:
            return RollbackPlanItem(row.id, call_id, row.tool_name,
                                    file_path, action, "unavailable",
                                    "workspace_unavailable", receipt)
        preview = writer.preview_rollback(receipt)
        if preview.status == "success" and isinstance(preview.data, dict):
            return RollbackPlanItem(
                row.id, call_id, row.tool_name,
                file_path,
                preview.data.get("action") or action,
                "ready", None, receipt,
            )
        preview_code = (preview.data.get("code")
                        if isinstance(preview.data, dict) else "rollback_unavailable")
        if preview_code == "rollback_conflict":
            return RollbackPlanItem(row.id, call_id, row.tool_name,
                                    file_path, action, "conflict", preview_code, receipt)
        if preview_code == "invalid_receipt":
            return RollbackPlanItem(row.id, call_id, row.tool_name,
                                    file_path, action, "failed", preview_code, receipt)
        return RollbackPlanItem(row.id, call_id, row.tool_name,
                                file_path, action, "unavailable", preview_code, receipt)

    def _public_item(self, item: RollbackPlanItem, row=None):
        public = {
            "compensation_id": item.compensation_id,
            "call_id": item.call_id,
            "tool_name": item.tool_name,
            "file_path": item.file_path,
            "action": item.action,
            "status": item.status,
            "code": item.code,
        }
        if row is not None and "file_change" in self._detail(row):
            public["has_file_change"] = True
        return public

    def file_change(self, session_id, compensation_id):
        """Read the saved diff for a write belonging to this session."""
        row = self.storage.load_compensation(compensation_id)
        if row is None or row.session_id != session_id:
            return None
        change = self._detail(row).get("file_change")
        if change is None:
            return None
        return {**change, "file_path": self._public_path(row) or "目标未公开"}

    # --- preview / execute -------------------------------------------
    def _chain_plan(self, rows):
        """Preview a reverse compensation chain, not each file in isolation.

        Two writes to the same file are only both reversible when the newest
        receipt still matches the disk and the older receipt matches the
        newest receipt's pre-write version.  The expected version therefore
        moves backwards after each ready item; a conflict breaks the rest of
        that target's chain.
        """

        expected = {}
        unavailable = set()
        plan = []
        for row in reversed(rows):
            if getattr(row, "status", None) != "applied":
                plan.append(self._plan_item(row))
                continue
            detail = self._detail(row)
            file_path = self._public_path(row)
            call_id = self._public_call_id(row)
            action = detail.get("action")
            attempt = self._open_attempt(row)
            if attempt is not None:
                plan.append(RollbackPlanItem(
                    row.id, call_id, row.tool_name, file_path, action,
                    "unknown", getattr(attempt, "code", None) or "rollback_unverified",
                    self._receipt(row)))
                continue
            receipt = self._receipt(row)
            if not receipt:
                plan.append(RollbackPlanItem(
                    row.id, call_id, row.tool_name, file_path, action,
                    "unknown", "missing_receipt"))
                continue
            writer = self._row_writer(row)
            if writer is None:
                plan.append(RollbackPlanItem(
                    row.id, call_id, row.tool_name, file_path, action,
                    "unavailable", "workspace_unavailable", receipt))
                continue
            try:
                path, before, written = writer._read_receipt(receipt)
            except Exception:  # noqa: BLE001 - unreadable receipt is a conflict
                plan.append(RollbackPlanItem(
                    row.id, call_id, row.tool_name, file_path,
                    action, "conflict", "rollback_conflict", receipt))
                continue
            key = normcase(str(path))
            if key in unavailable:
                plan.append(RollbackPlanItem(
                    row.id, call_id, row.tool_name, file_path,
                    action, "conflict", "rollback_conflict", receipt))
                continue
            if key not in expected:
                try:
                    current = _snapshot(path)
                except Exception:  # noqa: BLE001 - target cannot be inspected safely
                    unavailable.add(key)
                    plan.append(RollbackPlanItem(
                        row.id, call_id, row.tool_name, file_path,
                        action, "unavailable", "rollback_unavailable", receipt))
                    continue
                expected[key] = current.fingerprint() if current is not None else None
            if expected[key] != written:
                plan.append(RollbackPlanItem(
                    row.id, call_id, row.tool_name, file_path,
                    action, "conflict", "rollback_conflict", receipt))
                continue
            expected[key] = before.fingerprint() if before is not None else None
            plan.append(RollbackPlanItem(
                row.id, call_id, row.tool_name, file_path, action,
                "ready", None, receipt))
        return plan

    @staticmethod
    def _plan_id(session_id, checkpoint_id, items):
        # Bind the confirmation to the ordered public plan without exposing receipts.
        payload = json.dumps([session_id, checkpoint_id, items],
                             sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def preview(self, session_id, checkpoint_id):
        with self._lock:
            checkpoint = self._checkpoint(session_id, checkpoint_id)
            self._reconcile_attempts(session_id=session_id)
            rows = self._selection(checkpoint)
            plan = self._chain_plan(rows)
            items = [self._public_item(item, row) for item, row in zip(plan, reversed(rows), strict=True)]
            counts = self._counts(plan)
            return {
                "checkpoint": self.checkpoint_view(checkpoint),
                "items": items,
                "plan_id": self._plan_id(session_id, checkpoint_id, items),
                "reverted": [],
                "failed": [],
                "skipped": [],
                "counts": counts,
                "can_execute": counts["ready"] > 0,
                "ok": True,
            }

    def _record_action(self, action_id, session_id, checkpoint, rollback_id,
                       item, *, status, code, detail):
        self.storage.record_rollback_action(
            action_id,
            session_id=session_id,
            checkpoint_id=checkpoint.id,
            rollback_id=rollback_id,
            compensation_id=item.compensation_id,
            call_id=item.call_id,
            tool_name=item.tool_name,
            target=item.file_path,
            status=status,
            code=code,
            detail=json.dumps(detail, ensure_ascii=False),
        )

    def _safe_record(self, action_id, session_id, checkpoint, rollback_id,
                     item, status, code, public):
        try:
            self._record_action(action_id, session_id, checkpoint, rollback_id,
                                item, status=status, code=code, detail=public)
        except Exception:  # noqa: BLE001 - keep the remaining compensations going
            pass

    def execute(self, session_id, checkpoint_id, *, actor="web-user", plan_id=None):
        with self._lock:
            checkpoint = self._checkpoint(session_id, checkpoint_id)
            if plan_id is None:
                self._reconcile_attempts(session_id=session_id)
            rows = self._selection(checkpoint)
            confirmed = {}
            if plan_id is not None:
                # Validate without reconciling: rejecting stale consent must not
                # change the ledger, including any existing open attempts.
                plan = self._chain_plan(rows)
                items = [self._public_item(item, row) for item, row in zip(plan, reversed(rows), strict=True)]
                if plan_id != self._plan_id(session_id, checkpoint_id, items):
                    raise CheckpointConflict("rollback_plan_changed")
                confirmed = {item.compensation_id: item for item in plan}
            rollback_id = uuid4().hex
            reverted, failed, skipped, results = [], [], [], []
            for row in reversed(rows):
                # Re-check approved writes at their turn, after newer writes
                # have been compensated. Never promote a non-ready item.
                item = confirmed.get(row.id)
                if item is None or item.status == "ready":
                    item = self._plan_item(row)
                action_id = uuid4().hex
                status, code = item.status, item.code
                public = self._public_item(item, row)
                public.update({"action_id": action_id, "status": status, "code": code})
                if item.status == "ready":
                    attempt = dict(public)
                    attempt.update({"status": "attempting", "code": None})
                    attempted = False
                    try:
                        self._record_action(
                            action_id, session_id, checkpoint, rollback_id, item,
                            status="attempting", code=None, detail=attempt)
                        attempted = True
                    except Exception:  # noqa: BLE001 - never touch disk without a ledger
                        status, code = "failed", "rollback_ledger_unavailable"
                        public.update({"status": status, "code": code})
                    if attempted:
                        status, code = self._compensate(item, row)
                        public.update({"status": status, "code": code})
                        if status != "reverted":
                            action_status = "unknown" if status == "unknown" else "failed"
                            try:
                                self._finish_action(
                                    action_id, status=action_status, code=code,
                                    detail=json.dumps(public, ensure_ascii=False))
                            except Exception:  # noqa: BLE001 - attempt row stays open
                                pass
                else:
                    if item.status == "conflict":
                        status, code = "failed", "rollback_conflict"
                    elif item.status == "failed":
                        status = "failed"
                    elif item.status == "unknown":
                        # An unconfirmed write stays unknown: it is never
                        # compensated and never reported as a safe skip.
                        status = "unknown"
                    elif item.status == "unavailable":
                        status = "failed"
                        code = code or "rollback_unavailable"
                    elif item.status in {"not_applied", "skipped"}:
                        status = "skipped"
                    else:
                        status = "unknown"
                        code = code or "unverified_write"
                    public.update({"status": status, "code": code})
                    self._safe_record(action_id, session_id, checkpoint, rollback_id,
                                      item, status, code, public)

                results.append(public)
                if status == "reverted":
                    reverted.append(public)
                elif status in {"failed", "unknown"}:
                    failed.append(public)
                else:
                    skipped.append(public)

            counts = {"reverted": len(reverted), "failed": len(failed),
                      "skipped": len(skipped), "ready": 0}
            summary = {
                "rollback_id": rollback_id,
                "session_id": session_id,
                "checkpoint": self.checkpoint_view(checkpoint),
                "counts": counts,
                "results": results,
                "reverted": [item["call_id"] for item in reverted],
                "failed": [[item["call_id"], item["code"]] for item in failed],
                "skipped": [[item["call_id"], item["code"]] for item in skipped],
                "ok": not failed,
            }
            self._audit(session_id, actor, checkpoint, rollback_id, summary)
            return summary

    def _compensate(self, item: RollbackPlanItem, row=None):
        if not item.receipt:
            return "skipped", "missing_receipt"
        writer = self._row_writer(row) if row is not None else None
        if writer is None:
            return "failed", "workspace_unavailable"
        try:
            path, _, _ = writer._read_receipt(item.receipt)
        except Exception:  # noqa: BLE001 - receipt no longer matches this workspace
            return "failed", "rollback_conflict"
        guard = (self.claims.claim(path, timeout=self._claim_timeout)
                 if self.claims is not None else nullcontext())
        try:
            with guard:
                result = writer.rollback(item.receipt, retry=True)
        except TimeoutError:
            return "failed", "rollback_busy"
        except Exception:  # noqa: BLE001 - report the failure, never claim success
            return "failed", "rollback_unavailable"
        if result.status == "success":
            detail = self._merge_public(row, self._detail(row))
            detail["reverted"] = True
            try:
                self.storage.finish_write(
                    item.compensation_id, status="reverted",
                    detail=json.dumps(detail, ensure_ascii=False))
            except Exception:  # noqa: BLE001 - file restored, DB conclusion pending
                return "unknown", "settlement_unconfirmed"
            return "reverted", None
        code = (result.data.get("code")
                if isinstance(result.data, dict) else "rollback_unavailable")
        return "failed", code or "rollback_unavailable"

    @staticmethod
    def _counts(plan):
        return {
            "ready": sum(1 for item in plan if item.status == "ready"),
            "conflict": sum(1 for item in plan if item.status == "conflict"),
            "unknown": sum(1 for item in plan if item.status == "unknown"),
            "not_applied": sum(1 for item in plan if item.status == "not_applied"),
            "skipped": sum(1 for item in plan if item.status == "skipped"),
            "failed": sum(1 for item in plan if item.status == "failed"),
            "unavailable": sum(1 for item in plan if item.status == "unavailable"),
        }

    def _audit(self, session_id, actor, checkpoint, rollback_id, summary):
        detail = {
            "rollback_id": rollback_id,
            "checkpoint_id": checkpoint.id,
            "seq": checkpoint.seq,
            "counts": summary["counts"],
            "ok": summary["ok"],
            "results": [
                {
                    "action_id": item["action_id"],
                    "compensation_id": item["compensation_id"],
                    "call_id": item["call_id"],
                    "tool_name": item["tool_name"],
                    "file_path": item["file_path"],
                    "status": item["status"],
                    "code": item["code"],
                }
                for item in summary["results"]
            ],
        }
        payload = {
            "rollback_id": rollback_id,
            "checkpoint_id": checkpoint.id,
            "reverted": summary["counts"]["reverted"],
            "failed": summary["counts"]["failed"],
            "skipped": summary["counts"]["skipped"],
            "ok": summary["ok"],
        }
        try:
            if self._audit_sink is not None:
                self._audit_sink(session_id=session_id, actor=actor,
                                 detail=detail, payload=payload)
                return
            recorder = getattr(self.storage, "record_rollback", None)
            if callable(recorder):
                recorder(session_id=session_id, actor=actor, detail=detail,
                         payload=payload)
            else:
                self.storage.record_audit(
                    action="rollback_performed", actor=actor, session_id=session_id,
                    detail=json.dumps(detail, ensure_ascii=False))
        except Exception:  # noqa: BLE001 - never turn a completed compensation into an error
            pass


__all__ = [
    "CheckpointConflict",
    "CheckpointError",
    "CheckpointNotFound",
    "RollbackBusy",
    "RollbackManager",
    "RollbackPlanItem",
    "WriteCheckpointError",
    "workspace_identifier",
]

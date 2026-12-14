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
        claims=None,
        text_for=None,
        audit_sink=None,
        claim_timeout: float = 5.0,
    ):
        self.storage = storage
        self.workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
        self.writer = FileWrite(self.workspace)
        self.claims = claims
        self._text_for = text_for or (lambda session_id, value: redact(str(value)))
        self._audit_sink = audit_sink
        self._claim_timeout = claim_timeout
        self._lock = RLock()

    # --- public projections -------------------------------------------
    def _text(self, session_id, value):
        if value is None:
            return None
        try:
            return self._text_for(session_id, str(value))
        except Exception:  # noqa: BLE001 - a redactor failure must not leak
            return "[REDACTED]"

    @staticmethod
    def _detail(row):
        detail = _loads(getattr(row, "detail", None)) or {}
        return detail

    def checkpoint_view(self, row):
        state = _loads(getattr(row, "state_json", None)) or {}
        return {
            "id": row.id,
            "session_id": row.session_id,
            "seq": row.seq,
            "description": self._text(row.session_id, row.description),
            "created_at": row.created_at,
            "kind": state.get("kind") or "checkpoint",
            "phase": getattr(row, "next_phase", None),
            "target": self._text(row.session_id, state.get("target")),
            "call_id": state.get("call_id"),
            "tool_name": state.get("tool_name"),
        }

    def list_checkpoints(self, session_id):
        return [self.checkpoint_view(row)
                for row in self.storage.list_checkpoints(session_id)]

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
    def prepare_write(self, session_id, *, run_id, call_id, tool_name, arguments):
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
        prepared = self.writer.prepare(file_path)
        if prepared.status != "success" or not isinstance(prepared.data, dict):
            raise WriteCheckpointError("write_target_unavailable")
        target = prepared.data.get("file_path")
        before_version = prepared.data.get("version")
        state = {
            "kind": "write",
            "call_id": call_id,
            "tool_name": tool_name,
            "target": target,
            "before_version": before_version,
            "before_exists": prepared.data.get("exists"),
            "expected_content_hash": hashlib.sha256(
                content.encode("utf-8")).hexdigest(),
        }
        description = self._text(session_id, f"before write {target}")
        try:
            _, compensation = self.storage.start_write(
                session_id,
                compensation_id=uuid4().hex,
                run_id=run_id,
                call_id=call_id,
                tool_name=tool_name,
                target=target,
                pre_version=before_version,
                state_json=json.dumps(state, ensure_ascii=False),
                description=description,
            )
        except Exception as error:  # noqa: BLE001 - never write without a ledger row
            raise WriteCheckpointError("checkpoint_unavailable") from error
        return compensation.id

    def record_result(self, compensation_id, result):
        """Persist the receipt / non-applied outcome of one prepared write."""
        if not compensation_id:
            return None
        receipt = getattr(result, "receipt", None)
        data = result.data if isinstance(result.data, dict) else {}
        if result.status == "success" and receipt:
            preview = self.writer.preview_rollback(receipt)
            if preview.status == "success" and isinstance(preview.data, dict):
                detail = {
                    "file_path": preview.data.get("file_path"),
                    "action": preview.data.get("action"),
                }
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
        target = getattr(row, "target", None)
        if not isinstance(target, str) or not target:
            return "unknown", {"code": "unverified_write"}
        prepared = self.writer.prepare(target)
        if prepared.status == "success" and isinstance(prepared.data, dict):
            if prepared.data.get("version") == getattr(row, "pre_version", None):
                return "not_applied", {"code": code}
        return "unknown", {"code": "unverified_write"}

    def reconcile(self):
        """Classify write-before rows left by a previous process."""
        for row in self.storage.list_prepared_compensations():
            status, detail, receipt = self._reconcile_row(row)
            try:
                self.storage.finish_write(
                    row.id, status=status, receipt=receipt,
                    detail=json.dumps(detail, ensure_ascii=False))
            except Exception:  # noqa: BLE001 - best effort at startup
                continue

    def _reconcile_row(self, row):
        state = _loads(getattr(row, "state_json", None)) or {}
        target = state.get("target") or getattr(row, "target", None)
        before_version = state.get("before_version") or getattr(row, "pre_version", None)
        if not isinstance(target, str) or not target:
            return "unknown", {"code": "target_unavailable"}, None
        prepared = self.writer.prepare(target)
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
            preview = self.writer.preview_rollback(receipt)
            if preview.status == "success" and isinstance(preview.data, dict):
                return "applied", {
                    "file_path": preview.data.get("file_path"),
                    "action": preview.data.get("action"),
                }, receipt
            code = (preview.data.get("code")
                    if isinstance(preview.data, dict) else "unverified_write")
            if code != "invalid_receipt":
                # The write is provable; an external edit simply forces the
                # later rollback to report a conflict instead of overwriting.
                return "applied", {"code": code or "rollback_conflict"}, receipt
        return "unknown", {"code": "unverified_write"}, None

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

    def _selection(self, checkpoint):
        selected = []
        for row in self.storage.list_compensations(checkpoint.session_id):
            if row.checkpoint_id == checkpoint.id:
                selected.append(row)
                continue
            if (isinstance(row.seq, int) and isinstance(checkpoint.seq, int)
                    and row.seq >= checkpoint.seq
                    and (row.created_at or 0) >= (checkpoint.created_at or 0)):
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
        file_path = detail.get("file_path") or getattr(row, "target", None)
        action = detail.get("action")
        code = detail.get("code")
        status = getattr(row, "status", None)
        if status == "reverted":
            return RollbackPlanItem(row.id, row.call_id, row.tool_name,
                                    file_path, action, "skipped", "already_reverted")
        if status == "prepared":
            return RollbackPlanItem(row.id, row.call_id, row.tool_name,
                                    file_path, action, "unknown", "unverified_write")
        if status in {"not_applied", "failed"}:
            return RollbackPlanItem(row.id, row.call_id, row.tool_name,
                                    file_path, action, "not_applied",
                                    code or "write_not_applied")
        if status != "applied":
            return RollbackPlanItem(row.id, row.call_id, row.tool_name,
                                    file_path, action, "unknown",
                                    code or "unverified_write")
        receipt = self._receipt(row)
        if not receipt:
            return RollbackPlanItem(row.id, row.call_id, row.tool_name,
                                    file_path, action, "unknown", "missing_receipt")
        preview = self.writer.preview_rollback(receipt)
        if preview.status == "success" and isinstance(preview.data, dict):
            return RollbackPlanItem(
                row.id, row.call_id, row.tool_name,
                preview.data.get("file_path") or file_path,
                preview.data.get("action") or action,
                "ready", None, receipt,
            )
        preview_code = (preview.data.get("code")
                        if isinstance(preview.data, dict) else "rollback_unavailable")
        if preview_code == "rollback_conflict":
            return RollbackPlanItem(row.id, row.call_id, row.tool_name,
                                    file_path, action, "conflict", preview_code, receipt)
        if preview_code == "invalid_receipt":
            return RollbackPlanItem(row.id, row.call_id, row.tool_name,
                                    file_path, action, "failed", preview_code, receipt)
        return RollbackPlanItem(row.id, row.call_id, row.tool_name,
                                file_path, action, "unavailable", preview_code, receipt)

    def _public_item(self, session_id, item: RollbackPlanItem):
        return {
            "compensation_id": item.compensation_id,
            "call_id": self._text(session_id, _display_call_id(item.call_id)),
            "tool_name": item.tool_name,
            "file_path": self._text(session_id, item.file_path),
            "action": item.action,
            "status": item.status,
            "code": item.code,
        }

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
            file_path = detail.get("file_path") or getattr(row, "target", None)
            action = detail.get("action")
            receipt = self._receipt(row)
            if not receipt:
                plan.append(RollbackPlanItem(
                    row.id, row.call_id, row.tool_name, file_path, action,
                    "unknown", "missing_receipt"))
                continue
            try:
                path, before, written = self.writer._read_receipt(receipt)
            except Exception:  # noqa: BLE001 - unreadable receipt is a conflict
                plan.append(RollbackPlanItem(
                    row.id, row.call_id, row.tool_name, file_path,
                    action, "conflict", "rollback_conflict", receipt))
                continue
            key = normcase(str(path))
            if key in unavailable:
                plan.append(RollbackPlanItem(
                    row.id, row.call_id, row.tool_name, file_path,
                    action, "conflict", "rollback_conflict", receipt))
                continue
            if key not in expected:
                try:
                    current = _snapshot(path)
                except Exception:  # noqa: BLE001 - target cannot be inspected safely
                    unavailable.add(key)
                    plan.append(RollbackPlanItem(
                        row.id, row.call_id, row.tool_name, file_path,
                        action, "unavailable", "rollback_unavailable", receipt))
                    continue
                expected[key] = current.fingerprint() if current is not None else None
            if expected[key] != written:
                plan.append(RollbackPlanItem(
                    row.id, row.call_id, row.tool_name, file_path,
                    action, "conflict", "rollback_conflict", receipt))
                continue
            expected[key] = before.fingerprint() if before is not None else None
            plan.append(RollbackPlanItem(
                row.id, row.call_id, row.tool_name, file_path, action,
                "ready", None, receipt))
        return plan

    def preview(self, session_id, checkpoint_id):
        with self._lock:
            checkpoint = self._checkpoint(session_id, checkpoint_id)
            plan = self._chain_plan(self._selection(checkpoint))
            items = [self._public_item(session_id, item) for item in plan]
            counts = self._counts(plan)
            return {
                "checkpoint": self.checkpoint_view(checkpoint),
                "items": items,
                "reverted": [],
                "failed": [],
                "skipped": [],
                "counts": counts,
                "can_execute": counts["ready"] > 0,
                "ok": True,
            }

    def execute(self, session_id, checkpoint_id, *, actor="web-user"):
        with self._lock:
            checkpoint = self._checkpoint(session_id, checkpoint_id)
            rollback_id = uuid4().hex
            rows = list(reversed(self._selection(checkpoint)))
            reverted, failed, skipped, results = [], [], [], []
            for row in rows:
                # Re-check at this item's turn: an earlier compensation in the
                # same chat may have restored the version this receipt expects.
                item = self._plan_item(row)
                action_id = uuid4().hex
                status, code = item.status, item.code
                if item.status == "ready":
                    status, code = self._compensate(item)
                elif item.status == "conflict":
                    status, code = "failed", "rollback_conflict"
                elif item.status == "failed":
                    status = "failed"
                elif item.status in {"unavailable", "unknown", "not_applied", "skipped"}:
                    status = "skipped"

                public = self._public_item(session_id, item)
                public.update({"action_id": action_id, "status": status, "code": code})
                results.append(public)
                if status == "reverted":
                    reverted.append(public)
                elif status == "failed":
                    failed.append(public)
                else:
                    skipped.append(public)
                try:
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
                        detail=json.dumps(public, ensure_ascii=False),
                    )
                except Exception:  # noqa: BLE001 - keep the remaining compensations going
                    pass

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

    def _compensate(self, item: RollbackPlanItem):
        if not item.receipt:
            return "skipped", "missing_receipt"
        try:
            path, _, _ = self.writer._read_receipt(item.receipt)
        except Exception:  # noqa: BLE001 - receipt no longer matches this workspace
            return "failed", "rollback_conflict"
        guard = (self.claims.claim(path, timeout=self._claim_timeout)
                 if self.claims is not None else nullcontext())
        try:
            with guard:
                result = self.writer.rollback(item.receipt, retry=True)
        except TimeoutError:
            return "failed", "rollback_busy"
        except Exception:  # noqa: BLE001 - report the failure, never claim success
            return "failed", "rollback_unavailable"
        if result.status == "success":
            self._mark_reverted(item.compensation_id)
            return "reverted", None
        code = (result.data.get("code")
                if isinstance(result.data, dict) else "rollback_unavailable")
        return "failed", code or "rollback_unavailable"

    def _mark_reverted(self, compensation_id):
        try:
            row = self.storage.load_compensation(compensation_id)
            detail = self._detail(row) if row is not None else {}
            detail["reverted"] = True
            self.storage.finish_write(
                compensation_id, status="reverted",
                detail=json.dumps(detail, ensure_ascii=False))
        except Exception:  # noqa: BLE001 - the file was restored; retry will skip it
            pass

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

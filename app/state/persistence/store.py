import json
from uuid import uuid4

from app.common.api.state_store import (
    OPEN_TOOL_STATUSES,
    TERMINAL_SESSION_STATUSES,
    TOOL_TRANSITIONS,
    ApprovalDecision,
    AssistantTurn,
    MessageRole,
    SessionStatus,
    ToolCallStatus,
    TurnState,
    TurnStatus,
)
from app.common.exception import ApprovalError, ConflictError, NotFoundError, StateError
from app.common.security import redact_values

from .database import operation
from .history import (
    HistoryStore,
    active_turn,
    checkpoint,
    emit,
    end_step,
    set_turn,
    step,
)
from .records import active_session, get, insert, message_seq, now, require
from .workspaces import WorkspaceStore


def append(db, sid, role, content, call_id=None):
    try:
        role = MessageRole(role)
    except ValueError as exc:
        raise StateError(f"invalid message role {role}") from exc
    turn = active_turn(db, sid)
    call = get(db, "tool_calls", call_id) if call_id else None
    message = insert(
        db,
        "messages",
        turn_id=turn.id if turn else None,
        step_id=call.step_id if call else None,
        session_id=sid,
        seq=message_seq(db, sid) + 1,
        role=role,
        content=content,
        tool_call_id=call_id,
    )

    if role == "summary":
        emit(db, sid, "context_compacted", message_seq=message.seq)
    return message


def approval_for(db, call_id):
    return db.execute("SELECT * FROM approvals WHERE call_id=?", (call_id,)).fetchone()


def transition(current, target):
    if target not in TOOL_TRANSITIONS[ToolCallStatus(current)]:
        raise StateError(f"illegal tool transition {current} -> {target}")


class SqliteStore(HistoryStore, WorkspaceStore):
    @operation(write=True)
    def create_session(self, db, *, title=None, agents_md_version=None,
                       cwd=None, workspace_id=None, session_id=None):
        """Create a session with its directory fixed at creation time.

        ``workspace_id`` selects a registered workspace, ``cwd`` selects a
        legal directory under the launch root, and otherwise the current
        default workspace (or the launch root) is used.  Later default changes
        only affect new sessions.

        ``session_id`` lets the Web entry point keep a browser-chosen stable
        id; the row is still created exactly once and the directory is fixed
        here, never supplied by the request afterwards.
        """

        directory = self.new_session_directory(db, cwd=cwd, workspace_id=workspace_id)
        if session_id is not None and (not isinstance(session_id, str) or not session_id):
            raise StateError("session id must be a non-empty string")
        workspace = self._workspace_row_for_cwd(db, directory) if directory else None
        fields = {
            "workspace_id": workspace.id if workspace else None,
            "approval_policy": "default",
            "is_pinned": 0,
            "cwd": directory,
            "title": title,
            "agents_md_version": agents_md_version,
            "status": "idle",
            "updated_at": now(),
        }
        if session_id is not None:
            fields["id"] = session_id
        row = insert(db, "sessions", **fields)

        emit(
            db,
            row.id,
            "session_created",
            payload={"title": title, "cwd": directory},
        )
        return row

    @operation()
    def load_session(self, db, session_id):
        return get(db, "sessions", session_id)

    @operation(write=True)
    def update_session(self, db, session_id, **fields):
        previous = active_session(db, session_id, StateError)
        reason = fields.pop("finish_reason", None)
        if fields.keys() - {"title", "status", "agents_md_version", "prefix_hash"}:
            raise StateError("unknown or immutable session field")
        if "status" in fields:
            try:
                fields["status"] = SessionStatus(fields["status"])
            except ValueError as exc:
                raise StateError("invalid session status") from exc
        fields["updated_at"] = now()
        assignments = ", ".join(f"{key}=?" for key in fields)
        db.execute(
            f"UPDATE sessions SET {assignments} WHERE id=?",
            (*fields.values(), session_id),
        )
        if "title" in fields and previous.title != fields["title"]:
            emit(db, session_id, "session_renamed", payload={"title": fields["title"]})
        if "status" in fields:
            status = fields["status"]
            mapped = {"open": "running", "abandoned": "cancelled"}.get(status, status)
            if mapped != "idle":
                set_turn(db, session_id, mapped, reason)
        return get(db, "sessions", session_id)

    @operation()
    def list_sessions(self, db, limit=50):
        return db.execute(
            "SELECT * FROM sessions ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()

    @operation(write=True)
    def append_message(self, db, session_id, role, content, *, tool_call_id=None):
        active_session(db, session_id)
        return append(db, session_id, role, content, tool_call_id)

    @operation(write=True)
    def record_assistant_turn(self, db, session_id, response, *, model_call_id=None):
        active_session(db, session_id)
        message = append(db, session_id, "assistant", response.content)
        turn = active_turn(db, session_id)
        if model_call_id:
            model = require(db, "model_calls", model_call_id)
            if model.session_id != session_id or model.turn_id != message.turn_id:
                raise ConflictError("model response belongs to another turn")
            self._finish_model(db, model, response, None)
            db.execute(
                "UPDATE messages SET model_call_id=?,step_id=? WHERE id=?",
                (model.id, model.step_id, message.id),
            )
            message = get(db, "messages", message.id)
        emit(
            db,
            session_id,
            "model_response",
            message_seq=message.seq,
            model_call_id=model_call_id,
            step_id=message.step_id,
        )
        calls = tuple(
            insert(
                db,
                "tool_calls",
                id=c.id,
                turn_id=message.turn_id,
                cwd=turn.cwd if turn else None,
                step_id=step(db, message.turn_id, "tool", "pending"),
                session_id=session_id,
                message_id=message.id,
                tool_name=c.name,
                risk_level="sensitive" if c.name in {"write_file", "run_python", "execute_command", "http_get"} else None,
                arguments=c.arguments,
                status="pending",
            )
            for c in response.tool_calls
        )
        for call in calls:
            emit(
                db,
                session_id,
                "tool_requested",
                message_seq=message.seq,
                tool_call_id=call.id,
                step_id=call.step_id,
                payload={"name": call.tool_name},
            )
        if not calls and turn:
            set_turn(db, session_id, "completed", response.finish_reason)
            db.execute(
                "UPDATE sessions SET status='completed' WHERE id=?", (session_id,)
            )
        return AssistantTurn(message, calls)

    @operation()
    def list_messages(self, db, session_id, *, after_seq=0, limit=None):
        return db.execute(
            "SELECT * FROM messages WHERE session_id=? AND seq>? ORDER BY seq LIMIT ?",
            (session_id, after_seq, -1 if limit is None else limit),
        ).fetchall()

    @operation()
    def latest_message_seq(self, db, session_id):
        return message_seq(db, session_id)

    @operation()
    def list_tool_calls(self, db, session_id):
        return db.execute(
            "SELECT * FROM tool_calls WHERE session_id=? ORDER BY rowid", (session_id,)
        ).fetchall()

    @operation(write=True)
    def set_tool_status(self, db, call_id, status):
        call = require(db, "tool_calls", call_id)
        if status in {"approved", "awaiting_approval", "dispatched"}:
            raise StateError("transition requires claim or approval")
        transition(call.status, status)
        db.execute(
            "UPDATE tool_calls SET status=?,finished_at=? WHERE id=?",
            (status, now(), call_id),
        )
        end_step(db, call.step_id, status)
        emit(
            db,
            call.session_id,
            "tool_" + status,
            tool_call_id=call_id,
            step_id=call.step_id,
        )
        return get(db, "tool_calls", call_id)

    @operation(write=True)
    def claim_tool_call(self, db, call_id, *, from_status, to_status):
        call = require(db, "tool_calls", call_id)
        active_session(db, call.session_id)
        if to_status not in {"approved", "dispatched"}:
            raise StateError("invalid claim target")
        transition(from_status, to_status)
        sql = "UPDATE tool_calls SET status=? WHERE id=? AND status=?"
        if to_status == "approved":
            approval = approval_for(db, call_id)
            if not approval or approval.status != "approved":
                raise ConflictError("approval required")
            sql += " AND EXISTS(SELECT 1 FROM approvals WHERE call_id=tool_calls.id AND status='approved')"
        claimed = db.execute(sql, (to_status, call_id, from_status)).rowcount == 1
        if claimed and to_status == "dispatched":
            started = now()
            db.execute(
                "UPDATE tool_calls SET started_at=? WHERE id=?", (started, call_id)
            )
            db.execute(
                "UPDATE turn_steps SET started_at=?,status='running' WHERE id=?",
                (started, call.step_id),
            )
            emit(
                db,
                call.session_id,
                "tool_started",
                tool_call_id=call_id,
                step_id=call.step_id,
            )
        return claimed

    @operation(write=True)
    def finish_tool_call(self, db, call_id, result):
        call = require(db, "tool_calls", call_id)
        active_session(db, call.session_id)
        status = {"success": "completed", "error": "failed", "denied": "denied"}[
            result.status
        ]
        transition(call.status, status)
        try:
            content = json.dumps(
                {
                    "status": result.status,
                    "result": result.data,
                    "receipt": getattr(result, "receipt", None),
                },
                ensure_ascii=False,
            )
        except (ValueError, TypeError) as exc:
            raise StateError("unserializable tool result") from exc
        data = result.data if isinstance(result.data, dict) else {}
        finished = now()
        exit_code = data.get("returncode")
        insert(db, "observations", tool_call_id=call_id, content=content,
               content_type="text" if isinstance(result.data, str) else "json",
               exit_code=exit_code if type(exit_code) is int and -(2**63) <= exit_code < 2**63 else None,
               is_truncated=bool(data.get("clipped") or data.get("truncated")),
               duration_ms=finished - call.started_at if call.started_at else None)
        message = append(db, call.session_id, "tool", content, call_id)
        db.execute(
            "UPDATE tool_calls SET status=?, reversible=? WHERE id=?",
            (status, bool(getattr(result, "receipt", None)), call_id),
        )
        code = "tool_error" if result.status == "error" else None
        db.execute(
            "UPDATE tool_calls SET finished_at=?,error_code=?,error_message=? WHERE id=?",
            (finished, code, str(result.data)[:512] if code else None, call_id),
        )
        end_step(db, call.step_id, status, code)
        emit(
            db,
            call.session_id,
            "tool_" + status,
            tool_call_id=call_id,
            step_id=call.step_id,
            message_seq=message.seq,
        )
        if call.turn_id:
            checkpoint(db, call.session_id, message.seq, "continue")
        return get(db, "tool_calls", call_id)

    @operation()
    def get_receipt(self, db, call_id):
        row = db.execute(
            "SELECT content FROM observations WHERE tool_call_id=?", (call_id,)
        ).fetchone()
        return json.loads(row.content).get("receipt") if row else None

    @operation(write=True)
    def record_approval_request(
        self, db, session_id, call_id, tool_name, arguments, description
    ):
        active_session(db, session_id)
        call = require(db, "tool_calls", call_id)
        if (call.session_id, call.tool_name, call.arguments) != (
            session_id,
            tool_name,
            arguments,
        ):
            raise StateError("approval payload differs from call")
        existing = approval_for(db, call_id)
        if existing:
            return existing
        if call.status != "pending":
            raise StateError("call must be pending")
        db.execute(
            "UPDATE tool_calls SET status='awaiting_approval' WHERE id=?", (call_id,)
        )
        approval = insert(
            db,
            "approvals",
            turn_id=call.turn_id,
            step_id=step(db, call.turn_id, "approval"),
            session_id=session_id,
            call_id=call_id,
            tool_name=tool_name,
            arguments=arguments,
            description=description,
            policy=require(db, "sessions", session_id).approval_policy or "default",
            risk_level=call.risk_level,
            status="pending",
        )

        emit(
            db,
            session_id,
            "approval_requested",
            tool_call_id=call_id,
            approval_id=approval.id,
            step_id=approval.step_id,
        )
        if call.turn_id:
            db.execute(
                "UPDATE sessions SET status='waiting_approval' WHERE id=?",
                (session_id,),
            )
            set_turn(db, session_id, "waiting_approval")
            checkpoint(db, session_id, message_seq(db, session_id), "waiting_approval")
        return approval

    @operation(write=True)
    def decide_approval(self, db, approval_id, decision, *, actor, reason=None):
        approval = require(db, "approvals", approval_id)
        if approval.status != "pending":
            raise ApprovalError("approval already decided")
        active_session(db, approval.session_id)
        if require(db, "tool_calls", approval.call_id).status != "awaiting_approval":
            raise ConflictError("call no longer awaiting approval")
        decision = ApprovalDecision(decision)
        db.execute(
            "UPDATE approvals SET status=?,decided_by=?,decided_at=?,decision_reason=? WHERE id=?",
            (decision, actor, now(), redact_values(reason), approval_id),
        )
        insert(
            db,
            "audit_logs",
            session_id=approval.session_id,
            turn_id=approval.turn_id,
            step_id=approval.step_id,
            actor=actor,
            action="approval_decided",
            detail=json.dumps(
                redact_values(
                    {
                        "approval_id": approval_id,
                        "call_id": approval.call_id,
                        "decision": decision,
                    }
                )
            ),
        )
        end_step(db, approval.step_id, decision)
        emit(
            db,
            approval.session_id,
            "approval_" + decision,
            approval_id=approval.id,
            tool_call_id=approval.call_id,
            step_id=approval.step_id,
        )
        return get(db, "approvals", approval_id)

    @operation(write=True)
    def close_approval(self, db, approval_id, *, status, actor="system", reason=None):
        """End a still-pending approval without a human decision.

        Background work (a cancelled or timed-out subagent) may own a pending
        row.  Converting it to a terminal closure keeps a late decision from
        dispatching anything.  The conversion and its audit entry are written in
        one transaction, matching :meth:`decide_approval`.
        """

        from app.core.loop.approval_store import CLOSURES

        if status not in CLOSURES:
            raise StateError("unsupported approval close status")
        approval = require(db, "approvals", approval_id)
        if approval.status == status:
            return approval
        if approval.status != "pending":
            raise ApprovalError("approval already decided")
        db.execute(
            "UPDATE approvals SET status=?,decided_by=?,decided_at=? WHERE id=?",
            (status, actor, now(), approval_id),
        )
        if approval.step_id:
            end_step(db, approval.step_id, status)
        insert(
            db,
            "audit_logs",
            session_id=approval.session_id,
            turn_id=approval.turn_id,
            step_id=approval.step_id,
            actor=actor,
            action=f"approval_{status}",
            detail=json.dumps(
                redact_values(
                    {
                        "approval_id": approval_id,
                        "call_id": approval.call_id,
                        "tool_name": approval.tool_name,
                        "decision": status,
                        "reason": reason,
                    }
                )
            ),
        )
        emit(
            db,
            approval.session_id,
            f"approval_{status}",
            approval_id=approval.id,
            tool_call_id=approval.call_id,
            step_id=approval.step_id,
            turn_id=approval.turn_id,
            payload={"reason": reason} if reason else {},
        )
        return get(db, "approvals", approval_id)

    @operation()
    def get_approval(self, db, approval_id):
        return get(db, "approvals", approval_id)

    @operation()
    def get_approval_for_call(self, db, call_id):
        return approval_for(db, call_id)

    @operation()
    def list_pending_approvals(self, db, session_id=None):
        return db.execute(
            """SELECT a.* FROM approvals a JOIN sessions s ON s.id=a.session_id
            WHERE a.status='pending' AND s.status NOT IN ('failed','abandoned')
            AND (? IS NULL OR s.id=?) ORDER BY a.rowid""",
            (session_id, session_id),
        ).fetchall()

    @operation()
    def list_approvals(self, db, session_id=None):
        """Every approval row for a session, decided or not (history read model)."""

        return db.execute(
            """SELECT * FROM approvals WHERE (? IS NULL OR session_id=?)
            ORDER BY created_at,rowid""",
            (session_id, session_id),
        ).fetchall()

    @operation(write=True)
    def expire_pending_approvals(self, db, session_id, *, actor):
        rows = db.execute(
            "SELECT * FROM approvals WHERE session_id=? AND status='pending'",
            (session_id,),
        ).fetchall()
        for row in rows:
            db.execute(
                "UPDATE approvals SET status='denied',decided_by=?,decided_at=? WHERE id=?",
                (actor, now(), row.id),
            )
            end_step(db, row.step_id, "expired")
            emit(
                db,
                session_id,
                "approval_expired",
                approval_id=row.id,
                tool_call_id=row.call_id,
                step_id=row.step_id,
            )
            insert(
                db,
                "audit_logs",
                session_id=session_id,
                actor=actor,
                action="approval_expired",
                detail=json.dumps({"approval_id": row.id, "call_id": row.call_id}),
            )
        return [get(db, "approvals", row.id) for row in rows]

    @operation(write=True)
    def record_audit(self, db, *, action, actor, session_id=None, detail=None):
        return insert(
            db,
            "audit_logs",
            turn_id=getattr(active_turn(db, session_id), "id", None),
            action=action,
            actor=actor,
            session_id=session_id,
            detail=detail,
        )

    @operation()
    def query_audits(self, db, *, session_id=None, limit=100):
        if limit < 1:
            raise StateError("limit must be positive")
        rows = db.execute(
            """SELECT * FROM audit_logs WHERE (? IS NULL OR session_id=?)
            ORDER BY created_at DESC,rowid DESC LIMIT ?""",
            (session_id, session_id, limit),
        ).fetchall()
        return rows[::-1]

    @operation(write=True)
    def load_open_turn(self, db, session_id):
        return self._project(db, session_id, recover=True)

    @operation()
    def peek_open_turn(self, db, session_id):
        return self._project(db, session_id, recover=False)

    def _project(self, db, sid, *, recover):
        if require(db, "sessions", sid).status in TERMINAL_SESSION_STATUSES:
            return None
        start = (
            db.execute(
                "SELECT coalesce(max(seq),0) AS n FROM messages WHERE session_id=? AND role='user'",
                (sid,),
            )
            .fetchone()
            .n
        )
        iteration = (
            db.execute(
                "SELECT count(*) AS n FROM messages WHERE session_id=? AND seq>? AND role='assistant'",
                (sid, start),
            )
            .fetchone()
            .n
        )
        calls = db.execute(
            """SELECT c.*, EXISTS(SELECT 1 FROM observations WHERE tool_call_id=c.id) AS observed
            FROM tool_calls c LEFT JOIN messages m ON c.message_id=m.id WHERE c.session_id=?
            AND (c.message_id IS NULL OR m.seq>?) ORDER BY c.rowid""",
            (sid, start),
        ).fetchall()
        inflight = [c.id for c in calls if c.status == "dispatched" and not c.observed]
        if recover and inflight:
            db.executemany(
                "UPDATE tool_calls SET status='unknown' WHERE id=?",
                [(i,) for i in inflight],
            )
            db.execute(
                "UPDATE sessions SET status='failed', updated_at=? WHERE id=?",
                (now(), sid),
            )
            for call in calls:
                if call.id in inflight:
                    end_step(db, call.step_id, "unknown")
                    emit(
                        db,
                        sid,
                        "tool_unknown",
                        tool_call_id=call.id,
                        step_id=call.step_id,
                    )
            set_turn(db, sid, "failed", "unknown_tool_result")
            return TurnState(
                sid,
                TurnStatus.FAILED,
                iteration=iteration,
                notes={"unknown_calls": inflight},
            )
        # 拒绝即终止本轮，但投影本身不写库（与 MemoryStateStore 一致）。
        if any(c.status == "denied" for c in calls):
            return None
        opened = tuple(c.id for c in calls if c.status in OPEN_TOOL_STATUSES)
        waiting = [c for c in calls if c.status == "awaiting_approval"]
        if len(waiting) > 1:
            raise StateError("multiple calls awaiting approval")
        if waiting:
            call = waiting[0]
            approval = approval_for(db, call.id)
            decided = approval and approval.status != "pending"
            return TurnState(
                sid,
                TurnStatus.WAITING_APPROVAL,
                iteration=iteration,
                open_call_ids=opened,
                pending_call_id=call.id,
                pending_approval_id=approval.id if decided else None,
            )
        tail = db.execute(
            """SELECT role FROM messages WHERE session_id=? AND role NOT IN ('summary','system')
                             ORDER BY seq DESC LIMIT 1""",
            (sid,),
        ).fetchone()
        if opened or (tail and tail.role in {"user", "tool"}):
            return TurnState(
                sid,
                TurnStatus.OPEN,
                iteration=iteration,
                open_call_ids=opened,
                notes={"in_flight": inflight} if inflight else {},
            )
        return None

    @operation(write=True)
    def save_run(
        self,
        db,
        run_id,
        session_id,
        *,
        parent_task_id=None,
        status="running",
        context_json=None,
    ):
        parent = get(db, "tool_calls", parent_task_id) if parent_task_id else None
        if parent and parent.session_id != session_id:
            raise ConflictError("subagent parent belongs to another session")
        turn = active_turn(db, session_id)
        run = insert(
            db,
            "subagent_runs",
            parent_call_id=parent_task_id,
            cwd=turn.cwd if turn else None,
            turn_id=parent.turn_id if parent else (turn.id if turn else None),
            id=run_id,
            session_id=session_id,
            parent_task_id=parent_task_id,
            status=status,
            context_json=context_json,
        )

        emit(
            db,
            session_id,
            "subagent_started",
            subagent_run_id=run.id,
            turn_id=run.turn_id,
        )
        return run

    @operation(write=True)
    def update_run(self, db, run_id, *, status, result_json=None):
        return self._write_run(db, run_id, status=status, result_json=result_json)

    def _write_run(self, db, run_id, *, status, result_json=None):
        require(db, "subagent_runs", run_id)
        db.execute(
            "UPDATE subagent_runs SET status=?,result_json=coalesce(?,result_json) WHERE id=?",
            (status, result_json, run_id),
        )
        if status not in {"running", "waiting_approval"}:
            for model in db.execute(
                "SELECT * FROM model_calls WHERE subagent_run_id=? AND status='running'",
                (run_id,),
            ).fetchall():
                self._finish_model(db, model, None, "interrupted")
            db.execute(
                "UPDATE subagent_runs SET finished_at=? WHERE id=? AND finished_at IS NULL",
                (now(), run_id),
            )
        run = get(db, "subagent_runs", run_id)
        emit(
            db,
            run.session_id,
            "subagent_" + status,
            turn_id=run.turn_id,
            subagent_run_id=run.id,
        )
        return run

    @operation(write=True)
    def settle_interrupted_run(
        self, db, run_id, *, status, result_json, audit_action,
        actor="system:restart", audit_detail=None,
    ):
        """Settle one restart-leaked run and write its audit entry atomically.

        A second process start finds the run already terminal and performs no
        write, so the interruption audit is written exactly once.
        """

        run = require(db, "subagent_runs", run_id)
        if run.status not in {"running", "waiting_approval"}:
            return run
        settled = self._write_run(db, run_id, status=status, result_json=result_json)
        insert(
            db,
            "audit_logs",
            session_id=settled.session_id,
            turn_id=settled.turn_id,
            actor=actor,
            action=audit_action,
            detail=json.dumps(redact_values(audit_detail or {}), ensure_ascii=False),
        )
        return settled

    @operation()
    def load_run(self, db, run_id):
        return get(db, "subagent_runs", run_id)

    @operation()
    def list_runs(self, db, session_id):
        return db.execute(
            "SELECT * FROM subagent_runs WHERE session_id=? ORDER BY created_at,rowid",
            (session_id,),
        ).fetchall()

    @operation()
    def list_all_runs(self, db):
        return db.execute(
            "SELECT * FROM subagent_runs ORDER BY created_at,rowid"
        ).fetchall()

    @operation(write=True)
    def save_checkpoint(
        self, db, session_id, *, seq, state_json=None, description=None
    ):
        return checkpoint(
            db, session_id, seq, None, state_json=state_json, description=description
        )

    @operation()
    def list_checkpoints(self, db, session_id):
        return db.execute(
            "SELECT * FROM checkpoints WHERE session_id=? ORDER BY seq,rowid",
            (session_id,),
        ).fetchall()

    @operation()
    def load_checkpoint(self, db, checkpoint_id):
        return get(db, "checkpoints", checkpoint_id)

    # --- write compensation ledger ------------------------------------
    #
    # ``start_write`` is the write-before boundary: the checkpoint and the
    # prepared compensation row commit in one transaction *before* the
    # filesystem tool runs.  ``finish_write`` records the tool receipt (a
    # backend-only credential) after the tool returns.  A process that dies in
    # between leaves a ``prepared`` row that startup reconciliation classifies
    # as ``not_applied`` or ``unknown``; it is never silently retried.
    @operation(write=True)
    def start_write(
        self,
        db,
        session_id,
        *,
        compensation_id,
        call_id,
        tool_name,
        target,
        pre_version,
        seq=None,
        state_json=None,
        description=None,
        run_id=None,
        detail=None,
    ):
        require(db, "sessions", session_id)
        if seq is None:
            seq = message_seq(db, session_id)
        row = checkpoint(
            db,
            session_id,
            seq,
            None,
            state_json=state_json,
            description=description,
        )
        stamp = now()
        compensation = insert(
            db,
            "compensations",
            id=compensation_id,
            session_id=session_id,
            turn_id=row.turn_id,
            run_id=run_id,
            checkpoint_id=row.id,
            call_id=call_id,
            tool_name=tool_name,
            target=target,
            seq=seq,
            pre_version=pre_version,
            receipt=None,
            status="prepared",
            detail=detail,
            created_at=stamp,
            updated_at=stamp,
        )
        return row, compensation

    def _settle_open_rollback_action(self, db, compensation_id, *,
                                     status="reverted", code=None):
        """Settle the open attempt for a compensation in the caller's transaction."""

        action = db.execute(
            """SELECT * FROM rollback_actions WHERE compensation_id=?
            AND status IN ('attempting','unknown') ORDER BY rowid DESC LIMIT 1""",
            (compensation_id,),
        ).fetchone()
        if action is None:
            return None
        try:
            parsed = json.loads(action.detail) if action.detail else {}
        except (TypeError, ValueError):
            parsed = {}
        detail = action.detail
        if isinstance(parsed, dict):
            parsed["status"] = status
            parsed["code"] = code
            parsed["action_id"] = action.id
            detail = json.dumps(parsed, ensure_ascii=False)
        db.execute(
            "UPDATE rollback_actions SET status=?,code=?,detail=coalesce(?,detail) WHERE id=?",
            (status, code, detail, action.id),
        )
        return get(db, "rollback_actions", action.id)

    @operation(write=True)
    def finish_write(self, db, compensation_id, *, status, receipt=None, detail=None):
        require(db, "compensations", compensation_id)
        db.execute(
            """UPDATE compensations SET status=?,receipt=coalesce(?,receipt),
            detail=coalesce(?,detail),updated_at=? WHERE id=?""",
            (status, receipt, detail, now(), compensation_id),
        )
        if status == "reverted":
            # The file was restored.  Settle the persisted rollback attempt in
            # the same transaction as the compensation row so a retry can never
            # see a reverted compensation with a stale open action.
            self._settle_open_rollback_action(db, compensation_id, status="reverted")
        return get(db, "compensations", compensation_id)

    @operation()
    def load_compensation(self, db, compensation_id):
        return get(db, "compensations", compensation_id)

    @operation()
    def list_compensations(self, db, session_id):
        return db.execute(
            """SELECT c.*, p.event_seq AS checkpoint_event_seq
            FROM compensations AS c
            LEFT JOIN checkpoints AS p ON p.id=c.checkpoint_id AND p.session_id=c.session_id
            WHERE c.session_id=? ORDER BY c.rowid""",
            (session_id,),
        ).fetchall()

    @operation()
    def list_prepared_compensations(self, db):
        return db.execute(
            "SELECT * FROM compensations WHERE status='prepared' ORDER BY created_at,rowid"
        ).fetchall()

    @operation(write=True)
    def record_rollback_action(
        self,
        db,
        action_id,
        *,
        session_id,
        checkpoint_id,
        rollback_id=None,
        compensation_id=None,
        call_id=None,
        tool_name=None,
        target=None,
        status,
        code=None,
        detail=None,
    ):
        require(db, "sessions", session_id)
        return insert(
            db,
            "rollback_actions",
            id=action_id,
            session_id=session_id,
            checkpoint_id=checkpoint_id,
            rollback_id=rollback_id,
            compensation_id=compensation_id,
            call_id=call_id,
            tool_name=tool_name,
            target=target,
            status=status,
            code=code,
            detail=detail,
        )

    @operation(write=True)
    def finish_rollback_action(self, db, action_id, *, status, code=None, detail=None):
        require(db, "rollback_actions", action_id)
        db.execute(
            "UPDATE rollback_actions SET status=?,code=?,detail=coalesce(?,detail) WHERE id=?",
            (status, code, detail, action_id),
        )
        return get(db, "rollback_actions", action_id)

    @operation()
    def list_rollback_actions(self, db, session_id, *, checkpoint_id=None):
        return db.execute(
            """SELECT * FROM rollback_actions WHERE session_id=?
            AND (? IS NULL OR checkpoint_id=?) ORDER BY created_at,rowid""",
            (session_id, checkpoint_id, checkpoint_id),
        ).fetchall()

    @operation()
    def open_rollback_action(self, db, compensation_id):
        return db.execute(
            """SELECT * FROM rollback_actions WHERE compensation_id=?
            AND status IN ('attempting','unknown') ORDER BY rowid DESC LIMIT 1""",
            (compensation_id,),
        ).fetchone()

    @operation()
    def list_open_rollback_actions(self, db):
        return db.execute(
            """SELECT * FROM rollback_actions WHERE status IN ('attempting','unknown')
            AND compensation_id IS NOT NULL ORDER BY created_at,rowid"""
        ).fetchall()

    @operation(write=True)
    def record_rollback(self, db, *, session_id, actor, detail=None, payload=None):
        """Append the structured rollback audit and its session event atomically."""
        require(db, "sessions", session_id)
        audit = insert(
            db,
            "audit_logs",
            session_id=session_id,
            turn_id=getattr(active_turn(db, session_id), "id", None),
            actor=actor,
            action="rollback_performed",
            detail=detail,
        )
        event = emit(db, session_id, "rollback_performed", payload=payload or {})
        return audit, event

    @operation()
    def load_requirements(self, db, session_id, *, version=None):
        require(db, "sessions", session_id)
        return self._requirements(db, session_id, version)

    @staticmethod
    def _requirements(db, sid, version=None):
        row = db.execute(
            """SELECT * FROM requirement_revisions WHERE session_id=?
            AND (? IS NULL OR version=?) ORDER BY version DESC LIMIT 1""",
            (sid, version, version),
        ).fetchone()
        if row is None:
            if version not in (None, 0):
                raise NotFoundError(f"unknown requirements version {version}")
            return {"version": 0, "requirements": [], "reviewed_seqs": []}
        return {
            "version": row.version,
            "requirements": json.loads(row.requirements_json),
            "reviewed_seqs": json.loads(row.reviewed_seqs_json),
        }

    @operation(write=True)
    def review_requirements(
        self, db, session_id, *, base_version, reviewed_seqs, changes
    ):
        """Commit a user review. A revision can supersede one previously active rule."""
        active_session(db, session_id)
        snapshot = self._requirements(db, session_id)
        if snapshot["version"] != base_version:
            raise ConflictError("requirements changed since review began")
        reviewed = set(reviewed_seqs)
        sources = {}
        for seq in reviewed:
            row = db.execute(
                "SELECT role,content FROM messages WHERE session_id=? AND seq=?",
                (session_id, seq),
            ).fetchone()
            if not row or row.role != "user":
                raise StateError("review source must be a user message in this session")
            sources[seq] = row.content or ""
        rules = {rule["id"]: rule for rule in snapshot["requirements"]}
        for change in changes:
            seq = change["source_seq"]
            text = change["exact_text"]
            if not text or seq not in sources or text not in sources[seq]:
                raise StateError(
                    "confirmed text must occur verbatim in a reviewed source"
                )
            if change["kind"] not in {"constraint", "preference"} or change[
                "scope"
            ] not in {"session", "task"}:
                raise StateError("invalid requirement kind or scope")
            task_id = change.get("task_id")
            if (change["scope"] == "task") != bool(task_id):
                raise StateError("task scope requires a task id")
            previous = change.get("supersedes")
            if previous is not None:
                if previous not in rules or rules[previous]["status"] != "active":
                    raise ConflictError("superseded requirement must be active")
                rules[previous]["status"] = "superseded"
            identifier = uuid4().hex
            rules[identifier] = {
                "id": identifier,
                "source_seq": seq,
                "exact_text": text,
                "kind": change["kind"],
                "scope": change["scope"],
                "task_id": task_id,
                "supersedes": previous,
                "status": "active",
            }
        version = base_version + 1
        sequences = sorted(reviewed.union(snapshot["reviewed_seqs"]))
        db.execute(
            "INSERT INTO requirement_revisions(session_id,version,requirements_json,reviewed_seqs_json,created_at,turn_id) VALUES (?,?,?,?,?,?)",
            (
                session_id,
                version,
                json.dumps(list(rules.values()), ensure_ascii=False),
                json.dumps(sequences),
                now(),
                getattr(active_turn(db, session_id), "id", None),
            ),
        )
        emit(db, session_id, "requirement_updated", payload={"version": version})
        checkpoint(
            db,
            session_id,
            message_seq(db, session_id),
            "reviewed",
            description="requirements reviewed",
        )
        return self._requirements(db, session_id, version)

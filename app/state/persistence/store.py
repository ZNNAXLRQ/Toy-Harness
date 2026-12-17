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
from app.common.security import redact

from .catalog import Catalog, encode_settings, select_workspace, workspace
from .database import Database, operation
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


class SqliteStore(Catalog, HistoryStore, Database):
    @operation(write=True)
    def create_session(
        self,
        db,
        *,
        title=None,
        agents_md_version=None,
        workspace_id=None,
        cwd=None,
        parent_session_id=None,
        origin="local",
        agent_preset=None,
        default_model=None,
        settings=None,
    ):
        if parent_session_id:
            require(db, "sessions", parent_session_id)
        if workspace_id or cwd:
            if not workspace_id and not self.workspace:
                raise StateError("Register a workspace first")
            workspace_id = workspace_id or workspace(db, self.workspace).id
            cwd = select_workspace(db, workspace_id, cwd)
        elif self.workspace:
            default = workspace(db, self.workspace)
            if default.is_archived:
                raise ConflictError("Workspace is archived")
            workspace_id, cwd = default.id, default.root_path
        row = insert(
            db,
            "sessions",
            workspace_id=workspace_id,
            cwd=cwd,
            parent_session_id=parent_session_id,
            origin=origin,
            agent_preset=agent_preset,
            default_model=default_model,
            is_pinned=False,
            last_opened_at=now(),
            settings_json=encode_settings(settings),
            approval_policy="default",
            title=title,
            agents_md_version=agents_md_version,
            status="idle",
            updated_at=now(),
        )

        emit(
            db,
            row.id,
            "session_created",
            payload={
                "title": title,
                "cwd": cwd,
                "workspace_id": workspace_id,
                "parent_session_id": parent_session_id,
                "origin": origin,
                "agent_preset": agent_preset,
            },
        )
        return row

    @operation()
    def load_session(self, db, session_id):
        return get(db, "sessions", session_id)

    @operation(write=True)
    def update_session(self, db, session_id, **fields):
        previous = active_session(db, session_id, StateError)
        reason = fields.pop("finish_reason", None)
        if "workspace_id" in fields or "cwd" in fields:
            wid = fields.get("workspace_id", previous.workspace_id)
            fields["cwd"] = select_workspace(db, wid, fields.get("cwd"))
            emit(
                db,
                session_id,
                "workspace_changed",
                turn_id=None,
                payload={
                    "workspace_id": wid,
                    "cwd": fields["cwd"],
                    "previous_cwd": previous.cwd,
                },
            )
        if "approval_policy" in fields:
            policy = fields["approval_policy"]
            if policy not in ("default", "always"):
                raise StateError("Unknown approval policy")
            if policy != previous.approval_policy:
                emit(
                    db,
                    session_id,
                    "approval_policy_changed",
                    payload={
                        "old": previous.approval_policy or "default",
                        "new": policy,
                    },
                )
        if fields.keys() - {
            "title",
            "status",
            "agents_md_version",
            "prefix_hash",
            "workspace_id",
            "cwd",
            "approval_policy",
            "is_pinned",
            "archived_at",
            "last_opened_at",
            "agent_preset",
            "default_model",
        }:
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
                risk_level="sensitive"
                if c.name
                in {"write_file", "replace_text", "execute_command", "run_python"}
                else None,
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
                    "receipt": result.receipt,
                },
                ensure_ascii=False,
            )
        except (ValueError, TypeError) as exc:
            raise StateError("unserializable tool result") from exc
        data = result.data if isinstance(result.data, dict) else {}
        finished = now()
        insert(
            db,
            "observations",
            tool_call_id=call_id,
            content=content,
            content_type="text" if isinstance(result.data, str) else "json",
            exit_code=data.get("returncode")
            if isinstance(data.get("returncode"), int)
            else None,
            is_truncated=bool(data.get("clipped") or data.get("truncated")),
            duration_ms=max(0, finished - call.started_at) if call.started_at else None,
        )
        message = append(db, call.session_id, "tool", content, call_id)
        db.execute(
            "UPDATE tool_calls SET status=?, reversible=? WHERE id=?",
            (status, bool(result.receipt), call_id),
        )
        error = result.status == "error"
        code = redact(data.get("error_code") or "tool_error") if error else None
        detail = (
            redact(data.get("error") or data.get("stderr") or result.data)[:1024]
            if error
            else None
        )
        db.execute(
            "UPDATE tool_calls SET finished_at=?,error_code=?,error_message=? WHERE id=?",
            (finished, code, detail, call_id),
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
        self,
        db,
        session_id,
        call_id,
        tool_name,
        arguments,
        description,
        *,
        risk_level=None,
        expires_at=None,
    ):
        session = active_session(db, session_id)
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
            policy=session.approval_policy or "default",
            risk_level=risk_level or call.risk_level,
            expires_at=expires_at,
            turn_id=call.turn_id,
            step_id=step(db, call.turn_id, "approval"),
            session_id=session_id,
            call_id=call_id,
            tool_name=tool_name,
            arguments=arguments,
            description=description,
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
        if (
            approval.expires_at is not None
            and approval.expires_at <= now()
            and decision == "approved"
        ):
            raise ApprovalError("Approval expired")
        decision = ApprovalDecision(decision)
        db.execute(
            "UPDATE approvals SET status=?,decided_by=?,decided_at=?,decision_reason=? WHERE id=?",
            (decision, actor, now(), redact(reason) if reason else None, approval_id),
        )
        insert(
            db,
            "audit_logs",
            session_id=approval.session_id,
            turn_id=approval.turn_id,
            step_id=approval.step_id,
            actor=actor,
            action="approval_decided",
            resource_type="approval",
            resource_id=approval_id,
            result=decision,
            detail=json.dumps(
                {
                    "approval_id": approval_id,
                    "call_id": approval.call_id,
                    "decision": decision,
                }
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
    def record_audit(
        self,
        db,
        *,
        action,
        actor,
        session_id=None,
        detail=None,
        resource_type=None,
        resource_id=None,
        result=None,
        step_id=None,
    ):
        return insert(
            db,
            "audit_logs",
            turn_id=getattr(active_turn(db, session_id), "id", None),
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            result=result,
            step_id=step_id,
            actor=actor,
            session_id=session_id,
            detail=redact(detail) if detail else detail,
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
        if any(c.status == "denied" for c in calls):
            if recover and active_turn(db, sid):
                set_turn(db, sid, "failed", "approval_denied")
                db.execute("UPDATE sessions SET status='failed' WHERE id=?", (sid,))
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
        try:
            info = json.loads(context_json or "{}")
        except ValueError:
            info = {}
        if not isinstance(info, dict):
            info = {}
        run = insert(
            db,
            "subagent_runs",
            description=redact(info.get("prompt", "")),
            agent_name=info.get("agent_name") or run_id,
            cwd=parent.cwd
            if parent
            else (
                turn.cwd
                if turn
                else getattr(get(db, "sessions", session_id), "cwd", None)
            ),
            parent_call_id=parent_task_id,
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
        require(db, "subagent_runs", run_id)
        db.execute(
            "UPDATE subagent_runs SET status=?,result_json=coalesce(?,result_json) WHERE id=?",
            (status, result_json, run_id),
        )
        if status != "running":
            for model in db.execute(
                "SELECT * FROM model_calls WHERE subagent_run_id=? AND status='running'",
                (run_id,),
            ).fetchall():
                self._finish_model(db, model, None, "interrupted")
            db.execute(
                "UPDATE subagent_runs SET finished_at=? WHERE id=?", (now(), run_id)
            )
        if status in ("failed", "unknown", "cancelled") and result_json:
            try:
                result = json.loads(result_json)
            except ValueError:
                result = {}
            if isinstance(result, dict):
                db.execute(
                    "UPDATE subagent_runs SET error_message=? WHERE id=?",
                    (redact(result.get("summary", ""))[:1024], run_id),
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

    @operation()
    def load_run(self, db, run_id):
        return get(db, "subagent_runs", run_id)

    @operation()
    def list_runs(self, db, session_id):
        return db.execute(
            "SELECT * FROM subagent_runs WHERE session_id=? ORDER BY created_at,rowid",
            (session_id,),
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
        self,
        db,
        session_id,
        *,
        base_version,
        reviewed_seqs,
        changes,
        actor="user",
        change_reason=None,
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
            if task_id:
                task = db.execute(
                    "SELECT id FROM turns WHERE session_id=? AND (id=? OR user_message_id=?)",
                    (session_id, task_id, task_id),
                ).fetchone()
                if task:
                    task_id = task.id
                elif not db.execute(
                    "SELECT 1 FROM messages WHERE session_id=? AND id=? AND role='user'",
                    (session_id, task_id),
                ).fetchone():
                    raise StateError("Unknown task in session")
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
            "INSERT INTO requirement_revisions(session_id,version,requirements_json,reviewed_seqs_json,created_at,turn_id,actor,change_reason) VALUES (?,?,?,?,?,?,?,?)",
            (
                session_id,
                version,
                json.dumps(list(rules.values()), ensure_ascii=False),
                json.dumps(sequences),
                now(),
                getattr(active_turn(db, session_id), "id", None),
                actor,
                redact(change_reason) if change_reason else None,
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

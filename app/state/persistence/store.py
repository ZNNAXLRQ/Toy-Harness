import json
import time
from uuid import uuid4

from app.common.api.state_store import (
    AssistantTurn,
    ApprovalDecision,
    MessageRole,
    OPEN_TOOL_STATUSES,
    SessionStatus,
    TERMINAL_SESSION_STATUSES,
    TOOL_TRANSITIONS,
    ToolCallStatus,
    TurnState,
    TurnStatus,
)
from app.common.exception import ApprovalError, ConflictError, NotFoundError, StateError
from .database import Database, operation


def now():
    return time.time_ns() // 1_000_000


def get(db, table, identifier):
    return db.execute(f"SELECT * FROM {table} WHERE id=?", (identifier,)).fetchone()


def require(db, table, identifier):
    row = get(db, table, identifier)
    if row is None:
        raise NotFoundError(f"{table}: {identifier} not found")
    return row


def active_session(db, sid, error=ConflictError):
    row = require(db, "sessions", sid)
    if row.status in TERMINAL_SESSION_STATUSES:
        raise error(f"session {sid} is {row.status}")
    return row


def insert(db, table, **fields):
    fields.setdefault("id", uuid4().hex)
    fields.setdefault("created_at", now())
    columns = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    db.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(fields.values()),
    )
    return get(db, table, fields["id"])


def message_seq(db, sid):
    return (
        db.execute(
            "SELECT coalesce(max(seq),0) AS n FROM messages WHERE session_id=?", (sid,)
        )
        .fetchone()
        .n
    )


def append(db, sid, role, content, call_id=None):
    try:
        role = MessageRole(role)
    except ValueError as exc:
        raise StateError(f"invalid message role {role}") from exc
    return insert(
        db,
        "messages",
        session_id=sid,
        seq=message_seq(db, sid) + 1,
        role=role,
        content=content,
        tool_call_id=call_id,
    )


def approval_for(db, call_id):
    return db.execute("SELECT * FROM approvals WHERE call_id=?", (call_id,)).fetchone()


def transition(current, target):
    if target not in TOOL_TRANSITIONS[ToolCallStatus(current)]:
        raise StateError(f"illegal tool transition {current} -> {target}")


class SqliteStore(Database):
    @operation(write=True)
    def create_session(self, db, *, title=None, agents_md_version=None):
        return insert(
            db,
            "sessions",
            title=title,
            agents_md_version=agents_md_version,
            status="idle",
            updated_at=now(),
        )

    @operation()
    def load_session(self, db, session_id):
        return get(db, "sessions", session_id)

    @operation(write=True)
    def update_session(self, db, session_id, **fields):
        active_session(db, session_id, StateError)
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
    def record_assistant_turn(self, db, session_id, response):
        active_session(db, session_id)
        message = append(db, session_id, "assistant", response.content)
        calls = tuple(
            insert(
                db,
                "tool_calls",
                id=c.id,
                session_id=session_id,
                message_id=message.id,
                tool_name=c.name,
                arguments=c.arguments,
                status="pending",
            )
            for c in response.tool_calls
        )
        return AssistantTurn(message, calls)

    @operation()
    def list_messages(self, db, session_id, *, after_seq=0):
        return db.execute(
            "SELECT * FROM messages WHERE session_id=? AND seq>? ORDER BY seq",
            (session_id, after_seq),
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
        db.execute("UPDATE tool_calls SET status=? WHERE id=?", (status, call_id))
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
        return db.execute(sql, (to_status, call_id, from_status)).rowcount == 1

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
                dict(status=result.status, result=result.data, receipt=result.receipt),
                ensure_ascii=False,
            )
        except (ValueError, TypeError) as exc:
            raise StateError("unserializable tool result") from exc
        insert(db, "observations", tool_call_id=call_id, content=content)
        append(db, call.session_id, "tool", content, call_id)
        db.execute(
            "UPDATE tool_calls SET status=?, reversible=? WHERE id=?",
            (status, bool(result.receipt), call_id),
        )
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
        return insert(
            db,
            "approvals",
            session_id=session_id,
            call_id=call_id,
            tool_name=tool_name,
            arguments=arguments,
            description=description,
            status="pending",
        )

    @operation(write=True)
    def decide_approval(self, db, approval_id, decision, *, actor):
        approval = require(db, "approvals", approval_id)
        if approval.status != "pending":
            raise ApprovalError("approval already decided")
        active_session(db, approval.session_id)
        if require(db, "tool_calls", approval.call_id).status != "awaiting_approval":
            raise ConflictError("call no longer awaiting approval")
        decision = ApprovalDecision(decision)
        db.execute(
            "UPDATE approvals SET status=?,decided_by=?,decided_at=? WHERE id=?",
            (decision, actor, now(), approval_id),
        )
        insert(
            db,
            "audit_logs",
            session_id=approval.session_id,
            actor=actor,
            action="approval_decided",
            detail=json.dumps(
                dict(
                    approval_id=approval_id, call_id=approval.call_id, decision=decision
                )
            ),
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
            insert(
                db,
                "audit_logs",
                session_id=session_id,
                actor=actor,
                action="approval_expired",
                detail=json.dumps(dict(approval_id=row.id, call_id=row.call_id)),
            )
        return [get(db, "approvals", row.id) for row in rows]

    @operation(write=True)
    def record_audit(self, db, *, action, actor, session_id=None, detail=None):
        return insert(
            db,
            "audit_logs",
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
            return TurnState(
                sid,
                TurnStatus.FAILED,
                iteration=iteration,
                notes={"unknown_calls": inflight},
            )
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
        return insert(
            db,
            "subagent_runs",
            id=run_id,
            session_id=session_id,
            parent_task_id=parent_task_id,
            status=status,
            context_json=context_json,
        )

    @operation(write=True)
    def update_run(self, db, run_id, *, status, result_json=None):
        require(db, "subagent_runs", run_id)
        db.execute(
            "UPDATE subagent_runs SET status=?,result_json=coalesce(?,result_json) WHERE id=?",
            (status, result_json, run_id),
        )
        return get(db, "subagent_runs", run_id)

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
        require(db, "sessions", session_id)
        return insert(
            db,
            "checkpoints",
            session_id=session_id,
            seq=seq,
            state_json=state_json,
            description=description,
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
            rules[identifier] = dict(
                id=identifier,
                source_seq=seq,
                exact_text=text,
                kind=change["kind"],
                scope=change["scope"],
                task_id=task_id,
                supersedes=previous,
                status="active",
            )
        version = base_version + 1
        sequences = sorted(reviewed.union(snapshot["reviewed_seqs"]))
        db.execute(
            "INSERT INTO requirement_revisions VALUES (?,?,?,?)",
            (
                session_id,
                version,
                json.dumps(list(rules.values()), ensure_ascii=False),
                json.dumps(sequences),
            ),
        )
        insert(
            db,
            "checkpoints",
            session_id=session_id,
            seq=message_seq(db, session_id),
            description="requirements reviewed",
            state_json=json.dumps({"requirements_version": version}),
        )
        return self._requirements(db, session_id, version)

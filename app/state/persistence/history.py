"""Durable history. All helpers use the caller's transaction."""

import json
from uuid import uuid4

from app.common.exception import ConflictError, StateError
from app.common.security import redact_values

from .catalog import select_workspace, workspace
from .database import operation
from .records import active_session, insert, message_seq, now, require


def active_turn(db, sid):
    return db.execute(
        """SELECT * FROM turns WHERE session_id=?
        AND status IN ('running','paused','waiting_approval','queued')""",
        (sid,),
    ).fetchone()


def emit(db, sid, kind, *, payload=None, **links):
    # All writers acquire BEGIN IMMEDIATE before allocating the per-session cursor.
    seq = (
        db.execute(
            "SELECT coalesce(max(event_seq),0)+1 AS n FROM session_events WHERE session_id=?",
            (sid,),
        )
        .fetchone()
        .n
    )
    if "turn_id" not in links:
        turn = active_turn(db, sid)
        links["turn_id"] = turn.id if turn else None
    event = insert(
        db,
        "session_events",
        session_id=sid,
        event_seq=seq,
        event_type=kind,
        payload_json=json.dumps(redact_values(payload or {}), ensure_ascii=False),
        **links,
    )
    db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (event.created_at, sid))
    return event


def step(db, turn_id, kind, status="running"):
    if not turn_id:
        return None
    number = (
        db.execute(
            "SELECT coalesce(max(step_no),0)+1 AS n FROM turn_steps WHERE turn_id=?",
            (turn_id,),
        )
        .fetchone()
        .n
    )
    identifier = uuid4().hex
    db.execute(
        """INSERT INTO turn_steps(id,turn_id,step_no,step_type,status,started_at)
                   VALUES(?,?,?,?,?,?)""",
        (
            identifier,
            turn_id,
            number,
            kind,
            status,
            now() if status == "running" else None,
        ),
    )
    return identifier


def end_step(db, step_id, status, error=None):
    db.execute(
        "UPDATE turn_steps SET status=?,finished_at=?,error_code=? WHERE id=?",
        (status, now(), error, step_id),
    )


def set_turn(db, sid, status, reason=None):
    turn = active_turn(db, sid)
    if not turn or turn.status == status:
        return
    terminal = status in ("completed", "failed", "cancelled")
    db.execute(
        "UPDATE turns SET status=?,finished_at=?,finish_reason=? WHERE id=?",
        (
            status,
            now() if terminal else None,
            reason or (status if terminal else None),
            turn.id,
        ),
    )
    if terminal:
        for model in db.execute(
            "SELECT * FROM model_calls WHERE turn_id=? AND status='running' AND subagent_run_id IS NULL",
            (turn.id,),
        ).fetchall():
            HistoryStore._finish_model(db, model, None, "interrupted")
        db.execute(
            """UPDATE turn_steps SET status='cancelled',finished_at=?
            WHERE turn_id=? AND status IN ('pending','running') AND step_type!='model'""",
            (now(), turn.id),
        )
    kind = "turn_resumed" if status == "running" else "turn_" + status
    emit(db, sid, kind, turn_id=turn.id, payload={"reason": reason} if reason else {})


def checkpoint(db, sid, seq, phase, *, state_json=None, description=None):
    turn = active_turn(db, sid)
    if phase is None:
        turn = db.execute(
            """SELECT t.* FROM messages m JOIN turns t ON t.id=m.turn_id
            WHERE m.session_id=? AND m.seq<=? ORDER BY m.seq DESC LIMIT 1""",
            (sid, seq),
        ).fetchone()
    session = require(db, "sessions", sid)
    version = (
        db.execute(
            "SELECT coalesce(max(version),0) AS n FROM requirement_revisions WHERE session_id=?",
            (sid,),
        )
        .fetchone()
        .n
    )
    identifier = uuid4().hex
    event = emit(
        db,
        sid,
        "checkpoint_created",
        turn_id=turn.id if turn else None,
        message_seq=seq,
        payload={"checkpoint_id": identifier, "phase": phase},
    )
    if phase and state_json is None:
        pending = db.execute(
            """SELECT id FROM tool_calls WHERE turn_id=? AND status IN
           ('pending','awaiting_approval','approved','dispatched') ORDER BY rowid""",
            (event.turn_id,),
        ).fetchall()
        state_json = json.dumps(
            {
                "pending_call_ids": [r.id for r in pending],
                "requirements_version": version,
                "next_phase": phase,
            }
        )
    snapshot = db.execute(
        "SELECT id,excluded_ranges_json FROM context_snapshots WHERE session_id=? AND turn_id IS ? AND subagent_run_id IS NULL ORDER BY rowid DESC LIMIT 1",
        (sid, event.turn_id),
    ).fetchone()
    if snapshot and phase:
        details = json.loads(state_json or "{}")
        details["summary_coverage"] = json.loads(snapshot.excluded_ranges_json or "[]")
        state_json = json.dumps(details)
    return insert(
        db,
        "checkpoints",
        context_snapshot_id=snapshot.id if snapshot else None,
        workspace_id=turn.workspace_id if turn else session.workspace_id,
        id=identifier,
        session_id=sid,
        seq=seq,
        state_json=state_json,
        description=description,
        turn_id=event.turn_id,
        event_seq=event.event_seq,
        cwd=turn.cwd if turn else session.cwd,
        requirements_version=version,
        next_phase=phase,
    )


def page(limit):
    if not 1 <= limit <= 1000:
        raise StateError("limit must be between 1 and 1000")
    return limit


class HistoryStore:
    @operation(write=True)
    def start_turn(self, db, session_id, content):
        session = active_session(db, session_id)
        if active_turn(db, session_id) or self._project(db, session_id, recover=False):
            raise ConflictError("session has an unfinished turn")
        number = (
            db.execute(
                "SELECT coalesce(max(turn_no),0)+1 AS n FROM turns WHERE session_id=?",
                (session_id,),
            )
            .fetchone()
            .n
        )
        if not session.workspace_id and not session.cwd and self.workspace:
            default = workspace(db, self.workspace)
            db.execute(
                "UPDATE sessions SET workspace_id=?,cwd=? WHERE id=?",
                (default.id, default.root_path, session_id),
            )
            session = require(db, "sessions", session_id)
            emit(
                db,
                session_id,
                "workspace_changed",
                payload={"workspace_id": default.id, "cwd": default.root_path},
            )
        if session.workspace_id and (
            session.cwd != self.workspace
            or require(db, "workspaces", session.workspace_id).is_archived
        ):
            select_workspace(db, session.workspace_id, session.cwd)
        tid = uuid4().hex
        msg = insert(
            db,
            "messages",
            session_id=session_id,
            turn_id=tid,
            role="user",
            content=content,
            seq=message_seq(db, session_id) + 1,
        )
        db.execute(
            """INSERT INTO turns(id,session_id,turn_no,user_message_id,status,started_at,cwd,requirements_version,workspace_id)
           VALUES(?,?,?,?,'running',?,?,?,?)""",
            (
                tid,
                session_id,
                number,
                msg.id,
                msg.created_at,
                session.cwd,
                self._requirements(db, session_id)["version"],
                session.workspace_id,
            ),
        )
        db.execute("UPDATE sessions SET status='open' WHERE id=?", (session_id,))
        emit(
            db,
            session_id,
            "turn_started",
            message_seq=msg.seq,
            payload={"turn_no": number, "cwd": session.cwd},
        )
        emit(db, session_id, "user_message", message_seq=msg.seq)
        return msg

    @operation(write=True)
    def pause_turn(self, db, session_id, reason, *, snapshot=None):
        turn = active_turn(db, session_id)
        if snapshot is not None:
            saved = insert(
                db,
                "context_snapshots",
                session_id=session_id,
                turn_id=turn.id if turn else None,
                prefix_hash=require(db, "sessions", session_id).prefix_hash,
                blocked_reason=reason,
                **snapshot,
            )
            emit(
                db,
                session_id,
                "coverage_failed"
                if snapshot["coverage_passed"] is False
                else "context_blocked",
                payload={"snapshot_id": saved.id, "reason": reason},
            )
        set_turn(db, session_id, "paused", reason)
        checkpoint(db, session_id, message_seq(db, session_id), "paused")

    @operation(write=True)
    def resume_history(self, db, session_id):
        turn = active_turn(db, session_id)
        if not turn:
            return
        if turn.status == "running":
            emit(db, session_id, "turn_resumed")
        else:
            set_turn(db, session_id, "running")
        db.execute("UPDATE sessions SET status='open' WHERE id=?", (session_id,))
        for call in db.execute(
            "SELECT * FROM model_calls WHERE turn_id=? AND status='running' AND subagent_run_id IS NULL",
            (turn.id,),
        ).fetchall():
            self._finish_model(db, call, None, "interrupted")

    @operation()
    def current_turn_id(self, db, session_id):
        return getattr(active_turn(db, session_id), "id", None)

    @operation(write=True)
    def begin_model(
        self, db, session_id, provider, model, *, run_id=None, snapshot=None
    ):
        turn = active_turn(db, session_id)
        tid = turn.id if turn else None
        if run_id:
            run = require(db, "subagent_runs", run_id)
            if run.session_id != session_id or run.status != "running":
                raise ConflictError("subagent run is not active in this session")
            tid = run.turn_id
        previous = db.execute(
            """SELECT status,attempt_no FROM model_calls WHERE session_id=? AND turn_id IS ?
             AND subagent_run_id IS ? ORDER BY rowid DESC LIMIT 1""",
            (session_id, tid, run_id),
        ).fetchone()
        attempt = (
            previous.attempt_no + 1
            if previous and previous.status == "interrupted"
            else 1
        )
        if snapshot is not None and not run_id:
            if (
                snapshot["requirements_version"]
                != self._requirements(db, session_id)["version"]
            ):
                raise ConflictError(
                    "Requirements changed during request preparation; resume to rebuild"
                )
            context_step = step(db, tid, "context")
            end_step(db, context_step, "completed")
        step_id = step(db, tid, "model")
        call = insert(
            db,
            "model_calls",
            session_id=session_id,
            turn_id=tid,
            step_id=step_id,
            started_at=now(),
            provider=provider,
            model=model,
            subagent_run_id=run_id,
            status="running",
            attempt_no=attempt,
        )
        if snapshot is not None:
            saved = insert(
                db,
                "context_snapshots",
                session_id=session_id,
                turn_id=tid,
                model_call_id=call.id,
                subagent_run_id=run_id,
                prefix_hash=None
                if run_id
                else require(db, "sessions", session_id).prefix_hash,
                **snapshot,
            )
            emit(
                db,
                session_id,
                "context_prepared",
                turn_id=tid,
                step_id=step_id if run_id else context_step,
                model_call_id=call.id,
                subagent_run_id=run_id,
                payload={
                    "snapshot_id": saved.id,
                    "summary_message_id": snapshot.get("summary_message_id"),
                    "trimmed": bool(
                        json.loads(snapshot.get("excluded_ranges_json") or "[]")
                    ),
                },
            )
        emit(
            db,
            session_id,
            "model_retried" if attempt > 1 else "model_requested",
            turn_id=tid,
            step_id=step_id,
            model_call_id=call.id,
            subagent_run_id=run_id,
            payload={"attempt": attempt, "provider": provider, "model": model},
        )
        return call.id

    @operation(write=True)
    def finish_model(self, db, call_id, response=None, error=None):
        self._finish_model(db, require(db, "model_calls", call_id), response, error)

    @staticmethod
    def _finish_model(db, call, response, error):
        if call.status != "running":
            raise ConflictError("model call already closed")
        status = "completed"
        if error:
            status = "interrupted" if error == "interrupted" else "failed"
        usage = response.usage if response else {}
        total = usage.get("total_tokens")
        if total is None and response and response.tokens and not usage:
            total = response.tokens
        db.execute(
            """UPDATE model_calls SET status=?,finished_at=?,finish_reason=?,error_code=?,
            request_id=?,model=coalesce(?,model),provider=coalesce(?,provider),input_tokens=?,output_tokens=?,
            total_tokens=?,cached_input_tokens=?,cache_write_tokens=?,reasoning_tokens=?,usage_json=? WHERE id=?""",
            (
                status,
                now(),
                getattr(response, "finish_reason", None),
                error,
                getattr(response, "request_id", None),
                getattr(response, "model", None),
                getattr(response, "provider", None),
                usage.get("input_tokens"),
                usage.get("output_tokens"),
                total,
                usage.get("cached_input_tokens"),
                usage.get("cache_write_tokens"),
                usage.get("reasoning_tokens"),
                json.dumps(usage) if usage else None,
                call.id,
            ),
        )
        if call.subagent_run_id:
            db.execute(
                "UPDATE subagent_runs SET provider=?,model=? WHERE id=?",
                (
                    getattr(response, "provider", None) or call.provider,
                    getattr(response, "model", None) or call.model,
                    call.subagent_run_id,
                ),
            )
        else:
            db.execute(
                "UPDATE turns SET provider=?,model=? WHERE id=?",
                (
                    getattr(response, "provider", None) or call.provider,
                    getattr(response, "model", None) or call.model,
                    call.turn_id,
                ),
            )
        end_step(db, call.step_id, status, error)
        emit(
            db,
            call.session_id,
            "model_" + status,
            turn_id=call.turn_id,
            step_id=call.step_id,
            model_call_id=call.id,
            subagent_run_id=call.subagent_run_id,
            payload={"total_tokens": total, "error_code": error},
        )

    @operation(write=True)
    def subagent_tool_event(self, db, run_id, call_id, name, status):
        run = require(db, "subagent_runs", run_id)
        emit(
            db,
            run.session_id,
            "subagent_tool_" + status,
            turn_id=run.turn_id,
            subagent_run_id=run_id,
            tool_call_id=call_id,
            payload={"name": name},
        )

    @operation()
    def list_events(
        self, db, session_id, after_event_seq=0, limit=100, *, turn_id=None
    ):
        return db.execute(
            "SELECT * FROM session_events WHERE session_id=? AND event_seq>? AND (? IS NULL OR turn_id=?) ORDER BY event_seq LIMIT ?",
            (session_id, after_event_seq, turn_id, turn_id, page(limit)),
        ).fetchall()

    @operation()
    def list_turns(self, db, session_id, *, after_turn_no=0, limit=100):
        return db.execute(
            "SELECT * FROM v_turn_history WHERE session_id=? AND turn_no>? ORDER BY turn_no LIMIT ?",
            (session_id, after_turn_no, page(limit)),
        ).fetchall()

    @operation()
    def get_turn(self, db, session_id, turn_id):
        return db.execute(
            "SELECT * FROM v_turn_history WHERE id=? AND session_id=?",
            (turn_id, session_id),
        ).fetchone()

    @operation()
    def list_steps(self, db, turn_id):
        return db.execute(
            "SELECT * FROM turn_steps WHERE turn_id=? ORDER BY step_no", (turn_id,)
        ).fetchall()

    @operation()
    def list_model_calls(self, db, session_id, *, turn_id=None):
        return db.execute(
            """SELECT * FROM model_calls WHERE session_id=? AND (? IS NULL OR turn_id=?)
                             ORDER BY rowid""",
            (session_id, turn_id, turn_id),
        ).fetchall()

    @operation()
    def get_session_usage(self, db, session_id):
        return db.execute(
            "SELECT * FROM v_session_usage WHERE session_id=?", (session_id,)
        ).fetchone()

    @operation()
    def list_tool_history(self, db, session_id, *, turn_id=None):
        return db.execute(
            "SELECT * FROM v_tool_history WHERE session_id=? AND (? IS NULL OR turn_id=?) ORDER BY created_at,id",
            (session_id, turn_id, turn_id),
        ).fetchall()

    @operation()
    def list_subagent_runs(self, db, session_id):
        return db.execute(
            "SELECT * FROM v_subagent_overview WHERE session_id=? ORDER BY created_at,id",
            (session_id,),
        ).fetchall()

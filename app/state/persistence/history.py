"""Durable history. All helpers use the caller's transaction."""

import json
from uuid import uuid4

from app.common.exception import ConflictError, StateError
from app.common.security import redact_values

from .database import operation
from .records import active_session, insert, message_seq, now, require

TERMINAL_TURN_STATUSES = frozenset({"completed", "failed", "cancelled"})
"""Turn states that are settled.  A terminal turn is never continued in place."""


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
    return insert(
        db,
        "checkpoints",
        id=identifier,
        session_id=sid,
        workspace_id=session.workspace_id,
        context_snapshot_id=db.execute(
            "SELECT (SELECT id FROM context_snapshots WHERE session_id=? "
            "AND (? IS NULL OR turn_id=?) ORDER BY rowid DESC LIMIT 1) AS latest",
            (sid, event.turn_id, event.turn_id)
        ).fetchone().latest,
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
        if active_turn(db, session_id) is not None:
            raise ConflictError("session has an unfinished turn")
        # A turn the engine already settled as failed/completed/cancelled is not
        # an unfinished boundary: its trailing user/tool messages are its own
        # history, not a hidden in-flight turn.  Only databases without such a
        # row (legacy histories) must fall back to the message projection.
        settled = db.execute(
            "SELECT status FROM turns WHERE session_id=? ORDER BY turn_no DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if settled is None or settled.status not in TERMINAL_TURN_STATUSES:
            if self._project(db, session_id, recover=False):
                raise ConflictError("session has an unfinished turn")
        number = (
            db.execute(
                "SELECT coalesce(max(turn_no),0)+1 AS n FROM turns WHERE session_id=?",
                (session_id,),
            )
            .fetchone()
            .n
        )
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
            """INSERT INTO turns(id,session_id,turn_no,user_message_id,status,started_at,cwd,workspace_id,requirements_version)
           VALUES(?,?,?,?,'running',?,?,?,?)""",
            (
                tid,
                session_id,
                number,
                msg.id,
                msg.created_at,
                session.cwd,
                session.workspace_id,
                self._requirements(db, session_id)["version"],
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
    def pause_turn(self, db, session_id, reason):
        set_turn(db, session_id, "paused", reason)
        checkpoint(db, session_id, message_seq(db, session_id), "paused")

    @operation(write=True)
    def complete_turn(self, db, session_id, reason=None):
        """Finish the active turn and the session as one unit.

        ``record_assistant_turn`` completes a turn that requested no tools.  The
        Web engine may still spend one more iteration on a merged background
        result, so it appends that answer with ``append_message`` and calls this
        method only when the turn is really over.
        """

        active_session(db, session_id)
        turn = active_turn(db, session_id)
        if turn is not None:
            set_turn(db, session_id, "completed", reason)
        db.execute(
            "UPDATE sessions SET status='completed', updated_at=? WHERE id=?",
            (now(), session_id),
        )
        if turn is None:
            emit(db, session_id, "turn_completed", payload={"reason": reason} if reason else {})
        return require(db, "sessions", session_id)

    @operation(write=True)
    def fail_turn(self, db, session_id, reason=None):
        """Settle a failed turn without disabling an otherwise healthy session.

        The Web engine only reports this outcome after its own failure handling
        ran: the calls it refused are recorded as ``denied`` and every call it
        dispatched has an observation.  Such a failure is *settled*; the session
        must stay usable for the next explicit prompt while the failed turn and
        its event history stay exactly as recorded.

        Uncertain side effects are the exception.  A ``dispatched`` call without
        an observation (or one already marked ``unknown``) may or may not have
        written, so the session stays ``failed`` and blocks both resumption and
        implicit re-dispatch, exactly like startup recovery does.
        """

        active_session(db, session_id)
        turn = active_turn(db, session_id)
        if turn is None:
            # Already settled (the approval denial path, startup recovery or a
            # concurrent failure won); never reopen or rewrite a closed turn.
            return require(db, "sessions", session_id)
        uncertain = db.execute(
            """SELECT count(*) AS n FROM tool_calls c WHERE c.turn_id=? AND
            (c.status='unknown' OR (c.status='dispatched' AND NOT EXISTS
             (SELECT 1 FROM observations o WHERE o.tool_call_id=c.id)))""",
            (turn.id,),
        ).fetchone().n
        set_turn(db, session_id, "failed", reason or "turn_failed")
        db.execute(
            "UPDATE sessions SET status=?, updated_at=? WHERE id=?",
            ("failed" if uncertain else "open", now(), session_id),
        )
        return require(db, "sessions", session_id)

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

    @operation(write=True)
    def record_blocked_context(self, db, session_id, turn_id, snapshot):
        turn = require(db, "turns", turn_id)
        if turn.session_id != session_id or not snapshot.get("blocked_reason"):
            raise ConflictError("invalid blocked context")
        insert(db, "context_snapshots", session_id=session_id, turn_id=turn_id, **snapshot)

    @operation()
    def latest_context(self, db, session_id):
        return db.execute(
            "SELECT estimated_tokens,token_budget,coverage_passed,blocked_reason,requirements_version "
            "FROM context_snapshots WHERE session_id=? ORDER BY rowid DESC LIMIT 1",
            (session_id,)).fetchone()

    @operation()
    def list_session_overviews(self, db, *, workspace_id=None, limit=100):
        return db.execute("SELECT id,workspace_id,title,status,tool_count,total_tokens,latest_turn_status,"
                          "last_event_seq,last_activity_at FROM v_session_overview "
                          "WHERE (? IS NULL OR workspace_id=?) ORDER BY last_activity_at DESC LIMIT ?",
                          (workspace_id, workspace_id, page(limit))).fetchall()

    @operation()
    def list_context_history(self, db, session_id, *, turn_id=None):
        return db.execute(
            "SELECT * FROM v_context_history WHERE session_id=? AND (? IS NULL OR turn_id=?) "
            "ORDER BY created_at, (SELECT rowid FROM context_snapshots s WHERE s.id=v_context_history.id)",
            (session_id, turn_id, turn_id)).fetchall()

    @operation(write=True)
    def subagent_tool_event(self, db, run_id, call_id, name, status):
        run = require(db, "subagent_runs", run_id)
        emit(db, run.session_id, "subagent_tool_" + status, turn_id=run.turn_id,
             subagent_run_id=run_id, tool_call_id=run_id + ":" + call_id,
             payload={"name": name, "status": status})

    @operation(write=True)
    def begin_model(self, db, session_id, provider, model, *, run_id=None, snapshot=None):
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
        if tid and not run_id:
            db.execute("UPDATE turns SET provider=?,model=? WHERE id=?", (provider, model, tid))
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
        if snapshot is not None:
            # In-turn tool results are protected from trimming. Replace the
            # engine's temporary indexes with their committed message sequences.
            spans = json.loads(snapshot["included_ranges_json"])
            last = spans[-1][1] if spans else 0
            for row in db.execute("SELECT seq FROM messages WHERE session_id=? AND turn_id=? "
                                  "AND seq>? AND role IN ('assistant','tool') ORDER BY seq",
                                  (session_id, tid, last)):
                if spans and spans[-1][1] + 1 == row.seq:
                    spans[-1][1] = row.seq
                else:
                    spans.append([row.seq, row.seq])
            snapshot = {**snapshot, "included_ranges_json": json.dumps(spans)}
            insert(db, "context_snapshots", session_id=session_id, turn_id=tid,
                   model_call_id=call.id, subagent_run_id=run_id, **snapshot)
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
        # Current ModelResponse may not carry vendor usage; persist only what exists.
        usage = getattr(response, "usage", None) or {}
        total = usage.get("total_tokens")
        if total is None and response is not None and getattr(response, "tokens", 0) and not usage:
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

    @operation()
    def list_events(self, db, session_id, after_event_seq=0, limit=100, *, turn_id=None):
        return db.execute(
            "SELECT * FROM session_events WHERE session_id=? AND event_seq>? "
            "AND (? IS NULL OR turn_id=?) ORDER BY event_seq LIMIT ?",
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
    def find_turn(self, db, turn_id):
        """Look up one turn without knowing its session (Web run history)."""

        return db.execute(
            "SELECT * FROM v_turn_history WHERE id=?", (turn_id,)
        ).fetchone()

    @operation()
    def latest_turn(self, db, session_id):
        """Newest turn in one session (startup recovery must not page history)."""

        return db.execute(
            """SELECT * FROM v_turn_history WHERE session_id=?
            ORDER BY turn_no DESC LIMIT 1""",
            (session_id,),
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
    def list_tool_history(self, db, session_id):
        return db.execute(
            "SELECT * FROM v_tool_history WHERE session_id=? ORDER BY created_at,id",
            (session_id,),
        ).fetchall()

    @operation()
    def list_subagent_runs(self, db, session_id):
        return db.execute(
            "SELECT * FROM v_subagent_overview WHERE session_id=? ORDER BY created_at,id",
            (session_id,),
        ).fetchall()

    # --- durable Web turn metadata and private resumable payloads ------
    @staticmethod
    def _resume_tables(db, *, create=False):
        """Lazily add the additive private resume tables (schema stays v2).

        ``web_turn_resume`` keeps the public run metadata needed to rebuild a
        turn after a restart (selected tools, permission, resolved model profile,
        attachment metadata and locked skill selection).  ``web_tool_payloads``
        is the backend-only channel for a sensitive call's raw arguments while
        that call can still be resumed; it is never part of a public read model
        and is deleted when the call/turn settles.
        """

        if not create:
            present = db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='web_turn_resume'"
            ).fetchone()
            return bool(present)
        db.execute(
            """CREATE TABLE IF NOT EXISTS web_turn_resume (
                turn_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                selected_tools TEXT NOT NULL,
                permission TEXT NOT NULL,
                profile_json TEXT,
                attachments_json TEXT,
                skills_json TEXT,
                prompt TEXT,
                created_at INTEGER,
                agents_md_version TEXT,
                prefix_hash TEXT
            )"""
        )
        # This optional table predates per-turn context. Keep old rows readable
        # as-is, and extend the table on the next metadata write without backfill.
        columns = {row.name for row in db.execute("PRAGMA table_info(web_turn_resume)")}
        for name in ("agents_md_version", "prefix_hash"):
            if name not in columns:
                db.execute(f"ALTER TABLE web_turn_resume ADD COLUMN {name} TEXT")
        db.execute(
            """CREATE TABLE IF NOT EXISTS web_tool_payloads (
                call_id TEXT PRIMARY KEY,
                raw_arguments TEXT NOT NULL,
                created_at INTEGER
            )"""
        )
        return True

    @operation(write=True)
    def save_turn_resume(
        self,
        db,
        turn_id,
        session_id,
        *,
        selected_tools,
        permission,
        profile=None,
        attachments=None,
        skills=None,
        prompt=None,
        agents_md_version=None,
        prefix_hash=None,
    ):
        self._resume_tables(db, create=True)
        db.execute(
            """INSERT INTO web_turn_resume
               (turn_id,session_id,selected_tools,permission,profile_json,
                attachments_json,skills_json,prompt,created_at,agents_md_version,prefix_hash)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(turn_id) DO UPDATE SET
                 session_id=excluded.session_id,
                 selected_tools=excluded.selected_tools,
                 permission=excluded.permission,
                 profile_json=excluded.profile_json,
                 attachments_json=excluded.attachments_json,
                 skills_json=excluded.skills_json,
                 prompt=excluded.prompt,
                 agents_md_version=excluded.agents_md_version,
                 prefix_hash=excluded.prefix_hash""",
            (
                turn_id,
                session_id,
                json.dumps(list(selected_tools or ()), ensure_ascii=False),
                permission,
                json.dumps(profile, ensure_ascii=False) if profile is not None else None,
                json.dumps(list(attachments or ()), ensure_ascii=False),
                json.dumps(list(skills or ()), ensure_ascii=False),
                prompt,
                now(),
                agents_md_version,
                prefix_hash,
            ),
        )
        return db.execute(
            "SELECT * FROM web_turn_resume WHERE turn_id=?", (turn_id,)
        ).fetchone()

    @operation()
    def automatic_writes(self, db, session_id):
        # A write reaches the compensation guard only after the permission gate.
        # The locked turn policy also covers its delegated calls.
        if not self._resume_tables(db):
            return []
        return db.execute(
            """SELECT c.checkpoint_id, c.turn_id, c.detail, c.created_at, r.permission
               FROM compensations c JOIN web_turn_resume r
                 ON r.turn_id=c.turn_id AND r.session_id=c.session_id
               WHERE c.session_id=? AND c.tool_name='write_file'
                 AND c.status!='reverted' AND r.permission IN ('workspace_write','full_access')
               ORDER BY c.rowid""", (session_id,)
        ).fetchall()

    @operation()
    def load_turn_resume(self, db, turn_id):
        if not self._resume_tables(db):
            return None
        return db.execute(
            "SELECT * FROM web_turn_resume WHERE turn_id=?", (turn_id,)
        ).fetchone()

    @operation(write=True)
    def save_tool_payload(self, db, call_id, raw_arguments):
        self._resume_tables(db, create=True)
        db.execute(
            """INSERT INTO web_tool_payloads(call_id,raw_arguments,created_at)
               VALUES(?,?,?)
               ON CONFLICT(call_id) DO UPDATE SET
                 raw_arguments=excluded.raw_arguments""",
            (call_id, raw_arguments, now()),
        )
        return raw_arguments

    @operation()
    def load_tool_payload(self, db, call_id):
        present = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='web_tool_payloads'"
        ).fetchone()
        if not present:
            return None
        row = db.execute(
            "SELECT raw_arguments FROM web_tool_payloads WHERE call_id=?", (call_id,)
        ).fetchone()
        return row.raw_arguments if row is not None else None

    @operation(write=True)
    def delete_tool_payload(self, db, call_id):
        present = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='web_tool_payloads'"
        ).fetchone()
        if not present:
            return 0
        return db.execute(
            "DELETE FROM web_tool_payloads WHERE call_id=?", (call_id,)
        ).rowcount

    @operation(write=True)
    def clear_turn_payloads(self, db, session_id, turn_id):
        present = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='web_tool_payloads'"
        ).fetchone()
        if not present:
            return 0
        return db.execute(
            """DELETE FROM web_tool_payloads WHERE call_id IN
               (SELECT id FROM tool_calls WHERE session_id=? AND turn_id=?)""",
            (session_id, turn_id),
        ).rowcount

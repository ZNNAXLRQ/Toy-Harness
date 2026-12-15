"""Install the canonical schema and backfill only facts recoverable from old history."""

import sqlite3
from contextlib import closing
from uuid import uuid4

from app.common.api.state_store import OPEN_TOOL_STATUSES
from app.common.exception import StateError


def _infer_open_turn(db, session_id, session_status):
    """Project the newest legacy turn without writing side effects.

    Mirrors ``SqliteStore._project(recover=False)``: a final assistant answer with
    no unfinished call means the old session was merely left open, while a trailing
    user/tool message or an open call still needs recovery.
    """
    if session_status != "open":
        return {"abandoned": "cancelled", "idle": "historical"}.get(
            session_status, session_status
        )
    last_user_seq = db.execute(
        "SELECT coalesce(max(seq),0) FROM messages WHERE session_id=? AND role='user'",
        (session_id,),
    ).fetchone()[0]
    call_statuses = {
        row[0]
        for row in db.execute(
            """SELECT status FROM tool_calls WHERE session_id=? AND (message_id IS NULL OR
            message_id IN (SELECT id FROM messages WHERE session_id=? AND seq>?))""",
            (session_id, session_id, last_user_seq),
        )
    }
    if "denied" in call_statuses:
        return "historical"
    if "awaiting_approval" in call_statuses:
        return "waiting_approval"
    tail = db.execute(
        """SELECT role FROM messages WHERE session_id=? AND role NOT IN ('summary','system')
        ORDER BY seq DESC LIMIT 1""",
        (session_id,),
    ).fetchone()
    if call_statuses & OPEN_TOOL_STATUSES or (tail and tail[0] in ("user", "tool")):
        return "running"
    return "historical"


def _settle_last_turns(db):
    rows = db.execute(
        """SELECT t.id, t.session_id, s.status FROM turns t JOIN sessions s ON s.id=t.session_id
        WHERE t.turn_no=(SELECT max(turn_no) FROM turns WHERE session_id=t.session_id)
        AND s.status IS NOT NULL"""
    ).fetchall()
    for turn_id, session_id, session_status in rows:
        db.execute(
            "UPDATE turns SET status=? WHERE id=?",
            (_infer_open_turn(db, session_id, session_status), turn_id),
        )


def backfill(db):
    db.execute("""INSERT INTO turns(id,session_id,turn_no,user_message_id,status,started_at,inferred)
        SELECT lower(hex(randomblob(16))),session_id,
        row_number() OVER (PARTITION BY session_id ORDER BY seq),id,'historical',created_at,1
        FROM messages WHERE role='user'""")
    db.execute("""UPDATE messages AS m SET turn_id=(
        SELECT t.id FROM messages u JOIN turns t ON t.user_message_id=u.id
        WHERE u.session_id=m.session_id AND u.role='user' AND u.seq<=m.seq
        ORDER BY u.seq DESC LIMIT 1)""")
    db.execute(
        """UPDATE tool_calls SET turn_id=(SELECT turn_id FROM messages WHERE id=message_id)"""
    )
    db.execute(
        """UPDATE approvals SET turn_id=(SELECT turn_id FROM tool_calls WHERE id=call_id)"""
    )
    _settle_last_turns(db)


def migrate(db, path, schema):
    def statements():
        """Yield complete SQL statements from the canonical schema file."""

        statement = ""
        for line in schema.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                yield statement
                statement = ""

    def additive_statements():
        """The additive part of the schema introduced after database version 2.

        Version 2 databases predate the workspace registry and the write
        compensation ledger.  Keep their version and history untouched, but
        apply the idempotent DDL so manually initialised and upgraded
        databases converge on the same tables.
        """

        tokens = ("workspaces", "one_default_workspace", "compensations",
                  "rollback_actions")
        for statement in statements():
            lowered = statement.lower()
            if any(token in lowered for token in tokens):
                yield statement

    def ensure_additive():
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] != 2:
                return
            for statement in additive_statements():
                db.execute(statement)

    version = db.execute("PRAGMA user_version").fetchone()[0]
    existing = {
        r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if version == 2:
        if existing and not {"sessions", "messages", "tool_calls", "approvals"} <= existing:
            raise StateError("Unrecognized database")
        ensure_additive()
        return
    if version not in (0, 1):
        raise StateError(f"Unsupported database version {version}")
    if existing:
        if not {"sessions", "messages", "tool_calls", "approvals"} <= existing:
            raise StateError("Unrecognized database")
        backup = path.with_name(f"{path.name}.{uuid4().hex}.pre-v2.bak")
        with closing(sqlite3.connect(backup)) as target:
            db.backup(target)
    # executescript implicitly commits pending transactions. Execute complete statements separately.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA user_version").fetchone()[0] == 2:
            return
        if existing:
            with closing(sqlite3.connect(":memory:")) as template:
                template.executescript(schema)
                for (table,) in template.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ):
                    if table not in existing:
                        continue
                    columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                    for _, name, kind, *_ in template.execute(
                        f"PRAGMA table_info({table})"
                    ):
                        if name not in columns:
                            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        for statement in statements():
            db.execute(statement)
        if existing:
            backfill(db)

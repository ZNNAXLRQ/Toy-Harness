"""Install the canonical schema and backfill only facts recoverable from old history."""

import sqlite3
from contextlib import closing
from uuid import uuid4

from app.common.exception import StateError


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
    db.execute("""UPDATE turns AS t SET status=(
        SELECT CASE s.status WHEN 'open' THEN 'running' WHEN 'abandoned' THEN 'cancelled'
        WHEN 'idle' THEN 'historical' ELSE s.status END FROM sessions s WHERE s.id=t.session_id)
        WHERE t.turn_no=(SELECT max(turn_no) FROM turns WHERE session_id=t.session_id)
        AND EXISTS(SELECT 1 FROM sessions WHERE id=t.session_id AND status IS NOT NULL)""")


def migrate(db, path, schema):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == 3:
        return
    if version not in (0, 1, 2):
        raise StateError(f"Unsupported database version {version}")
    existing = {
        r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if existing:
        if not {"sessions", "messages", "tool_calls", "approvals"} <= existing:
            raise StateError("Unrecognized database")
        backup = path.with_name(f"{path.name}.{uuid4().hex}.pre-v3.bak")
        with closing(sqlite3.connect(backup)) as target:
            db.backup(target)
    # executescript implicitly commits pending transactions. Execute complete statements separately.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA user_version").fetchone()[0] == 3:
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
        db.execute("DROP VIEW IF EXISTS v_tool_history")
        statement = ""
        for line in schema.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                db.execute(statement)
                statement = ""
        if existing and "turns" not in existing:
            backfill(db)
        db.execute("UPDATE sessions SET is_pinned=0 WHERE is_pinned IS NULL")
        db.execute(
            "UPDATE sessions SET approval_policy='default' WHERE approval_policy IS NULL"
        )
        for (cwd,) in db.execute("""SELECT cwd FROM sessions WHERE cwd IS NOT NULL
            UNION SELECT cwd FROM turns WHERE cwd IS NOT NULL
            UNION SELECT cwd FROM checkpoints WHERE cwd IS NOT NULL""").fetchall():
            db.execute(
                """INSERT OR IGNORE INTO workspaces(id,root_path,name,created_at,updated_at)
                VALUES (?,?,?,unixepoch()*1000,unixepoch()*1000)""",
                (uuid4().hex, cwd, cwd),
            )
        for table in ("sessions", "turns", "checkpoints"):
            db.execute(f"""UPDATE {table} SET workspace_id=(SELECT id FROM workspaces WHERE root_path={table}.cwd)
                          WHERE workspace_id IS NULL AND cwd IS NOT NULL""")

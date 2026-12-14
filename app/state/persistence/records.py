import time
from uuid import uuid4

from app.common.api.state_store import TERMINAL_SESSION_STATUSES
from app.common.exception import ConflictError, NotFoundError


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

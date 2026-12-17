"""SQLite persistence: migration, idempotent reopen, transaction and cursor drift."""

import asyncio
import json
import sqlite3

import pytest

from app.common.api.llm_provider import ModelResponse, ModelToolCall
from app.common.api.state_store import ToolCallStatus, TurnStatus
from app.common.exception import ConflictError
from app.core.config.settings import HarnessSettings
from app.state.persistence.factory import create_stores
from app.state.persistence.store import SqliteStore

# The schema shipped before the SQLite branch (base 04e0a2a), kept verbatim so the
# upgrade path is exercised against the exact old shape rather than a mock.
LEGACY_SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, title TEXT, status TEXT, agents_md_version TEXT,
    prefix_hash TEXT, created_at INTEGER, updated_at INTEGER
);
CREATE TABLE messages (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, seq INTEGER NOT NULL,
    role TEXT NOT NULL, content TEXT, tool_call_id TEXT, created_at INTEGER
);
CREATE TABLE tool_calls (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, message_id TEXT,
    tool_name TEXT NOT NULL, arguments TEXT, status TEXT, reversible INTEGER,
    created_at INTEGER
);
CREATE TABLE observations (
    id TEXT PRIMARY KEY, tool_call_id TEXT NOT NULL, content TEXT, created_at INTEGER
);
CREATE TABLE checkpoints (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, seq INTEGER, state_json TEXT,
    description TEXT, created_at INTEGER
);
CREATE TABLE audit_logs (
    id TEXT PRIMARY KEY, session_id TEXT, actor TEXT, action TEXT, detail TEXT,
    created_at INTEGER
);
CREATE TABLE subagent_runs (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, parent_task_id TEXT, status TEXT,
    context_json TEXT, result_json TEXT, created_at INTEGER
);
CREATE TABLE approvals (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL, arguments TEXT, description TEXT, status TEXT NOT NULL,
    decided_by TEXT, created_at INTEGER, decided_at INTEGER, UNIQUE (call_id)
);
CREATE INDEX idx_messages_session ON messages(session_id, seq);
CREATE UNIQUE INDEX uq_messages_session_seq ON messages(session_id, seq);
"""


def write_legacy_sample(path):
    with sqlite3.connect(path) as db:
        db.executescript(LEGACY_SCHEMA)
        db.execute(
            "INSERT INTO sessions VALUES ('s', 'old', 'open', 'v1', 'p', 100, 200)"
        )
        db.executemany(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?)",
            [
                ("m1", "s", 1, "user", "save the report", None, 101),
                ("m2", "s", 2, "assistant", "writing", None, 102),
                ("m3", "s", 3, "user", "now verify", None, 103),
                ("m4", "s", 4, "tool", '{"status":"success"}', "c1", 104),
            ],
        )
        db.execute(
            "INSERT INTO tool_calls VALUES ('c1','s','m2','write_file','{}','completed',0,102)"
        )
        db.execute(
            "INSERT INTO approvals VALUES ('a1','s','c1','write_file','{}','d','approved','teacher',102,103)"
        )
        db.execute(
            "INSERT INTO audit_logs VALUES ('u1','s','teacher','approval_decided','{}',103)"
        )


def backup_files(path):
    return sorted(path.parent.glob("*.bak"))


def finish_legacy_open_session(path):
    """Old loop stored the final answer but left the session row ``open``."""
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO messages VALUES ('m5','s',5,'assistant','verified',NULL,105)"
        )


def park_legacy_call_for_approval(path):
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO messages VALUES ('m5','s',5,'assistant','need approval',NULL,105)"
        )
        db.execute(
            "INSERT INTO tool_calls VALUES ('c2','s','m5','write_file','{}','awaiting_approval',0,105)"
        )
        db.execute(
            "INSERT INTO approvals VALUES ('a2','s','c2','write_file','{}','d','pending',NULL,105,NULL)"
        )


def leave_legacy_call_dispatched(path):
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO messages VALUES ('m5','s',5,'assistant','working',NULL,105)"
        )
        db.execute(
            "INSERT INTO tool_calls VALUES ('c2','s','m5','write_file','{}','dispatched',0,105)"
        )


async def test_review_survives_reopen_and_stale_review_cannot_overwrite(tmp_path):
    path = tmp_path / "state.db"
    store = SqliteStore(path)
    sid = (await store.create_session()).id
    msg = await store.append_message(sid, "user", "只改 src，不改测试")
    rule = dict(
        source_seq=msg.seq, exact_text="不改测试", kind="constraint", scope="session"
    )
    review = await store.review_requirements(
        sid, base_version=0, reviewed_seqs=[msg.seq], changes=[rule]
    )
    reopened = SqliteStore(path)
    assert await reopened.load_requirements(sid) == review
    with pytest.raises(ConflictError):
        await reopened.review_requirements(
            sid, base_version=0, reviewed_seqs=[], changes=[]
        )
    checkpoints = await reopened.list_checkpoints(sid)
    assert len(checkpoints) == 1
    assert json.loads(checkpoints[0].state_json)["requirements_version"] == 1


async def test_independent_stores_claim_once_and_recover_unknown(tmp_path):
    path = tmp_path / "state.db"
    first = SqliteStore(path)
    second = SqliteStore(path)
    sid = (await first.create_session()).id
    await first.append_message(sid, "user", "run")
    await first.record_assistant_turn(
        sid, ModelResponse(tool_calls=[ModelToolCall("c1", "tool", "{}")])
    )
    results = await asyncio.gather(
        *(
            store.claim_tool_call(
                "c1",
                from_status=ToolCallStatus.PENDING,
                to_status=ToolCallStatus.DISPATCHED,
            )
            for store in (first, second)
        )
    )
    assert sorted(results) == [False, True]
    reopened = SqliteStore(path)
    assert (await reopened.peek_open_turn(sid)).notes["in_flight"] == ["c1"]
    assert (await reopened.load_open_turn(sid)).notes["unknown_calls"] == ["c1"]
    assert await reopened.load_open_turn(sid) is None


async def test_factory_opens_configured_database(tmp_path):
    settings = HarnessSettings()
    settings.database.path = str(tmp_path / "configured.db")
    # The configured launch root must exist: a missing one is refused like a
    # stale default workspace rather than silently pinned as a session cwd.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    settings.workspace.path = str(workspace)
    state, _ = create_stores(settings)
    session = await state.create_session(title="factory")
    assert session.cwd == str(workspace.resolve())
    reopened, _ = create_stores(settings)
    assert (await reopened.load_session(session.id)).title == "factory"


async def test_legacy_sample_upgrade_is_idempotent_and_keeps_rows(tmp_path):
    path = tmp_path / "old.db"
    write_legacy_sample(path)

    store = SqliteStore(path)
    assert path.exists()
    assert len(backup_files(path)) == 1

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"turns", "turn_steps", "model_calls", "session_events"} <= tables
        # Old rows survive in their original tables.
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 4
        assert db.execute("SELECT count(*) FROM audit_logs").fetchone()[0] == 1
        # Every user message becomes an inferred turn; later messages are attached.
        turns = db.execute(
            "SELECT id,user_message_id,status,inferred FROM turns ORDER BY turn_no"
        ).fetchall()
        assert [row[1] for row in turns] == ["m1", "m3"]
        assert [row[2] for row in turns] == ["historical", "running"]
        assert all(row[3] == 1 for row in turns)
        first, second = (row[0] for row in turns)
        attached = dict(db.execute("SELECT id,turn_id FROM messages").fetchall())
        assert attached == {"m1": first, "m2": first, "m3": second, "m4": second}
        assert db.execute("SELECT turn_id FROM tool_calls WHERE id='c1'").fetchone()[0] == first
        assert db.execute("SELECT turn_id FROM approvals WHERE id='a1'").fetchone()[0] == first
        # New columns were added to the old tables.
        assert {"turn_id", "step_id", "model_call_id"} <= {
            row[1] for row in db.execute("PRAGMA table_info(messages)")
        }
        assert "cwd" in {row[1] for row in db.execute("PRAGMA table_info(sessions)")}

    reopened = SqliteStore(path)
    assert len(backup_files(path)) == 1  # second open must not back up again
    assert len(await reopened.list_sessions()) == 1
    messages = await reopened.list_messages("s")
    assert [message.content for message in messages] == [
        "save the report",
        "writing",
        "now verify",
        '{"status":"success"}',
    ]
    assert len(await reopened.list_turns("s")) == 2
    open_turn = await reopened.peek_open_turn("s")
    assert open_turn is not None and open_turn.status == TurnStatus.OPEN
    # The upgraded file is writable: new rows continue the old sequence.
    await reopened.append_message("s", "user", "after upgrade")
    latest = (await reopened.list_messages("s"))[-1]
    assert (latest.seq, latest.content) == (5, "after upgrade")


async def test_legacy_answered_open_session_can_start_next_turn(tmp_path):
    path = tmp_path / "answered.db"
    write_legacy_sample(path)
    finish_legacy_open_session(path)

    store = SqliteStore(path)
    turns = await store.list_turns("s")
    # The final assistant answer closes the inferred turn: nothing to recover.
    assert [turn.status for turn in turns] == ["historical", "historical"]
    assert await store.peek_open_turn("s") is None
    assert await store.load_open_turn("s") is None
    turn_ids = [(turn.id, turn.user_message_id, turn.turn_no) for turn in turns]
    messages = [(m.seq, m.id, m.content) for m in await store.list_messages("s")]

    reopened = SqliteStore(path)
    again = SqliteStore(path)  # repeated upgrades keep the same rows and ids
    assert len(backup_files(path)) == 1
    assert await again.peek_open_turn("s") is None
    assert [
        (turn.id, turn.user_message_id, turn.turn_no)
        for turn in await again.list_turns("s")
    ] == turn_ids
    assert [(m.seq, m.id, m.content) for m in await again.list_messages("s")] == messages

    message = await again.start_turn("s", "continue")
    turns = await again.list_turns("s")
    assert len(turns) == 3
    assert (message.seq, message.content) == (6, "continue")
    assert (turns[-1].id, turns[-1].turn_no, turns[-1].user_message_id) == (
        message.turn_id,
        3,
        message.id,
    )
    assert turns[-1].id not in {turn_id for turn_id, *_ in turn_ids}
    assert [turn.status for turn in turns[:2]] == ["historical", "historical"]
    assert turns[-1].status == "running"
    assert [(m.seq, m.id, m.content) for m in await again.list_messages("s")] == [
        *messages,
        (6, message.id, "continue"),
    ]

    final = SqliteStore(path)
    open_turn = await final.peek_open_turn("s")
    assert open_turn is not None and open_turn.status == TurnStatus.OPEN
    assert [(turn.id, turn.user_message_id) for turn in await final.list_turns("s")][:2] == [
        (turn_id, user_message_id) for turn_id, user_message_id, _ in turn_ids
    ]


async def test_legacy_pending_approval_stays_active_and_blocks_new_turn(tmp_path):
    path = tmp_path / "pending.db"
    write_legacy_sample(path)
    park_legacy_call_for_approval(path)

    store = SqliteStore(path)
    turns = await store.list_turns("s")
    assert [turn.status for turn in turns] == ["historical", "waiting_approval"]
    open_turn = await store.peek_open_turn("s")
    assert open_turn is not None and open_turn.status == TurnStatus.WAITING_APPROVAL
    assert open_turn.pending_call_id == "c2"
    with pytest.raises(ConflictError):
        await store.start_turn("s", "continue")
    assert len(await store.list_turns("s")) == 2


async def test_legacy_dispatched_call_remains_recoverable(tmp_path):
    path = tmp_path / "inflight.db"
    write_legacy_sample(path)
    leave_legacy_call_dispatched(path)

    store = SqliteStore(path)
    assert [turn.status for turn in await store.list_turns("s")] == [
        "historical",
        "running",
    ]
    open_turn = await store.peek_open_turn("s")
    assert open_turn is not None and open_turn.status == TurnStatus.OPEN
    assert open_turn.open_call_ids == ("c2",)
    with pytest.raises(ConflictError):
        await store.start_turn("s", "continue")


async def test_repeated_open_of_new_database_keeps_rows_and_seq(tmp_path):
    path = tmp_path / "fresh.db"
    store = SqliteStore(path)
    sid = (await store.create_session(title="first")).id
    await store.append_message(sid, "user", "one")

    SqliteStore(path)
    third = SqliteStore(path)
    assert backup_files(path) == []
    assert (await third.load_session(sid)).title == "first"
    await third.append_message(sid, "user", "two")
    assert [message.seq for message in await third.list_messages(sid)] == [1, 2]


async def test_transaction_rolls_back_turn_messages_and_events(tmp_path):
    store = SqliteStore(tmp_path / "tx.db")
    sid = (await store.create_session()).id
    before = len(await store.list_events(sid))

    with pytest.raises(RuntimeError):
        async with store.transaction():
            await store.start_turn(sid, "lost")
            await store.append_message(sid, "summary", "lost too")
            raise RuntimeError("boom")

    assert await store.list_turns(sid) == []
    assert await store.list_messages(sid) == []
    assert len(await store.list_events(sid)) == before


async def test_event_cursor_is_contiguous_and_resumes_the_tail(tmp_path):
    store = SqliteStore(tmp_path / "cursor.db")
    sid = (await store.create_session()).id
    await store.start_turn(sid, "hello")
    call_id = await store.begin_model(sid, "fake", "test")
    await store.finish_model(call_id, ModelResponse(content="done", tokens=5))

    events = await store.list_events(sid)
    assert [event.event_seq for event in events] == list(range(1, len(events) + 1))
    assert {event.event_type for event in events} >= {
        "session_created",
        "turn_started",
        "user_message",
        "model_requested",
        "model_completed",
    }
    tail = await store.list_events(sid, events[2].event_seq)
    assert [event.event_seq for event in tail] == [
        event.event_seq for event in events[3:]
    ]
    assert await store.list_events(sid, events[-1].event_seq) == []
    usage = await store.get_session_usage(sid)
    assert (usage.call_count, usage.total_tokens, usage.unknown_calls) == (1, 5, 0)


def test_failed_legacy_upgrade_rolls_back_and_keeps_original_schema(tmp_path):
    path = tmp_path / "bad.db"
    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE sessions(id TEXT PRIMARY KEY);
            CREATE TABLE messages(id TEXT PRIMARY KEY,session_id TEXT,seq INTEGER);
            INSERT INTO messages VALUES('a','s',1), ('b','s',1);
            CREATE TABLE tool_calls(id TEXT PRIMARY KEY);
            CREATE TABLE approvals(id TEXT PRIMARY KEY);
            """
        )
    with pytest.raises(sqlite3.IntegrityError):
        SqliteStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
        assert "turn_id" not in {
            row[1] for row in db.execute("PRAGMA table_info(messages)")
        }

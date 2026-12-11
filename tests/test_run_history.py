import asyncio
import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.common.api.llm_provider import ModelResponse, ModelToolCall
from app.common.api.subagent_scheduler import SubagentTask
from app.common.exception import ConflictError, ProviderError
from app.core.config.container import Components, build_container
from app.core.config.settings import HarnessSettings
from app.core.provider.usage import read_usage
from app.state.context.factory import create_context_manager
from app.state.persistence.store import SqliteStore
from app.web.history import history_router
from tests.fakes.fake_context_events import RecordingEventPublisher
from tests.fakes.fake_provider import ScriptedProvider
from tests.fakes.fake_tools import FakeApprovalService, FakeToolRegistry


def runtime(path, responses):
    state = SqliteStore(path, workspace=path.parent)
    settings = HarnessSettings()
    tools = FakeToolRegistry()
    tools.add("write", lambda args: "ok")
    tools.add("read_file", lambda args: "text")
    components = Components(
        state,
        state,
        tools,
        FakeApprovalService(state, ["write"]),
        create_context_manager(settings),
        RecordingEventPublisher(),
    )
    return build_container(settings, components, provider=ScriptedProvider(responses))


async def test_approval_restart_preserves_turn_and_event_order(tmp_path):
    path = tmp_path / "session.db"
    app = runtime(
        path, [ModelResponse(tool_calls=[ModelToolCall("c", "write", "{}")], tokens=11)]
    )
    sid = (await app.state.create_session()).id
    waiting = await app.loop.run_turn(sid, user_content="save")
    assert waiting.status == "waiting_approval"
    (turn,) = await app.state.list_turns(sid)
    assert turn.status == "waiting_approval"
    before = await app.state.list_events(sid)
    app = runtime(path, [ModelResponse(content="saved", tokens=7)])
    await app.state.decide_approval(
        waiting.pending_approval_id, "approved", actor="user"
    )
    outcome = await app.loop.resume_turn(sid)
    assert outcome.status == "completed", outcome.error
    assert len(app.tools.executed) == 1
    state = SqliteStore(path)
    (final,) = await state.list_turns(sid)
    assert (
        final.id == turn.id and final.status == "completed" and final.total_tokens == 18
    )
    assert final.finished_at >= final.started_at and final.cwd == str(tmp_path)
    assert all(m.turn_id == turn.id for m in await state.list_messages(sid))
    after = await state.list_events(sid, before[-1].event_seq)
    assert [e.event_seq for e in before + after] == list(
        range(1, len(before + after) + 1)
    )
    assert [e.event_type for e in after].count("tool_started") == 1
    assert after[-1].event_type == "turn_completed"
    assert all(e.turn_id == turn.id for e in after)
    assert all(step.finished_at for step in await state.list_steps(turn.id))
    assert (await state.get_session_usage(sid)).total_tokens == 18

    web = FastAPI()
    web.include_router(history_router(state))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web), base_url="http://test"
    ) as client:
        base = f"/api/sessions/{sid}"
        assert (await client.get(base + "/usage")).json()["total_tokens"] == 18
        assert (await client.get(base + "/turns")).json()[0]["id"] == turn.id
        assert len((await client.get(base + "/model-calls")).json()) == 2
        res = await client.get(
            base + "/events?follow=false",
            headers={"Last-Event-ID": str(before[-1].event_seq)},
        )
        assert [int(l[4:]) for l in res.text.splitlines() if l.startswith("id: ")] == [
            e.event_seq for e in after
        ]
        assert (await client.get(base + "/events/history?limit=1")).json()[0][
            "event_seq"
        ] == 1


async def test_ten_turns_subagent_partial_usage_and_failure(tmp_path):
    app = runtime(
        tmp_path / "db",
        [ModelResponse(content="done", tokens=10)] * 10
        + [ModelResponse(content="child", tokens=3), ProviderError("failed")],
    )
    sid = (await app.state.create_session()).id
    for i in range(10):
        assert (await app.loop.run_turn(sid, user_content=str(i))).status == "completed"
    assert [t.turn_no for t in await app.state.list_turns(sid)] == list(range(1, 11))
    await app.subagents.spawn(SubagentTask("child", sid, "parent", "inspect"))
    assert (await app.state.list_subagent_runs(sid))[0].total_tokens == 3
    assert (await app.loop.run_turn(sid, user_content="fail")).status == "failed"
    usage = await app.state.get_session_usage(sid)
    assert (usage.call_count, usage.total_tokens, usage.unknown_calls) == (12, 103, 1)
    calls = await app.state.list_model_calls(sid)
    assert calls[-1].status == "failed" and calls[-1].total_tokens is None
    assert calls[-2].subagent_run_id == "child"


async def test_exclusive_turn_and_rollback(tmp_path):
    path = tmp_path / "db"
    a, b = SqliteStore(path), SqliteStore(path)
    sid = (await a.create_session()).id
    with pytest.raises(RuntimeError):
        async with a.transaction():
            await a.start_turn(sid, "lost")
            raise RuntimeError
    assert not await b.list_turns(sid)
    assert len(await b.list_events(sid)) == 1
    result = await asyncio.gather(
        a.start_turn(sid, "a"), b.start_turn(sid, "b"), return_exceptions=True
    )
    assert sum(isinstance(x, ConflictError) for x in result) == 1
    assert len(await b.list_turns(sid)) == 1


async def test_legacy_upgrade_and_interrupted_model(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE sessions(id TEXT PRIMARY KEY,status TEXT);
        INSERT INTO sessions VALUES('s','open');
        CREATE TABLE messages(id TEXT PRIMARY KEY,session_id TEXT,seq INTEGER,role TEXT);
        INSERT INTO messages VALUES('m','s',1,'user');
        CREATE TABLE tool_calls(id TEXT PRIMARY KEY);
        CREATE TABLE approvals(id TEXT PRIMARY KEY);
        """)
    state = SqliteStore(path)
    (turn,) = await state.list_turns("s")
    assert turn.inferred and turn.cwd is None
    await state.begin_model("s", "offline", "test")
    app = runtime(path, [ModelResponse(content="ok")])
    assert (await app.loop.resume_turn("s")).status == "completed"
    calls = await app.state.list_model_calls("s")
    assert [(c.status, c.attempt_no) for c in calls] == [
        ("interrupted", 1),
        ("completed", 2),
    ]
    assert len(list(tmp_path.glob("*.bak"))) == 1


def test_vendor_usage_is_not_double_counted():
    usage = read_usage(
        SimpleNamespace(
            prompt_tokens=50,
            completion_tokens=10,
            total_tokens=60,
            prompt_tokens_details=SimpleNamespace(cached_tokens=20),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=3),
        )
    )
    assert (
        usage["total_tokens"],
        usage["cached_input_tokens"],
        usage["reasoning_tokens"],
    ) == (60, 20, 3)
    claude = read_usage(
        SimpleNamespace(
            input_tokens=4,
            cache_creation_input_tokens=5,
            cache_read_input_tokens=10,
            output_tokens=6,
        ),
        claude=True,
    )
    assert claude["total_tokens"] == 25
    assert read_usage(None) == {}


async def test_concurrent_submission_and_interrupted_commit(tmp_path):
    app = runtime(tmp_path / "concurrent.db", [ModelResponse(content="ok", tokens=5)])
    sid = (await app.state.create_session()).id
    results = await asyncio.gather(
        *(app.loop.run_turn(sid, user_content=str(i)) for i in range(2)),
        return_exceptions=True,
    )
    assert sum(isinstance(result, ConflictError) for result in results) == 1
    assert len(await app.state.list_turns(sid)) == 1
    await app.state.start_turn(sid, "next")
    cid = await app.state.begin_model(sid, "fake", "test")
    with pytest.raises(RuntimeError):
        async with app.state.transaction():
            await app.state.record_assistant_turn(
                sid, ModelResponse(content="rollback", tokens=10), model_call_id=cid
            )
            raise RuntimeError("simulate abort")
    assert (await app.state.get_session_usage(sid)).total_tokens == 5
    assert (await app.state.list_model_calls(sid))[-1].status == "running"
    assert (await app.state.list_messages(sid))[-1].content == "next"


async def test_replay_multiple_pages_including_repeated_message_anchors(tmp_path):
    from app.web.history import replay

    store = SqliteStore(tmp_path / "db")
    sid = (await store.create_session()).id
    await store.start_turn(sid, "start")
    async with store.transaction():
        for i in range(110):
            await store.update_session(sid, title=f"session {i}")
    frames = [frame async for frame in replay(store, sid, 1, follow=False)]
    assert [int(frame["id"]) for frame in frames] == list(range(2, 114))
    assert (
        json.loads(frames[0]["data"])["message_seq"]
        == json.loads(frames[1]["data"])["message_seq"]
        == 1
    )
    assert not await store.list_events(sid, 113)


async def test_unknown_usage_and_real_adapter_metadata(tmp_path):
    from app.core.provider.deepseek_provider import DeepSeekProvider
    from tests.test_provider_adapters import fake_openai_client, openai_response

    raw = openai_response(content="ok", total_tokens=17)
    raw.usage.prompt_cache_hit_tokens = 8
    raw.id = "req-1"
    app = runtime(tmp_path / "db", [])
    app.engine.provider = DeepSeekProvider(fake_openai_client(raw), model="demo")
    sid = (await app.state.create_session()).id
    await app.loop.run_turn(sid, user_content="test")
    raw.usage = None
    await app.loop.run_turn(sid, user_content="test again")
    first, second = await app.state.list_model_calls(sid)
    assert (
        first.provider,
        first.model,
        first.request_id,
        first.cached_input_tokens,
    ) == ("deepseek", "demo", "req-1", 8)
    assert second.total_tokens is None
    assert (await app.state.get_session_usage(sid)).unknown_calls == 1


async def test_pause_and_resume_keep_turn_and_skip_provider(tmp_path):
    store = runtime(tmp_path / "paused.db", [ModelResponse(content="ok")])
    sid = (await store.state.create_session()).id
    result = await store.loop.run_turn(sid, user_content="a" * 40000)
    assert result.status == "open"
    assert not await store.state.list_model_calls(sid)
    (turn,) = await store.state.list_turns(sid)
    assert turn.status == "paused"
    from dataclasses import replace

    store.engine.config = replace(store.engine.config, token_budget=50000)
    assert (await store.loop.resume_turn(sid)).status == "completed"
    (finished,) = await store.state.list_turns(sid)
    assert finished.id == turn.id
    assert "turn_resumed" in [
        row.event_type for row in await store.state.list_events(sid)
    ]


def test_migration_rollback_preserves_original_schema(tmp_path):
    path = tmp_path / "bad.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE sessions(id TEXT PRIMARY KEY);
            CREATE TABLE messages(id TEXT PRIMARY KEY,session_id TEXT,seq INTEGER);
            INSERT INTO messages VALUES('a','s',1), ('b','s',1);
            CREATE TABLE tool_calls(id TEXT PRIMARY KEY);
            CREATE TABLE approvals(id TEXT PRIMARY KEY);
        """)
    with pytest.raises(sqlite3.IntegrityError):
        SqliteStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
        assert "turn_id" not in [
            r[1] for r in db.execute("PRAGMA table_info(messages)")
        ]

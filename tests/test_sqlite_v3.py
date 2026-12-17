import json
import sqlite3
from dataclasses import replace

import httpx
import pytest
from fastapi import FastAPI

from app.common.api.llm_provider import ModelResponse, ModelToolCall
from app.common.api.subagent_scheduler import SubagentTask
from app.common.exception import ConflictError, StateError
from app.core.workspace_tools import WorkspaceTools
from app.state.persistence.store import SqliteStore
from app.tools.builtin import BuiltinTools
from app.tools.workspace import Workspace
from app.web.history import history_router, session_edit_router
from tests.fakes.fake_tools import FakeToolRegistry
from tests.test_run_history import runtime


def registry(root):
    tools = FakeToolRegistry()
    builtin = BuiltinTools(Workspace(root))
    tools.add("read_file", lambda args: builtin.read_file(**args).data)
    return tools


def read(name):
    return ModelResponse(
        tool_calls=[ModelToolCall(name, "read_file", '{"file_path":"note.txt"}')]
    )


async def test_directory_is_bound_to_waiting_turn_and_next_turn_uses_new_directory(
    tmp_path,
):
    first = tmp_path / "one"
    second = tmp_path / "two"
    for directory in (first, second):
        directory.mkdir()
        (directory / "note.txt").write_text(directory.name)
    path = tmp_path / "db"
    app = runtime(path, [read("first")])
    app.engine.tools = WorkspaceTools(first, registry)
    store = app.state
    root = await store.create_workspace(
        first, git_remote="https://name:pass@example.com/repo?key=secret"
    )
    assert root.git_remote == "https://example.com/repo"
    other = await store.create_workspace(second)
    parent = await store.create_session(title="parent")
    session = await store.create_session(
        workspace_id=root.id,
        parent_session_id=parent.id,
        origin="fork",
        agent_preset="review",
    )
    sid = session.id
    with pytest.raises(StateError):
        await store.update_session(sid, cwd="../two")
    await store.update_session(sid, approval_policy="always")
    waiting = await app.loop.run_turn(sid, user_content="read")
    assert waiting.status == "waiting_approval", waiting.error
    approval = await store.get_approval(waiting.pending_approval_id)
    assert approval.policy == "always"
    await store.update_session(
        sid, workspace_id=other.id, title="moved", approval_policy="default"
    )
    await store.decide_approval(
        approval.id, "approved", actor="user", reason="verified"
    )
    app = runtime(
        path, [ModelResponse(content="ok"), read("second"), ModelResponse(content="ok")]
    )
    app.engine.tools = WorkspaceTools(first, registry)
    assert (await app.loop.resume_turn(sid)).status == "completed"
    assert (
        await app.loop.run_turn(sid, user_content="read again")
    ).status == "completed"
    turns = await store.list_turns(sid)
    assert [t.cwd for t in turns] == [str(first), str(second)]
    calls = await store.list_tool_history(sid)
    assert [(r.result, r.cwd) for r in calls] == [
        ("one", str(first)),
        ("two", str(second)),
    ]
    checkpoints = await store.list_checkpoints(sid)
    assert [cp.workspace_id for cp in checkpoints] == [root.id, root.id, other.id]
    assert all(cp.context_snapshot_id for cp in checkpoints)
    kinds = [row.event_type for row in await store.list_events(sid)]
    assert (
        kinds.count("approval_policy_changed") == 2
        and "session_renamed" in kinds
        and "workspace_changed" in kinds
    )
    web = FastAPI()
    web.include_router(history_router(store))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web), base_url="http://test"
    ) as client:
        base = f"/api/sessions/{sid}"
        params = {"turn_id": turns[0].id}
        history = (await client.get(base + "/approvals", params=params)).json()
        assert len(history) == 1 and history[0]["decision_reason"] == "verified"
        assert (await client.get(base + "/audits")).json()[0][
            "resource_id"
        ] == approval.id
        events = (await client.get(base + "/events/history", params=params)).json()
        assert events and all(e["turn_id"] == turns[0].id for e in events)
        assert (await client.get(base + "/tools", params=params)).json()[0][
            "result"
        ] == "one"
    await store.archive_workspace(root.id)
    with pytest.raises(ConflictError):
        await store.update_session(sid, workspace_id=root.id)


async def test_snapshot_ranges_review_and_http_after_reopen(tmp_path):
    path = tmp_path / "db"
    app = runtime(
        path,
        [
            ModelResponse(content="ok", tokens=8),
            ModelResponse(content="done", tokens=12),
        ],
    )
    store = app.state
    sid = (await store.create_session()).id
    await store.append_message(sid, "user", "不要修改测试")
    review = await store.review_requirements(
        sid,
        base_version=0,
        reviewed_seqs=[1],
        changes=[
            dict(
                kind="constraint",
                scope="session",
                exact_text="不要修改测试",
                source_seq=1,
            )
        ],
    )
    await store.append_message(sid, "assistant", "evidence.py contains answer")
    for i in range(2):
        await store.append_message(sid, "assistant", "x" * 35000)
        assert (
            await app.loop.run_turn(sid, user_content="check evidence.py")
        ).status == "completed"
    state = SqliteStore(path)
    snapshots = await state.list_context_history(sid)
    assert len(snapshots) == 2
    for snap in snapshots:
        assert snap.summary and snap.coverage_passed and snap.model_call_id
        assert snap.requirements_version == 1
        assert json.loads(snap.active_requirement_ids_json) == [
            review["requirements"][0]["id"]
        ]
        assert 2 in json.loads(snap.selection_json)["referenced"]
        assert json.loads(snap.excluded_ranges_json)[0] == [3, 3]
        assert snap.estimated_tokens + snap.reserved_output_tokens <= snap.token_budget
    web = FastAPI()
    web.include_router(history_router(state))
    web.include_router(session_edit_router(state))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web), base_url="http://test"
    ) as client:
        base = "/api/sessions"
        assert (
            await client.patch(f"{base}/{sid}", json={"is_pinned": True})
        ).status_code == 200
        result = (await client.get(base + "/overview")).json()[0]
        assert (
            result["total_tokens"] == 20 and result["latest_turn_status"] == "completed"
        )
        assert len((await client.get(f"{base}/{sid}/contexts")).json()) == 2
        assert (await client.get(base + "/search?q=evidence.py")).json()
        assert (
            await client.get(f"{base}/{sid}/requirements?version=1")
        ).json() == review


async def test_tampered_request_pauses_before_dispatch(tmp_path):
    app = runtime(tmp_path / "db", [ModelResponse(content="ok")])
    state = app.state
    sid = (await state.create_session()).id
    msg = await state.start_turn(sid, "no tests")
    (turn,) = await state.list_turns(sid)
    review = await state.review_requirements(
        sid,
        base_version=0,
        reviewed_seqs=[msg.seq],
        changes=[
            dict(
                kind="constraint",
                scope="task",
                task_id=turn.id,
                source_seq=msg.seq,
                exact_text="no tests",
            )
        ],
    )
    original = app.engine.context.prepare

    async def broken(*args, **kwargs):
        prepared = await original(*args, **kwargs)
        return replace(prepared, messages=prepared.messages[1:])

    app.engine.context.prepare = broken
    result = await app.loop.resume_turn(sid)
    assert result.status == "open" and not app.provider.requests
    (snapshot,) = await state.list_context_history(sid)
    assert snapshot.coverage_passed == 0 and not snapshot.model_call_id
    assert json.loads(snapshot.missing_requirements_json) == [
        review["requirements"][0]["id"]
    ]
    app.engine.context.prepare = original
    assert (await app.loop.resume_turn(sid)).status == "completed"
    assert (await state.list_context_history(sid))[-1].coverage_passed == 1


async def test_subagent_records_child_tools_and_usage(tmp_path):
    app = runtime(
        tmp_path / "db", [read("child-read"), ModelResponse(content="done", tokens=6)]
    )
    sid = (await app.state.create_session()).id
    msg = await app.state.start_turn(sid, "task")
    task = SubagentTask(
        "child", sid, "parent", "inspect", context={"agent_name": "reviewer"}
    )
    assert (await app.subagents.spawn(task)).status == "success"
    (row,) = await app.state.list_subagent_runs(sid)
    assert (
        row.agent_name == "reviewer"
        and row.total_tokens == 6
        and row.provider == "scripted"
    )
    assert row.turn_id == msg.turn_id and row.parent_call_id == "parent"
    events = [
        e.event_type
        for e in await app.state.list_events(sid)
        if e.subagent_run_id == "child"
    ]
    assert "subagent_tool_started" in events and "subagent_tool_success" in events


async def test_v2_preserves_existing_turn_and_event(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE sessions(id TEXT PRIMARY KEY,status TEXT,cwd TEXT);
        CREATE TABLE messages(id TEXT PRIMARY KEY,session_id TEXT,seq INTEGER,role TEXT,turn_id TEXT);
        CREATE TABLE tool_calls(id TEXT PRIMARY KEY);
        CREATE TABLE approvals(id TEXT PRIMARY KEY);
        CREATE TABLE turns(id TEXT PRIMARY KEY,session_id TEXT,turn_no INTEGER,status TEXT,cwd TEXT);
        CREATE TABLE session_events(id TEXT PRIMARY KEY,session_id TEXT,event_seq INTEGER,event_type TEXT);
        INSERT INTO sessions VALUES('s','completed','/old');
        INSERT INTO turns VALUES('t','s',1,'completed','/old');
        INSERT INTO session_events VALUES('e','s',1,'turn_completed');
        PRAGMA user_version=2;
        """)
    for _ in range(2):
        state = SqliteStore(path)
        (turn,) = await state.list_turns("s")
        assert turn.id == "t" and turn.workspace_id
        assert (await state.list_events("s"))[0].id == "e"
    assert len(list(tmp_path.glob("*.bak"))) == 1


async def test_tool_error_and_manual_checkpoint(tmp_path):
    from app.common.api.tool import ToolResult

    app = runtime(tmp_path / "db", [read("error"), ModelResponse(content="failed")])
    app.tools.add(
        "read_file",
        lambda args: ToolResult(
            "error",
            dict(
                error_code="missing",
                stderr="file missing",
                returncode=2,
                truncated=True,
            ),
        ),
    )
    state = app.state
    session = await state.create_session(settings={"model": {"api_key": "private"}})
    assert "private" not in session.settings_json
    sid = session.id
    await app.loop.run_turn(sid, user_content="try")
    (turn,) = await state.list_turns(sid)
    (tool,) = await state.list_tool_history(sid, turn_id=turn.id)
    assert (tool.error_code, tool.error_message, tool.exit_code, tool.is_truncated) == (
        "missing",
        "file missing",
        2,
        1,
    )
    assert tool.duration_ms >= 0
    cp = await state.save_checkpoint(sid, seq=(await state.list_messages(sid))[-1].seq)
    assert cp.turn_id == turn.id and cp.workspace_id == session.workspace_id
    assert cp.context_snapshot_id == (await state.list_context_history(sid))[-1].id

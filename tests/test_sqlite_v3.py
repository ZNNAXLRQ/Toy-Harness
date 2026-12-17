"""Web integration of the SQLite v3 execution and context history."""
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

from fastapi.testclient import TestClient

from app.common.model.runtime import ModelResponse, ToolCall, ToolResult
from app.common.api.state_store import ToolCallStatus
from app.state.persistence.store import SqliteStore
from app.core.provider import FakeProvider
from app.state.context.manager import BudgetedContext
from app.web.api import create_app
from app.web.runtime import Runtime


def reviewed_runtime(tmp_path, provider):
    runtime = Runtime(tmp_path, offline=True, database_path=tmp_path / "state.db",
                      fake_provider_factory=lambda: provider)
    runtime.start_run("Keep evidence.py", session_id="reviewed")
    runtime.state.call("review_requirements", "reviewed", base_version=0, reviewed_seqs=[1],
                       changes=[dict(source_seq=1, exact_text="Keep evidence.py",
                                     kind="constraint", scope="session")])
    return runtime


def test_snapshots_after_reopen(tmp_path):
    provider = FakeProvider([ModelResponse(content="ok"), ModelResponse(content="done")])
    runtime = reviewed_runtime(tmp_path, provider)
    run = runtime.start_run("Check evidence.py", session_id="reviewed")
    assert run.outcome.status == "completed"
    assert "Keep evidence.py" in str(provider.requests[-1]["messages"])
    app = create_app(tmp_path, offline=True, database_path=tmp_path / "state.db")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        base = "/api/sessions/reviewed"
        snapshots = client.get(base + "/contexts").json()["contexts"]
        assert len(snapshots) == 2
        last = snapshots[-1]
        assert last["coverage_passed"] and last["requirements_version"] == 1
        assert last["estimated_tokens"] + last["reserved_output_tokens"] <= last["token_budget"]
        assert json.loads(last["included_ranges_json"]) == [[1, 3]]
        assert json.loads(last["active_requirement_ids_json"])
        assert client.get(base + "/requirements?version=1").json()["version"] == 1
        assert client.get(base + "/requirements?version=7").status_code == 404
        params = {"turn_id": last["turn_id"]}
        calls = client.get(base + "/model-calls", params=params).json()["model_calls"]
        assert [row["id"] for row in calls] == [last["model_call_id"]]
        assert client.get(base + "/contexts", params=params).json()["contexts"] == [last]
        path = "/turns/" + last["turn_id"] + "/steps"
        assert client.get(base + path).json()["steps"]
        assert client.get("/api/sessions/other" + path).status_code == 404
        assert client.get("/api/sessions/overview").json()["sessions"][0]["id"] == "reviewed"
        assert client.get(base).json()["latest_context"]["coverage_passed"]
        events = client.get(base + "/events/history", params=params).json()["events"]
        assert events and all(row["turn_id"] == last["turn_id"] for row in events)


def test_missing_requirements_block_dispatch(tmp_path, monkeypatch):
    provider = FakeProvider([ModelResponse(content="ok"), ModelResponse(content="unexpected")])
    runtime = reviewed_runtime(tmp_path, provider)
    original = BudgetedContext.prepare_sync

    def tamper(*args, **kwargs):
        prepared = original(*args, **kwargs)
        return replace(prepared, messages=prepared.messages[1:])

    monkeypatch.setattr(BudgetedContext, "prepare_sync", tamper)
    run = runtime.start_run("follow up", session_id="reviewed")
    assert run.outcome.status == "failed"
    assert len(provider.requests) == 1
    with closing(sqlite3.connect(tmp_path / "state.db")) as db:
        passed, missing, call = db.execute(
            "SELECT coverage_passed,missing_requirements_json,model_call_id "
            "FROM context_snapshots ORDER BY rowid DESC LIMIT 1").fetchone()
        assert not passed and json.loads(missing) and call is None


async def test_v2_keeps_cursors_default_and_existing_turn(tmp_path):
    path = tmp_path / "v2.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE sessions(id TEXT PRIMARY KEY,cwd TEXT);
            CREATE TABLE messages(id TEXT PRIMARY KEY,session_id TEXT,seq INTEGER,role TEXT,turn_id TEXT);
            CREATE TABLE tool_calls(id TEXT PRIMARY KEY,session_id TEXT);
            CREATE TABLE approvals(id TEXT PRIMARY KEY,call_id TEXT);
            CREATE TABLE workspaces(id TEXT PRIMARY KEY,path TEXT,path_key TEXT,name TEXT,is_default INTEGER);
            CREATE TABLE turns(id TEXT PRIMARY KEY,session_id TEXT,turn_no INTEGER,cwd TEXT);
            CREATE TABLE session_events(id TEXT PRIMARY KEY,session_id TEXT,event_seq INTEGER,turn_id TEXT);
            INSERT INTO messages VALUES('m','s',17,'user','t');
            INSERT INTO session_events VALUES('e','s',42,'t');
            PRAGMA user_version=2;
        """)
        db.execute("INSERT INTO workspaces VALUES('w',?,?,'existing',1)", (str(tmp_path), str(tmp_path)))
        db.execute("INSERT INTO sessions VALUES('s',?)", (str(tmp_path),))
        db.execute("INSERT INTO turns VALUES('t','s',7,?)", (str(tmp_path),))
        db.commit()
    for _ in range(2):
        store = SqliteStore(path, workspace=tmp_path)
        assert (await store.load_session("s")).workspace_id == "w"
        assert (await store.get_workspace("w")).is_default
        assert (await store.get_turn("s", "t")).turn_no == 7
        assert (await store.list_events("s"))[0].event_seq == 42
        assert (await store.list_messages("s"))[0].turn_id == "t"
    assert len(list(tmp_path.glob("*.bak"))) == 1


async def test_tool_error_metadata_and_checkpoint(tmp_path):
    store = SqliteStore(tmp_path / "tool.db", workspace=tmp_path)
    sid = (await store.create_session()).id
    await store.start_turn(sid, "probe")
    await store.record_assistant_turn(sid, ModelResponse(tool_calls=[ToolCall("c", "run_python", "{}")]))
    assert await store.claim_tool_call("c", from_status=ToolCallStatus.PENDING,
                                       to_status=ToolCallStatus.DISPATCHED)
    await store.finish_tool_call("c", ToolResult("error", {"returncode": 7, "truncated": True}))
    row, = await store.list_tool_history(sid)
    assert (row.exit_code, row.is_truncated, row.error_code) == (7, 1, "tool_error")
    assert row.duration_ms >= 0 and row.error_message
    assert json.loads(row.result)["returncode"] == 7
    checkpoint = await store.save_checkpoint(sid, seq=3)
    assert checkpoint.context_snapshot_id is None

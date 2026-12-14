"""Web state integration: real SQLite run/history API, restart recovery, isolation."""

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from app.common.api.llm_provider import ModelResponse as ApiResponse, ModelToolCall
from app.common.api.state_store import ApprovalDecision, ToolCallStatus
from app.common.model.runtime import ModelResponse, ToolCall
from app.core.provider import FakeProvider
from app.state.persistence.store import SqliteStore
from app.web.api import create_app
from app.web.subagents import DELEGATE_TOOL

BASE_URL = "http://127.0.0.1:8080"


def make_client(root, database, *, factory=None, subagent_factory=None):
    return TestClient(
        create_app(root, offline=True, fake_provider_factory=factory,
                   fake_subagent_factory=subagent_factory,
                   database_path=database),
        base_url=BASE_URL,
    )


def call(name, arguments, call_id):
    return ToolCall(call_id, name, json.dumps(arguments))


def api_call(name, arguments, call_id):
    return ModelToolCall(call_id, name, json.dumps(arguments))


def event_pages(client, session_id, limit=2):
    cursor, rows = 0, []
    while True:
        body = client.get(f"/api/sessions/{session_id}/events/history",
                          params={"after_event_seq": cursor, "limit": limit}).json()
        rows.extend(body["events"])
        if not body["has_more"]:
            return rows
        assert body["next_cursor"] > cursor
        cursor = body["next_cursor"]


def wait_until(predicate, *, timeout=10.0, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {message}")


def test_restart_keeps_sessions_messages_turns_and_event_cursor(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "notes.txt").write_text("notes content", encoding="utf-8")
    database = tmp_path / "state.db"
    secret = "sk-integration-secret-0123456789"
    providers = [
        FakeProvider([
            ModelResponse(tool_calls=[call("read_file", {"file_path": "notes.txt"}, "read-1")],
                          finish_reason="tool_calls", tokens=3),
            ModelResponse(content="first answer", tokens=5),
        ]),
        FakeProvider([ModelResponse(content="second answer", tokens=2)]),
    ]

    def factory():
        return providers.pop(0)

    with make_client(root, database, factory=factory) as client:
        first = client.post("/api/runs", json={
            "prompt": f"first prompt {secret}", "session_id": "history-session",
            "tools": ["read_file"],
        })
        assert first.status_code == 200 and first.json()["result"]["success"] is True
        first_run = first.json()["result"]["run_id"]
        second = client.post("/api/runs", json={
            "prompt": "second prompt", "session_id": "history-session",
        })
        assert second.status_code == 200 and second.json()["result"]["success"] is True
        second_run = second.json()["result"]["run_id"]
        renamed = client.patch("/api/sessions/history-session",
                               json={"title": "  Renamed history  "})
        assert renamed.status_code == 200
        assert renamed.json()["session"]["title"] == "Renamed history"
        assert secret not in client.get("/api/sessions").text
        assert secret not in client.get("/api/sessions/history-session/messages").text
        before_close = event_pages(client, "history-session", limit=2)

    assert [row["seq"] for row in before_close] == list(range(1, len(before_close) + 1))
    assert {row["kind"] for row in before_close} >= {
        "session_created", "turn_started", "user_message", "model_completed",
        "tool_requested", "tool_started", "tool_completed", "turn_completed",
    }

    # A new app against the same database is a process restart: only committed
    # rows are visible, and the old cursor still works without replaying.
    with make_client(root, database) as client:
        sessions = client.get("/api/sessions").json()["sessions"]
        assert [(row["id"], row["title"], row["status"], row["resumable"])
                for row in sessions] == [
            ("history-session", "Renamed history", "completed", False)]
        detail = client.get("/api/sessions/history-session").json()
        assert detail["session"]["status"] == "completed"
        assert [message["role"] for message in detail["messages"]] == [
            "user", "assistant", "tool", "assistant", "user", "assistant"]
        assert detail["tool_calls"][0]["id"] == "read-1"
        assert detail["tool_calls"][0]["status"] == "completed"
        assert detail["usage"]["total_tokens"] == 10
        assert detail["usage"]["call_count"] == 3
        assert detail["usage"]["unknown_calls"] == 0
        assert secret not in json.dumps(detail)
        assert [turn["id"] for turn in detail["turns"]] == [first_run, second_run]

        # Per-run projections rebuild from durable history after the restart.
        for run_id, expected in ((first_run, "first answer"), (second_run, "second answer")):
            snapshot = client.get(f"/api/runs/{run_id}")
            assert snapshot.status_code == 200
            assert snapshot.json()["result"]["success"] is True
            assert expected in snapshot.json()["result"]["response"]
            assert snapshot.json()["run"]["status"] == "completed"
            assert snapshot.json()["run"]["resumable"] is False

        pages = event_pages(client, "history-session", limit=3)
        assert [row["seq"] for row in pages] == list(range(1, len(pages) + 1))
        last = pages[-1]["seq"]
        tail = client.get("/api/sessions/history-session/events/history",
                          params={"after_event_seq": last}).json()
        assert tail["events"] == [] and tail["has_more"] is False

        messages = client.get("/api/sessions/history-session/messages",
                              params={"after_seq": 2, "limit": 2}).json()
        assert [row["seq"] for row in messages["messages"]] == [3, 4]
        assert messages["next_cursor"] == 4 and messages["has_more"] is True
        assert client.get("/api/sessions/history-session/messages",
                          params={"after_seq": 4, "limit": 2}).json()["messages"][0]["seq"] == 5

        found = client.get("/api/sessions/search",
                           params={"query": "notes content", "scope": "workspace"}).json()
        assert found["results"] and found["results"][0]["type"] == "message"
        assert found["results"][0]["session_id"] == "history-session"


def test_restart_settles_unfinished_turns_without_redispatching(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "recover.db"

    async def prepare():
        store = SqliteStore(database, workspace=root)
        crash = (await store.create_session(title="crash")).id
        await store.start_turn(crash, "crash write")
        await store.record_assistant_turn(crash, ApiResponse(tool_calls=[
            api_call("write_file", {"file_path": "crash.txt", "content": "side effect"},
                     "write-crash")]))
        assert await store.claim_tool_call(
            "write-crash", from_status=ToolCallStatus.PENDING,
            to_status=ToolCallStatus.DISPATCHED)

        waiting = (await store.create_session(title="waiting")).id
        await store.start_turn(waiting, "waiting write")
        await store.record_assistant_turn(waiting, ApiResponse(tool_calls=[
            api_call("write_file", {"file_path": "waiting.txt", "content": "side effect"},
                     "write-waiting")]))
        approval = await store.record_approval_request(
            waiting, "write-waiting", "write_file",
            json.dumps({"file_path": "waiting.txt", "content": "side effect"}),
            "write_file: waiting.txt")

        approved = (await store.create_session(title="approved")).id
        await store.start_turn(approved, "approved write")
        await store.record_assistant_turn(approved, ApiResponse(tool_calls=[
            api_call("write_file", {"file_path": "approved.txt", "content": "side effect"},
                     "write-approved")]))
        approved_row = await store.record_approval_request(
            approved, "write-approved", "write_file",
            json.dumps({"file_path": "approved.txt", "content": "side effect"}),
            "write_file: approved.txt")
        await store.decide_approval(approved_row.id, ApprovalDecision.APPROVED,
                                    actor="reviewer")
        return crash, waiting, approved, approval.id

    crash, waiting, approved, approval_id = asyncio.run(prepare())

    with make_client(root, database) as client:
        sessions = client.get("/api/sessions").json()["sessions"]
        assert {row["id"]: (row["status"], row["resumable"]) for row in sessions} == {
            crash: ("failed", False),
            waiting: ("failed", False),
            approved: ("failed", False),
        }
        crash_tools = client.get(f"/api/sessions/{crash}/tool-calls").json()["tool_calls"]
        assert [(row["id"], row["status"]) for row in crash_tools] == [
            ("write-crash", "unknown")]
        waiting_approvals = client.get(f"/api/sessions/{waiting}/approvals").json()["approvals"]
        assert [(row["id"], row["status"]) for row in waiting_approvals] == [
            (approval_id, "denied")]
        assert waiting_approvals[0]["decided_by"] == "system:restart"
        assert "approval_expired" in [
            row["action"] for row in client.get(f"/api/sessions/{waiting}/audit").json()["audits"]]
        # The already approved call is still not dispatched by the new process.
        approved_tools = client.get(f"/api/sessions/{approved}/tool-calls").json()["tool_calls"]
        assert [(row["id"], row["status"]) for row in approved_tools] == [
            ("write-approved", "awaiting_approval")]

        events = event_pages(client, crash, limit=100)
        kinds = [row["kind"] for row in events]
        assert "tool_unknown" in kinds and "tool_completed" not in kinds
        assert not (root / "crash.txt").exists()
        assert not (root / "waiting.txt").exists()
        assert not (root / "approved.txt").exists()

        # Every entry point reports the settled turn as non-resumable.
        assert client.post(f"/api/sessions/{waiting}/resume", json={}).status_code == 409
        assert client.post(f"/api/sessions/{approved}/resume", json={}).status_code == 409
        crash_turn = client.get(f"/api/sessions/{crash}").json()["turns"][0]["id"]
        assert client.post(f"/api/runs/{crash_turn}/resume", json={}).status_code == 404
        assert client.post("/api/runs", json={
            "prompt": "do not replay", "session_id": approved}).status_code == 409
        assert not (root / "approved.txt").exists()


def test_parent_and_subagent_use_the_backend_session_directory(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    alpha, beta = root / "alpha", root / "beta"
    alpha.mkdir()
    beta.mkdir()
    (root / "b.txt").write_text("ROOT SECRET", encoding="utf-8")
    (alpha / "a.txt").write_text("ALPHA CONTENT", encoding="utf-8")
    (beta / "b.txt").write_text("BETA CONTENT", encoding="utf-8")
    database = tmp_path / "isolation.db"

    async def register():
        store = SqliteStore(database, workspace=root)
        return (await store.register_workspace(alpha)).id, \
               (await store.register_workspace(beta)).id

    alpha_id, beta_id = asyncio.run(register())
    providers = [
        FakeProvider([
            ModelResponse(tool_calls=[call(DELEGATE_TOOL, {"prompt": "inspect alpha"},
                                           "delegate-1")], finish_reason="tool_calls"),
            ModelResponse(content="parent delegated", tokens=1),
            ModelResponse(content="parent delegated", tokens=1),
        ]),
        FakeProvider([
            ModelResponse(tool_calls=[call("read_file", {"file_path": "b.txt"}, "root-read")],
                          finish_reason="tool_calls"),
            ModelResponse(content="direct read finished", tokens=1),
        ]),
        FakeProvider([
            ModelResponse(tool_calls=[call("read_file", {"file_path": "b.txt"}, "beta-read")],
                          finish_reason="tool_calls"),
            ModelResponse(content="beta read finished", tokens=1),
        ]),
    ]

    def factory():
        return providers.pop(0)

    def subagent_factory():
        return FakeProvider([
            ModelResponse(tool_calls=[call("read_file", {"file_path": "a.txt"}, "sub-read")],
                          finish_reason="tool_calls", tokens=2),
            ModelResponse(content="subagent saw alpha", tokens=3),
        ])

    with make_client(root, database, factory=factory,
                     subagent_factory=subagent_factory) as client:
        delegated = client.post("/api/runs", json={
            "prompt": "delegate alpha work", "session_id": "alpha-session",
            "workspace_id": alpha_id, "tools": ["read_file", DELEGATE_TOOL],
        }).json()
        assert delegated["result"]["success"] is True
        row = delegated["subagents"][0]
        assert row["summary"] == "subagent saw alpha"
        assert row["tools"] == [{"name": "read_file", "status": "success"}]

        # The same session cannot read the launch root's b.txt: tools use the
        # session's fixed directory, not the --workspace root.
        direct = client.post("/api/runs", json={
            "prompt": "read b", "session_id": "alpha-session", "tools": ["read_file"],
        })
        assert "ROOT SECRET" not in direct.text
        assert "BETA CONTENT" not in direct.text
        tool_rows = client.get("/api/sessions/alpha-session/tool-calls").json()["tool_calls"]
        assert [item["status"] for item in tool_rows] == ["completed", "failed"]

        beta_run = client.post("/api/runs", json={
            "prompt": "read beta", "session_id": "beta-session",
            "workspace_id": beta_id, "tools": ["read_file"],
        }).json()
        assert beta_run["result"]["success"] is True
        assert "BETA CONTENT" in client.get("/api/sessions/beta-session/messages").text

        # Workspace filtering keeps the two fixed directories apart.
        only_alpha = client.get("/api/sessions", params={"workspace_id": alpha_id}).json()
        assert [item["id"] for item in only_alpha["sessions"]] == ["alpha-session"]
        only_beta = client.get("/api/sessions", params={"workspace_id": beta_id}).json()
        assert [item["id"] for item in only_beta["sessions"]] == ["beta-session"]
        registered = client.get("/api/workspaces").json()["workspaces"]
        by_id = {item["id"]: item for item in registered}
        assert (by_id[alpha_id]["title"], by_id[beta_id]["title"]) == ("alpha", "beta")
        assert "root" in {item["title"] for item in registered}
        assert client.post("/api/runs", json={
            "prompt": "unknown workspace", "session_id": "missing-workspace",
            "workspace_id": "missing"}).status_code == 409
        assert "missing-workspace" not in client.get("/api/sessions").text

    with make_client(root, database) as client:
        rows = client.get("/api/sessions/alpha-session/subagents").json()["subagents"]
        assert len(rows) == 1 and rows[0]["id"] == row["id"]
        assert rows[0]["summary"] == "subagent saw alpha"
        assert rows[0]["parent_run_id"] == delegated["result"]["run_id"]
        by_run = client.get(
            f"/api/runs/{delegated['result']['run_id']}/subagents").json()["subagents"]
        assert by_run == rows
        assert client.get("/api/sessions/alpha-session").json()["session"]["cwd"] == str(
            alpha.resolve())
        restarted_alpha = client.get("/api/sessions",
                                     params={"workspace_id": alpha_id}).json()
        assert [item["id"] for item in restarted_alpha["sessions"]] == ["alpha-session"]


def test_permission_and_redaction_survive_restart(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "permissions.db"
    secret = "sk-write-secret-0123456789"
    provider = FakeProvider([
        ModelResponse(tool_calls=[call("write_file", {
            "file_path": "secret.txt", "content": secret}, "write-approval")],
            finish_reason="tool_calls", tokens=1),
        ModelResponse(content=f"approved answer {secret}", tokens=2),
    ])
    with make_client(root, database, factory=lambda: provider) as client:
        started = client.post("/api/runs", json={
            "prompt": f"write the secret {secret}", "session_id": "approval-session",
            "tools": ["write_file"], "permission": "read_only",
        }).json()
        approval = started["pending_approval"]
        assert started["run_status"] == "waiting_approval"
        assert approval["arguments"]["content"] == "[REDACTED]"
        assert secret not in json.dumps(started)
        assert client.post(f"/api/approvals/{approval['id']}",
                           json={"decision": "approved", "actor": "reviewer"}).status_code == 200
        resumed = client.post(f"/api/runs/{started['result']['run_id']}/resume",
                              json={"approval_id": approval["id"]})
        assert resumed.status_code == 200
        assert resumed.json()["result"]["success"] is True
        assert (root / "secret.txt").read_text(encoding="utf-8") == secret
        audit = client.get("/api/audit?session_id=approval-session")
        assert [row["action"] for row in audit.json()["audits"]] == ["approval_decided"]
        assert secret not in audit.text
        run_id = started["result"]["run_id"]

    with make_client(root, database) as client:
        detail = client.get("/api/sessions/approval-session").json()
        assert detail["session"]["status"] == "completed"
        assert [(row["id"], row["status"]) for row in detail["approvals"]] == [
            (approval["id"], "approved")]
        assert [row["action"] for row in detail["audits"]] == ["approval_decided"]
        assert secret not in json.dumps(detail)
        assert detail["usage"]["total_tokens"] == 3
        assert (root / "secret.txt").read_text(encoding="utf-8") == secret
        assert client.post(f"/api/runs/{run_id}/resume", json={}).status_code == 404


def test_subagent_inherits_workspace_write_and_is_not_redispatched(tmp_path, monkeypatch):
    from app.tools.builtin import BuiltinTools

    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "inherit.db"
    executions = []
    original = BuiltinTools.write_file

    def tracked(self, file_path, content):
        executions.append((file_path, content))
        return original(self, file_path, content)

    monkeypatch.setattr(BuiltinTools, "write_file", tracked)
    parent = FakeProvider([
        ModelResponse(tool_calls=[call(DELEGATE_TOOL, {"prompt": "write delegated"},
                                       "delegate-write")], finish_reason="tool_calls"),
        ModelResponse(content="parent done", tokens=1),
        ModelResponse(content="parent done", tokens=1),
    ])
    subagent = FakeProvider([
        ModelResponse(tool_calls=[call("write_file", {
            "file_path": "delegated.txt", "content": "delegated body"}, "sub-write")],
            finish_reason="tool_calls", tokens=2),
        ModelResponse(content="subagent wrote", tokens=3),
    ])
    with make_client(root, database, factory=lambda: parent,
                     subagent_factory=lambda: subagent) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a write", "session_id": "inherit-session",
            "permission": "workspace_write",
            "tools": ["read_file", "write_file", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True
        assert body["subagents"][0]["status"] == "success"
        assert body["subagents"][0]["summary"] == "subagent wrote"
        assert client.get("/api/approvals").json()["approvals"] == []
        assert executions == [("delegated.txt", "delegated body")]
        assert (root / "delegated.txt").read_text(encoding="utf-8") == "delegated body"
        run_id = body["result"]["run_id"]

    with make_client(root, database) as client:
        rows = client.get("/api/subagents?session_id=inherit-session").json()["subagents"]
        assert len(rows) == 1 and rows[0]["status"] == "success"
        assert rows[0]["tokens"] == 5
        assert client.get(f"/api/runs/{run_id}").json()["result"]["success"] is True
        assert executions == [("delegated.txt", "delegated body")]


def test_reused_model_call_ids_are_scoped_per_turn(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "call-ids.db"
    with make_client(root, database) as client:
        for prompt in ("first list", "second list"):
            body = client.post("/api/runs", json={
                "prompt": prompt, "session_id": "reused-ids",
                "tools": ["list_files"],
            }).json()
            assert body["result"]["success"] is True
            assert body["result"]["response"] == (
                "Offline demonstration finished. This is a scripted response.")
    with make_client(root, database) as client:
        rows = client.get("/api/sessions/reused-ids/tool-calls").json()["tool_calls"]
        assert [(row["id"], row["status"]) for row in rows] == [
            ("offline-list", "completed"), ("offline-list", "completed")]
        assert len({row["stored_id"] for row in rows}) == 2


@pytest.mark.parametrize("failure", ["truncation", "exception"])
def test_settled_model_failure_keeps_session_promptable_across_restart(tmp_path, failure):
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / f"failure-{failure}.db"

    def failed_provider():
        if failure == "truncation":
            return FakeProvider([ModelResponse(
                content="partial answer", finish_reason="length", tokens=2)])
        return FakeProvider([])

    queued = [
        failed_provider(),
        FakeProvider([ModelResponse(content="recovered before restart", tokens=1)]),
        FakeProvider([ModelResponse(content="recovered after restart", tokens=1)]),
    ]

    def factory():
        return queued.pop(0)

    with make_client(root, database, factory=factory) as client:
        failed = client.post("/api/runs", json={
            "prompt": "fail the first turn", "session_id": "retry-session",
        })
        assert failed.status_code == 502
        assert failed.json()["result"]["success"] is False
        failed_run = failed.json()["result"]["run_id"]
        detail = client.get("/api/sessions/retry-session").json()
        assert detail["session"]["status"] == "open"
        assert detail["session"]["resumable"] is False
        assert [(turn["id"], turn["status"]) for turn in detail["turns"]] == [
            (failed_run, "failed")]
        reason = detail["turns"][0]["finish_reason"]
        assert reason

        # A settled failure is not an unfinished turn: the same explicit prompt
        # opens a new turn before any restart.
        retried = client.post("/api/runs", json={
            "prompt": "try again", "session_id": "retry-session",
        })
        assert retried.status_code == 200
        assert retried.json()["result"]["success"] is True
        second_run = retried.json()["result"]["run_id"]
        assert second_run != failed_run

    with make_client(root, database, factory=factory) as client:
        after = client.post("/api/runs", json={
            "prompt": "once more after restart", "session_id": "retry-session",
        })
        assert after.status_code == 200
        assert after.json()["result"]["success"] is True
        detail = client.get("/api/sessions/retry-session").json()
        assert [(turn["id"], turn["status"]) for turn in detail["turns"]] == [
            (failed_run, "failed"), (second_run, "completed"),
            (after.json()["result"]["run_id"], "completed")]
        # The settled failure keeps its own reason and event history.
        assert detail["turns"][0]["finish_reason"] == reason
        kinds = [event["kind"] for event in event_pages(client, "retry-session", limit=100)]
        assert kinds.count("turn_failed") == 1
        assert kinds.count("turn_completed") == 2


def test_failure_with_unknown_side_effect_keeps_session_blocked(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "unknown-failure.db"

    async def prepare():
        store = SqliteStore(database, workspace=root)
        session_id = (await store.create_session(title="unknown failure")).id
        await store.start_turn(session_id, "dispatch a write and fail")
        await store.record_assistant_turn(session_id, ApiResponse(tool_calls=[
            api_call("write_file", {"file_path": "unknown.txt", "content": "unobserved"},
                     "write-unknown")]))
        assert await store.claim_tool_call(
            "write-unknown", from_status=ToolCallStatus.PENDING,
            to_status=ToolCallStatus.DISPATCHED)
        # No observation exists: this failure cannot prove the write did not
        # happen, so it must not reopen the session like an ordinary failure.
        await store.fail_turn(session_id, "model_failed_after_dispatch")
        return session_id

    session_id = asyncio.run(prepare())
    with make_client(root, database) as client:
        session = client.get(f"/api/sessions/{session_id}").json()["session"]
        assert session["status"] == "failed" and session["resumable"] is False
        assert client.post("/api/runs", json={
            "prompt": "do not replay", "session_id": session_id}).status_code == 409
        assert client.post(f"/api/sessions/{session_id}/resume", json={}).status_code == 409
        assert not (root / "unknown.txt").exists()


def test_restart_settles_subagent_waiting_approval_without_redispatch(tmp_path, monkeypatch):
    from app.tools.builtin import BuiltinTools

    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "subagent-restart.db"
    executions = []
    original = BuiltinTools.write_file

    def tracked(self, file_path, content):
        executions.append((file_path, content))
        return original(self, file_path, content)

    monkeypatch.setattr(BuiltinTools, "write_file", tracked)
    parent = FakeProvider([
        ModelResponse(tool_calls=[call(DELEGATE_TOOL, {"prompt": "write delegated"},
                                       "delegate-wait")], finish_reason="tool_calls"),
        ModelResponse(content="parent finished", tokens=1),
        ModelResponse(content="parent finished", tokens=1),
    ])
    subagent = FakeProvider([
        ModelResponse(tool_calls=[call("write_file", {
            "file_path": "restart-write.txt", "content": "must not be written"}, "sub-write")],
            finish_reason="tool_calls", tokens=4),
        ModelResponse(content="subagent wrote", tokens=6),
    ])

    with make_client(root, database, factory=lambda: parent,
                     subagent_factory=lambda: subagent) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate a write and restart", "session_id": "restart-subagent",
            "tools": ["read_file", "write_file", DELEGATE_TOOL],
        }).json()
        assert body["result"]["success"] is True
        row = wait_until(
            lambda: (lambda items: items[0] if items and items[0]["status"] == "waiting_approval"
                     else None)(client.get(
                         "/api/subagents?session_id=restart-subagent").json()["subagents"]),
            message="subagent waiting for approval",
        )
        run_id, approval_id = row["id"], row["approval_id"]
        assert approval_id and row["approval_status"] == "pending"
        assert (row["tokens"], row["steps"]) == (4, 1)
        allowed_tools, parent_run = row["allowed_tools"], body["result"]["run_id"]
        assert client.get("/api/approvals?pending=1").json()["approvals"]

    assert executions == [] and not (root / "restart-write.txt").exists()

    with make_client(root, database) as client:
        detail = client.get(f"/api/subagents/{run_id}").json()["subagent"]
        assert detail["status"] == "failed"
        assert detail["approval_id"] == approval_id
        assert detail["approval_status"] == "expired"
        assert (detail["tokens"], detail["steps"]) == (4, 1)
        assert detail["allowed_tools"] == allowed_tools
        session = client.get("/api/sessions/restart-subagent").json()
        assert session["session"]["status"] == "completed"
        assert session["session"]["resumable"] is False
        assert [turn["status"] for turn in session["turns"]] == ["completed"]
        assert session["subagents"][0]["status"] == "failed"
        assert client.get("/api/approvals?pending=1").json()["approvals"] == []
        assert client.get(
            "/api/sessions/restart-subagent/approvals?pending=1").json()["approvals"] == []
        audits = client.get("/api/audit?session_id=restart-subagent").json()["audits"]
        expired = [row for row in audits if row["action"] == "approval_expired"]
        assert len(expired) == 1
        assert json.loads(expired[0]["detail"])["approval_id"] == approval_id
        assert client.get(f"/api/runs/{parent_run}").json()["subagents"][0]["status"] == "failed"

        late = client.post(f"/api/approvals/{approval_id}", json={"decision": "approved"})
        assert late.status_code == 404
        assert executions == [] and not (root / "restart-write.txt").exists()

    # A second restart finds the terminal row and must not add another audit.
    with make_client(root, database) as client:
        assert client.get(f"/api/subagents/{run_id}").json()["subagent"]["status"] == "failed"
        audits = client.get("/api/audit?session_id=restart-subagent").json()["audits"]
        assert [row["action"] for row in audits].count("approval_expired") == 1
        assert executions == [] and not (root / "restart-write.txt").exists()

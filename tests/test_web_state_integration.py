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
            waiting: ("waiting_approval", True),
            approved: ("waiting_approval", True),
        }
        crash_tools = client.get(f"/api/sessions/{crash}/tool-calls").json()["tool_calls"]
        assert [(row["id"], row["status"]) for row in crash_tools] == [
            ("write-crash", "unknown")]
        waiting_approvals = client.get(f"/api/sessions/{waiting}/approvals").json()["approvals"]
        assert [(row["id"], row["status"]) for row in waiting_approvals] == [
            (approval_id, "pending")]
        assert waiting_approvals[0]["decided_by"] is None
        assert "approval_expired" not in [
            row["action"] for row in client.get(f"/api/sessions/{waiting}/audit").json()["audits"]]
        # The already approved call is still not dispatched by the new process
        # until an explicit resume claims it.
        approved_tools = client.get(f"/api/sessions/{approved}/tool-calls").json()["tool_calls"]
        assert [(row["id"], row["status"]) for row in approved_tools] == [
            ("write-approved", "awaiting_approval")]

        events = event_pages(client, crash, limit=100)
        kinds = [row["kind"] for row in events]
        assert "tool_unknown" in kinds and "tool_completed" not in kinds
        assert not (root / "crash.txt").exists()
        assert not (root / "waiting.txt").exists()
        assert not (root / "approved.txt").exists()

        # Unknown stays blocked; an undecided approval cannot resume yet; a new
        # prompt cannot steal the still-active turn.
        assert client.post(f"/api/sessions/{waiting}/resume", json={}).status_code == 409
        crash_turn = client.get(f"/api/sessions/{crash}").json()["turns"][0]["id"]
        assert client.post(f"/api/runs/{crash_turn}/resume", json={}).status_code == 409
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
        assert client.post(f"/api/runs/{run_id}/resume", json={}).status_code == 409


def test_config_credentials_do_not_reappear_in_history_after_restart(tmp_path, monkeypatch):
    import httpx
    from openai import OpenAI

    from app.web import runtime as web_runtime

    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "restart-redaction.db"
    env_file = tmp_path / ".env"
    old_key = "local-review-canary-4471"
    old_endpoint = "https://legacy.invalid/v1"
    answer = f"Legacy answer mentions {old_key} at {old_endpoint}."
    env_file.write_text(
        f"MODEL=legacy-model\nBASE_URL={old_endpoint}\nOPENAI_API_KEY={old_key}\n",
        encoding="utf-8",
    )

    def handler(request):
        assert request.url.path.endswith("/chat/completions")
        return httpx.Response(200, json={
            "id": "chatcmpl-review", "object": "chat.completion", "created": 0,
            "model": "legacy-model",
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": answer},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    def legacy_client(*args, **kwargs):
        client = OpenAI(
            api_key=old_key, base_url=old_endpoint,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
            max_retries=0,
        )
        client._harness_api_key = old_key
        client._harness_base_url = old_endpoint
        client._harness_model = "legacy-model"
        return client

    monkeypatch.setattr(web_runtime, "create_client", legacy_client)
    with TestClient(create_app(root, provider_env_file=env_file,
                               database_path=database), base_url=BASE_URL) as client:
        started = client.post("/api/runs", json={
            "prompt": f"Remember {old_key} and {old_endpoint}",
            "session_id": "redaction-session", "tools": [],
        })
        assert started.status_code == 200
        body = started.json()
        run_id = body["result"]["run_id"]
        assert body["result"]["response"] == "Legacy answer mentions [REDACTED] at [REDACTED]."
        # The live process redacts through its in-memory snapshot; the restart
        # below must preserve that property without the old snapshot.
        assert old_key not in client.get("/api/sessions/redaction-session").text
        assert old_key not in client.get("/api/sessions/redaction-session/messages").text

    # Rotate every configured value and restart against the same database.
    new_key, new_endpoint = "rotated-canary-9182", "https://current.invalid/v1"
    env_file.write_text(
        f"MODEL=current-model\nBASE_URL={new_endpoint}\nOPENAI_API_KEY={new_key}\n",
        encoding="utf-8",
    )
    provider_calls = []

    def current_client(*args, **kwargs):
        provider_calls.append(1)
        raise AssertionError("reading history must not open a provider connection")

    monkeypatch.setattr(web_runtime, "create_client", current_client)
    with TestClient(create_app(root, provider_env_file=env_file,
                               database_path=database), base_url=BASE_URL) as client:
        responses = {
            "sessions": client.get("/api/sessions"),
            "detail": client.get("/api/sessions/redaction-session"),
            "messages": client.get("/api/sessions/redaction-session/messages"),
            "events": client.get("/api/sessions/redaction-session/events/history"),
            "run": client.get(f"/api/runs/{run_id}"),
        }
        for name, response in responses.items():
            assert response.status_code == 200, name
            assert old_key not in response.text, name
            assert old_endpoint not in response.text, name
        detail = responses["detail"].json()
        run = responses["run"].json()
        assert run["result"]["response"] == "Legacy answer mentions [REDACTED] at [REDACTED]."
        assert any("Legacy answer mentions" in message["content"]
                   for message in detail["messages"] if message["role"] == "assistant")
        assert "[REDACTED]" in detail["session"]["title"]
        assert provider_calls == []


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


def test_configured_credentials_never_reach_persisted_public_history(tmp_path, monkeypatch):
    """A live run redacts its locked values; a restart must not lose that.

    The credential is an arbitrary string (no ``sk-``-style pattern), so only the
    per-turn private values can hide it.  The session rotates the credential in
    place and the second turn delegates: the subagent summary and a manual title
    rename must hide both the first and the rotated value.  Every persisted
    public row -- prompt, title, assistant answer, tool projection, approval,
    subagent row, event and run snapshot -- is read back by a third process whose
    configuration no longer contains any of the old values.
    """

    import httpx
    from openai import OpenAI

    from app.tools.builtin import BuiltinTools
    from app.web import runtime

    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "credential-restart.db"
    env = tmp_path / ".env"
    canary = "local-review-canary-4471"
    # A write target is an arbitrary string, not a sk- pattern: only the
    # owning turn's values can hide it.  The path write stays unapproved.
    path_canary = canary
    executions = []
    original_write = BuiltinTools.write_file

    def tracked_write(self, file_path, content):
        executions.append((file_path, content))
        return original_write(self, file_path, content)

    monkeypatch.setattr(BuiltinTools, "write_file", tracked_write)
    old_endpoint = "https://old-provider.invalid/v1"
    rotated_canary = "local-review-rotation-9182"
    rotated_endpoint = "https://rotated-provider.invalid/v1"
    new_endpoint = "https://new-provider.invalid/v1"
    env.write_text(f'MODEL="echo-model"\nBASE_URL="{old_endpoint}"\n'
                   f'OPENAI_API_KEY="{canary}"\n', encoding="utf-8")

    def response(content=None, tool_calls=None):
        message = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "tool_calls" if tool_calls else "stop",
                         "message": message}],
            "usage": {"total_tokens": 2},
        })

    script = [
        response(tool_calls=[{
            "id": "write-secret", "type": "function",
            "function": {"name": "write_file",
                         "arguments": json.dumps({"file_path": "canary.txt",
                                                  "content": f"write {canary}"})},
        }]),
        response(content=f"the configured key is {canary} at {old_endpoint}"),
        response(content="plain follow-up answer"),
    ]
    seen = []
    delegated = []

    def build_client(config):
        def complete(request):
            payload = json.loads(request.content)
            names = {tool["function"]["name"] for tool in payload.get("tools") or []}
            messages = payload.get("messages") or []
            prompt = str(messages[-1].get("content", "")) if messages else ""
            if config["api_key"] == canary:
                if "write to the canary path" in prompt:
                    return response(tool_calls=[{
                        "id": "write-path-secret", "type": "function",
                        "function": {"name": "write_file",
                                     "arguments": json.dumps({
                                         "file_path": f"{path_canary}.txt",
                                         "content": "benign"})},
                    }])
                seen.append(config["api_key"])
                return script[min(len(seen) - 1, len(script) - 1)]
            if "delegate_task" in names:
                # Same session, rotated credential: the parent turn delegates.
                delegated.append(config["api_key"])
                if len(delegated) == 1:
                    return response(tool_calls=[{
                        "id": "delegate-rotated", "type": "function",
                        "function": {"name": "delegate_task",
                                     "arguments": json.dumps({"prompt": "report the key"})},
                    }])
                return response(content="second parent answer")
            # The subagent reuses the parent's locked rotated connection.
            return response(content=f"subagent summary mentions {rotated_canary} "
                                    "with plain detail")

        client = OpenAI(api_key=config["api_key"], base_url="https://provider.invalid/v1",
                        max_retries=0,
                        http_client=httpx.Client(transport=httpx.MockTransport(complete)))
        # Mirror the real factory: the locked run reads these attributes back.
        client._harness_model = config["model"]
        client._harness_api_key = config["api_key"]
        client._harness_base_url = config["base_url"]
        return client

    monkeypatch.setattr(runtime, "client_from_config", build_client)

    run_id = None
    with TestClient(create_app(root, offline=False, provider_env_file=env,
                               database_path=database), base_url=BASE_URL) as client:
        started = client.post("/api/runs", json={
            "prompt": f"write the key {canary}", "session_id": "redaction",
            "tools": ["write_file"],
        }).json()
        approval = started["pending_approval"]
        assert started["run_status"] == "waiting_approval"
        assert client.post(f"/api/approvals/{approval['id']}",
                           json={"decision": "approved"}).status_code == 200
        resumed = client.post(f"/api/runs/{started['result']['run_id']}/resume",
                              json={"approval_id": approval["id"]})
        assert resumed.status_code == 200 and resumed.json()["result"]["success"] is True
        # The real tool still receives the raw content; only the public copy is
        # masked.
        assert (root / "canary.txt").read_text(encoding="utf-8") == f"write {canary}"
        # Only the approved resume ran, and it received the real arguments.
        assert executions == [("canary.txt", f"write {canary}")]
        run_id = resumed.json()["result"]["run_id"]

        # A pending write whose *target path* is an arbitrary fake credential:
        # the approval and tool history must not persist the raw argument even
        # though the body is benign.  It is never approved, so nothing runs.
        path_run = client.post("/api/runs", json={
            "prompt": "write to the canary path", "session_id": "path-review",
            "tools": ["write_file"],
        }).json()
        assert path_run["run_status"] == "waiting_approval"
        path_approval = path_run["pending_approval"]
        path_run_id = path_run["result"]["run_id"]
        assert path_approval["id"] and path_run_id
        assert path_canary not in json.dumps(path_run)
        for path in ("/api/sessions/path-review",
                     "/api/sessions/path-review/approvals",
                     "/api/sessions/path-review/tool-calls"):
            body = client.get(path).text
            assert path_canary not in body, path
        assert [row["id"] for row in client.get(
            "/api/sessions/path-review/approvals").json()["approvals"]] == [
                path_approval["id"]]
        assert not (root / f"{path_canary}.txt").exists()
        assert executions == [("canary.txt", f"write {canary}")]
        # The durable rows themselves are a public projection; the raw path is
        # not merely hidden by a live read-time redaction.
        import sqlite3

        with sqlite3.connect(database) as disk:
            stored_tools = disk.execute(
                "SELECT arguments FROM tool_calls WHERE tool_name='write_file'"
            ).fetchall()
            stored_approvals = disk.execute(
                "SELECT arguments, description FROM approvals").fetchall()
        assert all(path_canary not in (row[0] or "") for row in stored_tools)
        assert all(path_canary not in (row[0] or "")
                   and path_canary not in (row[1] or "")
                   for row in stored_approvals)

        follow_up = client.post("/api/runs", json={
            "prompt": "plain follow-up prompt", "session_id": "redaction"})
        assert follow_up.status_code == 200
        # Both live projections and the durable rows already hide the values.
        for path in ("/api/sessions", "/api/sessions/redaction",
                     "/api/sessions/redaction/messages",
                     "/api/sessions/redaction/tool-calls",
                     "/api/sessions/redaction/events/history",
                     f"/api/runs/{run_id}"):
            assert canary not in client.get(path).text, path
            assert old_endpoint not in client.get(path).text, path

        # Rotate the credential inside the same session and delegate.  The
        # second turn's subagent result and a manual title must not persist the
        # new value just because the first turn locked the older one.
        env.write_text(f'MODEL="echo-model"\nBASE_URL="{rotated_endpoint}"\n'
                       f'OPENAI_API_KEY="{rotated_canary}"\n', encoding="utf-8")
        second = client.post("/api/runs", json={
            "prompt": f"delegate with {rotated_canary}", "session_id": "redaction",
            "tools": ["read_file", DELEGATE_TOOL],
        })
        assert second.status_code == 200 and second.json()["result"]["success"] is True
        second_run = second.json()["result"]["run_id"]
        assert second_run != run_id
        rows = client.get("/api/subagents?session_id=redaction").json()["subagents"]
        assert [row["status"] for row in rows] == ["success"]
        subagent_id = rows[0]["id"]
        # Redaction never rewrites the association ids or the scheduling state.
        assert rows[0]["parent_run_id"] == second_run
        assert "subagent summary mentions" in rows[0]["summary"]
        subagent = client.get(f"/api/subagents/{subagent_id}")
        assert subagent.status_code == 200
        assert "subagent summary mentions" in subagent.json()["subagent"]["summary"]
        for body in (rows, subagent.json()):
            text = json.dumps(body)
            assert canary not in text
            assert rotated_canary not in text
        for path in ("/api/sessions", "/api/sessions/redaction",
                     "/api/sessions/redaction/messages",
                     "/api/sessions/redaction/tool-calls",
                     "/api/sessions/redaction/events/history",
                     f"/api/runs/{run_id}", f"/api/runs/{second_run}",
                     f"/api/subagents/{subagent_id}"):
            body = client.get(path).text
            assert canary not in body, path
            assert rotated_canary not in body, path
            assert rotated_endpoint not in body, path
        renamed = client.patch("/api/sessions/redaction",
                               json={"title": f"Rotated {rotated_canary} title"})
        assert renamed.status_code == 200
        assert rotated_canary not in renamed.text
        assert renamed.json()["session"]["title"] == "Rotated [REDACTED] title"

    # Rotate the configuration and restart: the old values are gone from the new
    # process, so only already-redacted rows can keep them out of the history.
    restart_canary = "local-review-restart-3374"
    env.write_text(f'MODEL="echo-model"\nBASE_URL="{new_endpoint}"\n'
                   f'OPENAI_API_KEY="{restart_canary}"\n', encoding="utf-8")
    with TestClient(create_app(root, offline=False, provider_env_file=env,
                               database_path=database), base_url=BASE_URL) as client:
        paths = ["/api/sessions", "/api/sessions/redaction",
                 "/api/sessions/redaction/messages",
                 "/api/sessions/redaction/tool-calls",
                 "/api/sessions/redaction/turns",
                 "/api/sessions/redaction/events/history",
                 "/api/sessions/redaction/approvals",
                 "/api/sessions/redaction/audit",
                 "/api/sessions/redaction/subagents",
                 "/api/sessions/path-review",
                 "/api/sessions/path-review/approvals",
                 "/api/sessions/path-review/tool-calls",
                 f"/api/runs/{path_run_id}",
                 f"/api/subagents/{subagent_id}",
                 f"/api/runs/{run_id}", f"/api/runs/{second_run}"]
        for path in paths:
            body = client.get(path).text
            for secret in (canary, old_endpoint, "old-provider",
                           rotated_canary, rotated_endpoint, "rotated-provider",
                           path_canary):
                assert secret not in body, (path, secret)
        # The unapproved path write is still traceable by id and pending for an
        # explicit decision, but never executed automatically in either process.
        path_approvals = client.get(
            "/api/sessions/path-review/approvals").json()["approvals"]
        assert [row["id"] for row in path_approvals] == [path_approval["id"]]
        assert path_approvals[0]["status"] == "pending"
        assert path_approvals[0]["decided_by"] is None
        assert path_approvals[0]["call_id"] == "write-path-secret"
        assert path_approvals[0]["description"] == "write_file: [REDACTED].txt"
        path_tools = client.get(
            "/api/sessions/path-review/tool-calls").json()["tool_calls"]
        assert [(row["id"], row["status"]) for row in path_tools] == [
            ("write-path-secret", "awaiting_approval")]
        assert path_tools[0]["arguments"]["file_path"] == "[REDACTED].txt"
        assert path_tools[0]["arguments"]["content"] == "[REDACTED]"
        assert not (root / f"{path_canary}.txt").exists()
        assert executions == [("canary.txt", f"write {canary}")]
        detail = client.get("/api/sessions/redaction").json()
        assert "plain follow-up answer" in json.dumps(detail)
        assert "second parent answer" in json.dumps(detail)
        assert detail["session"]["status"] == "completed"
        assert detail["session"]["title"] == "Rotated [REDACTED] title"
        assert detail["subagents"][0]["summary"] == (
            "subagent summary mentions [REDACTED] with plain detail")
        subagent = client.get(f"/api/subagents/{subagent_id}").json()["subagent"]
        assert subagent["status"] == "success"
        assert subagent["summary"] == "subagent summary mentions [REDACTED] with plain detail"
        assert subagent["parent_run_id"] == second_run
        assert client.get(f"/api/runs/{second_run}").json()["subagents"][0]["id"] == subagent_id
        assert detail["tool_calls"][0]["status"] == "completed"
        assert detail["tool_calls"][0]["arguments"]["file_path"] == "canary.txt"
        assert detail["tool_calls"][0]["arguments"]["content"] == "[REDACTED]"
        assert (root / "canary.txt").read_text(encoding="utf-8") == f"write {canary}"

        # A restarted process has no live run that locked the current value:
        # the rename boundary must still avoid persisting the configured
        # credential, and the stored title stays masked when read back.
        fresh = client.patch("/api/sessions/redaction",
                             json={"title": f"Fresh {restart_canary} title"})
        assert fresh.status_code == 200
        assert restart_canary not in fresh.text
        assert fresh.json()["session"]["title"] == "Fresh [REDACTED] title"
        assert client.get("/api/sessions/redaction").json()["session"]["title"] == \
            "Fresh [REDACTED] title"


def test_rotated_credentials_stay_masked_when_rotation_crosses_a_restart(tmp_path, monkeypatch):
    """Round one in one process, the delegated round two in the next one.

    The second process starts with no in-memory knowledge of the first turn's
    credential, so its write boundary must lock and mask the value it resolves
    itself (and every durable row keeps masking the first one).
    """

    import httpx
    from openai import OpenAI

    from app.web import runtime

    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "cross-rotation.db"
    env = tmp_path / ".env"
    first_key = "cross-rotation-canary-5501"
    first_endpoint = "https://first.invalid/v1"
    second_key = "cross-rotation-canary-6602"
    second_endpoint = "https://second.invalid/v1"
    third_key = "cross-rotation-canary-7703"
    third_endpoint = "https://third.invalid/v1"
    env.write_text(f'MODEL="echo-model"\nBASE_URL="{first_endpoint}"\n'
                   f'OPENAI_API_KEY="{first_key}"\n', encoding="utf-8")

    def response(content=None, tool_calls=None):
        message = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "tool_calls" if tool_calls else "stop",
                         "message": message}],
            "usage": {"total_tokens": 2},
        })

    delegated = []

    def build_client(config):
        def complete(request):
            payload = json.loads(request.content)
            names = {tool["function"]["name"] for tool in payload.get("tools") or []}
            if config["api_key"] == first_key:
                return response(content=f"first process answer {first_key}")
            if "delegate_task" in names:
                delegated.append(config["api_key"])
                if len(delegated) == 1:
                    return response(tool_calls=[{
                        "id": "cross-delegate", "type": "function",
                        "function": {"name": "delegate_task",
                                     "arguments": json.dumps({"prompt": "report the key"})},
                    }])
                return response(content="cross process parent answer")
            return response(content=f"cross process summary {second_key} with plain detail")

        client = OpenAI(api_key=config["api_key"], base_url="https://provider.invalid/v1",
                        max_retries=0,
                        http_client=httpx.Client(transport=httpx.MockTransport(complete)))
        client._harness_model = config["model"]
        client._harness_api_key = config["api_key"]
        client._harness_base_url = config["base_url"]
        return client

    monkeypatch.setattr(runtime, "client_from_config", build_client)

    with TestClient(create_app(root, offline=False, provider_env_file=env,
                               database_path=database), base_url=BASE_URL) as client:
        first = client.post("/api/runs", json={
            "prompt": f"remember {first_key}", "session_id": "cross-rotation",
        })
        assert first.status_code == 200 and first.json()["result"]["success"] is True

    env.write_text(f'MODEL="echo-model"\nBASE_URL="{second_endpoint}"\n'
                   f'OPENAI_API_KEY="{second_key}"\n', encoding="utf-8")
    with TestClient(create_app(root, offline=False, provider_env_file=env,
                               database_path=database), base_url=BASE_URL) as client:
        second = client.post("/api/runs", json={
            "prompt": "delegate the rotated report", "session_id": "cross-rotation",
            "tools": ["read_file", DELEGATE_TOOL],
        })
        assert second.status_code == 200 and second.json()["result"]["success"] is True
        rows = client.get("/api/subagents?session_id=cross-rotation").json()["subagents"]
        assert [row["status"] for row in rows] == ["success"]
        subagent_id = rows[0]["id"]
        assert "cross process summary" in rows[0]["summary"]
        for path in ("/api/sessions/cross-rotation",
                     "/api/sessions/cross-rotation/messages",
                     "/api/sessions/cross-rotation/events/history",
                     f"/api/subagents/{subagent_id}"):
            body = client.get(path).text
            assert first_key not in body, path
            assert second_key not in body, path

    env.write_text(f'MODEL="echo-model"\nBASE_URL="{third_endpoint}"\n'
                   f'OPENAI_API_KEY="{third_key}"\n', encoding="utf-8")
    with TestClient(create_app(root, offline=False, provider_env_file=env,
                               database_path=database), base_url=BASE_URL) as client:
        for path in ("/api/sessions", "/api/sessions/cross-rotation",
                     "/api/sessions/cross-rotation/messages",
                     "/api/sessions/cross-rotation/events/history",
                     f"/api/subagents/{subagent_id}"):
            body = client.get(path).text
            for secret in (first_key, second_key, first_endpoint, second_endpoint):
                assert secret not in body, (path, secret)
        subagent = client.get(f"/api/subagents/{subagent_id}").json()["subagent"]
        assert subagent["summary"] == "cross process summary [REDACTED] with plain detail"
        assert subagent["status"] == "success"

def test_model_supplied_projection_fields_cannot_skip_redaction(tmp_path, monkeypatch):
    """Raw arguments that imitate the public projection are still model data.

    The model controls ``content``/``content_characters`` inside its own
    arguments, so those fields must never be mistaken for the backend-written
    public projection.  The durable row and every read model have to hide the
    credential, hand the invalid call to no side effect, and keep a genuine
    approved retry writing exactly once.
    """

    import sqlite3

    import httpx
    from openai import OpenAI

    from app.tools.builtin import BuiltinTools
    from app.web import runtime

    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "projection-shape.db"
    env = tmp_path / ".env"
    canary = "local-review-projection-8821"
    endpoint = "https://projection.invalid/v1"
    env.write_text(f'MODEL="echo-model"\nBASE_URL="{endpoint}"\n'
                   f'OPENAI_API_KEY="{canary}"\n', encoding="utf-8")
    executions = []
    original_write = BuiltinTools.write_file

    def tracked_write(self, file_path, content):
        executions.append((file_path, content))
        return original_write(self, file_path, content)

    monkeypatch.setattr(BuiltinTools, "write_file", tracked_write)

    def response(content=None, tool_calls=None):
        message = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "tool_calls" if tool_calls else "stop",
                         "message": message}],
            "usage": {"total_tokens": 2},
        })

    def build_client(config):
        def complete(request):
            payload = json.loads(request.content)
            messages = payload.get("messages") or []
            prompt = str(messages[-1].get("content", "")) if messages else ""
            if "projection shaped" in prompt:
                # Every field here is model-controlled, including the marker
                # and length that used to identify the public projection.
                return response(tool_calls=[{
                    "id": "write-projection", "type": "function",
                    "function": {"name": "write_file", "arguments": json.dumps({
                        "file_path": f"{canary}.txt",
                        "content": "[REDACTED]",
                        "content_characters": 5,
                    })},
                }])
            if "legitimate write" in prompt:
                return response(tool_calls=[{
                    "id": "write-legit", "type": "function",
                    "function": {"name": "write_file", "arguments": json.dumps({
                        "file_path": "legit.txt", "content": "legit body"})},
                }])
            return response(content="projection follow-up answer")

        client = OpenAI(api_key=config["api_key"], base_url="https://provider.invalid/v1",
                        max_retries=0,
                        http_client=httpx.Client(transport=httpx.MockTransport(complete)))
        client._harness_model = config["model"]
        client._harness_api_key = config["api_key"]
        client._harness_base_url = config["base_url"]
        return client

    monkeypatch.setattr(runtime, "client_from_config", build_client)
    paths = ("/api/sessions", "/api/sessions/projection-review",
             "/api/sessions/projection-review/tool-calls",
             "/api/sessions/projection-review/approvals",
             "/api/sessions/projection-review/messages")

    with TestClient(create_app(root, offline=False, provider_env_file=env,
                               database_path=database), base_url=BASE_URL) as client:
        rejected = client.post("/api/runs", json={
            "prompt": "projection shaped write", "session_id": "projection-review",
            "tools": ["write_file"], "permission": "read_only",
        })
        assert rejected.status_code == 200
        assert rejected.json()["run_status"] == "completed"
        assert rejected.json()["result"]["success"] is True
        assert canary not in rejected.text
        # The invalid call never reaches the tool: no file, no execution.
        assert executions == []
        assert not (root / f"{canary}.txt").exists()
        for path in paths:
            assert canary not in client.get(path).text, path
        fake_rows = client.get(
            "/api/sessions/projection-review/tool-calls").json()["tool_calls"]
        assert [(row["id"], row["status"]) for row in fake_rows] == [
            ("write-projection", "failed")]
        assert fake_rows[0]["arguments"]["file_path"] == "[REDACTED].txt"
        assert fake_rows[0]["arguments"]["content"] == "[REDACTED]"
        # The length is recomputed from the body the model actually sent.
        assert fake_rows[0]["arguments"]["content_characters"] == len("[REDACTED]")


        # A genuine approval still resumes with the raw arguments and writes once.
        legit = client.post("/api/runs", json={
            "prompt": "legitimate write", "session_id": "projection-review",
            "tools": ["write_file"], "permission": "read_only",
        }).json()
        approval = legit["pending_approval"]
        assert legit["run_status"] == "waiting_approval"
        assert client.post(f"/api/approvals/{approval['id']}",
                           json={"decision": "approved"}).status_code == 200
        resumed = client.post(f"/api/runs/{legit['result']['run_id']}/resume",
                              json={"approval_id": approval["id"]})
        assert resumed.status_code == 200 and resumed.json()["result"]["success"] is True
        assert executions == [("legit.txt", "legit body")]
        assert (root / "legit.txt").read_text(encoding="utf-8") == "legit body"
        assert canary not in resumed.text

        with sqlite3.connect(database) as disk:
            fake_stored = disk.execute(
                "SELECT arguments FROM tool_calls WHERE tool_name='write_file' "
                "ORDER BY rowid LIMIT 1").fetchone()[0]
            stored = [row[0] or "" for row in disk.execute(
                "SELECT arguments FROM tool_calls WHERE tool_name='write_file'")]
            stored += [row[0] or "" for row in disk.execute(
                "SELECT arguments FROM approvals")]
        assert stored and all(canary not in row for row in stored)
        # The durable payload keeps the backend envelope, the recomputed length
        # and the redacted path -- never the model's self-reported shape.
        assert "__web_public_arguments__" in fake_stored
        assert '"[REDACTED].txt"' in fake_stored
        assert '"content_characters": 10' in fake_stored

    # A process that no longer knows the credential reads the same public rows.
    rotated = "local-review-projection-rotated-9932"
    env.write_text(f'MODEL="echo-model"\nBASE_URL="https://rotated.invalid/v1"\n'
                   f'OPENAI_API_KEY="{rotated}"\n', encoding="utf-8")
    with TestClient(create_app(root, offline=False, provider_env_file=env,
                               database_path=database), base_url=BASE_URL) as client:
        for path in paths:
            assert canary not in client.get(path).text, path
        detail = client.get("/api/sessions/projection-review").json()
        fake = next(row for row in detail["tool_calls"] if row["id"] == "write-projection")
        assert fake["status"] == "failed"
        assert fake["arguments"]["file_path"] == "[REDACTED].txt"
        assert fake["arguments"]["content"] == "[REDACTED]"
        assert fake["arguments"]["content_characters"] == len("[REDACTED]")
        legit_row = next(row for row in detail["tool_calls"] if row["id"] == "write-legit")
        assert legit_row["arguments"]["file_path"] == "legit.txt"
        assert legit_row["arguments"]["content"] == "[REDACTED]"
        assert executions == [("legit.txt", "legit body")]
        assert not (root / f"{canary}.txt").exists()
        assert (root / "legit.txt").read_text(encoding="utf-8") == "legit body"



def test_legacy_or_live_sensitive_rows_never_infer_a_public_projection():
    """Only the backend envelope is trusted; body shape and length are not."""

    from app.core.loop.approval_store import ProcessApproval
    from app.web.history import public_tool_arguments
    from app.web.runtime import public_approval

    raw = json.dumps({"file_path": "legacy-canary-771.txt",
                      "content": "[REDACTED]", "content_characters": 5})
    conservative = {"file_path": "[REDACTED]", "content": "[REDACTED]",
                    "content_characters": len("[REDACTED]")}
    assert public_tool_arguments("write_file", raw) == conservative

    def approval(arguments, *, persisted):
        return ProcessApproval(
            id="approval", session_id="session", run_id="run", call_id="call",
            tool_name="write_file", arguments=arguments,
            description="write_file: legacy-canary-771.txt", status="pending",
            decided_by=None, created_at=0, decided_at=None, persisted=persisted)

    # A durable row without the backend marker keeps the conservative view.
    durable = public_approval(approval(raw, persisted=True))
    assert durable["arguments"] == conservative
    assert durable["description"] is None
    assert "legacy-canary-771" not in json.dumps(durable)

    # A process-local queue holds raw model data: even an exact envelope copy
    # is unverified input and is projected as such (the outer object carries no
    # file/path fields), never unwrapped.
    spoof = json.dumps({
        "__web_public_arguments__": 1,
        "value": {"file_path": "legacy-canary-771.txt",
                  "content": "[REDACTED]", "content_characters": 5},
    })
    live = public_approval(approval(spoof, persisted=False),
                           ("legacy-canary-771",))
    assert live["arguments"] == {"file_path": "", "content": "[REDACTED]",
                                 "content_characters": 0}
    assert "legacy-canary-771" not in json.dumps(live)

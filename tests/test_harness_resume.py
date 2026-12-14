"""Durable Web resume across process restarts: pending approval, safe claims."""

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.common.api.llm_provider import ModelResponse as ApiResponse, ModelToolCall
from app.common.api.state_store import ApprovalDecision, ToolCallStatus
from app.common.model.runtime import ModelResponse, ToolCall
from app.core.provider import FakeProvider
from app.state.persistence.store import SqliteStore
from app.tools.builtin import BuiltinTools
from app.web.api import create_app

BASE_URL = "http://127.0.0.1:8080"


def make_client(root, database, *, factory=None, subagent_factory=None,
                offline=True, provider_env_file=None):
    return TestClient(
        create_app(root, offline=offline, fake_provider_factory=factory,
                   fake_subagent_factory=subagent_factory,
                   provider_env_file=provider_env_file,
                   database_path=database),
        base_url=BASE_URL,
    )


def tracked_writes(monkeypatch):
    executions = []
    original = BuiltinTools.write_file

    def tracked(self, file_path, content):
        executions.append((file_path, content))
        return original(self, file_path, content)

    monkeypatch.setattr(BuiltinTools, "write_file", tracked)
    return executions


def call(name, arguments, call_id):
    return ToolCall(call_id, name, json.dumps(arguments))


def api_call(name, arguments, call_id):
    return ModelToolCall(call_id, name, json.dumps(arguments))


def test_pending_approval_turn_resumes_across_two_service_starts_once(
        tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "resume.db"

    with make_client(root, database) as client:
        started = client.post("/api/runs", json={
            "prompt": "write the demo file", "session_id": "durable",
            "tools": ["write_file"], "permission": "read_only",
        })
        assert started.status_code == 200
        body = started.json()
        assert body["run_status"] == "waiting_approval"
        approval = body["pending_approval"]
        run_id, approval_id = body["result"]["run_id"], approval["id"]
        assert approval["status"] == "pending" and approval["resume_required"] is True
        session = client.get("/api/sessions/durable").json()
        assert session["session"]["status"] == "waiting_approval"
        assert session["session"]["resumable"] is True
        assert not (root / "approval-demo.txt").exists() and executions == []
        listed = client.get("/api/sessions/durable/checkpoints")
        assert listed.status_code == 200, listed.text
        assert not any(row["kind"] == "write" for row in listed.json()["checkpoints"])

    # A second real service start against the same temporary database keeps
    # the original waiting turn and its undecided approval.
    with make_client(root, database) as client:
        session = client.get("/api/sessions/durable").json()
        assert session["session"]["status"] == "waiting_approval"
        assert session["session"]["resumable"] is True
        snapshot = client.get(f"/api/runs/{run_id}").json()
        assert snapshot["run"]["status"] == "waiting_approval"
        assert snapshot["run"]["resumable"] is True
        assert snapshot["pending_approval"]["id"] == approval_id
        assert snapshot["pending_approval"]["resume_required"] is True
        pending = client.get("/api/approvals?pending=1").json()["approvals"]
        assert [row["id"] for row in pending] == [approval_id]
        assert pending[0]["resume_required"] is True
        # Undecided approval cannot resume or dispatch yet.
        early = client.post(f"/api/runs/{run_id}/resume", json={"approval_id": approval_id})
        assert early.status_code == 409
        assert executions == [] and not (root / "approval-demo.txt").exists()

        decided = client.post(
            f"/api/sessions/durable/approvals/{approval_id}",
            json={"decision": "approved", "actor": "reviewer"})
        assert decided.status_code == 200
        assert decided.json()["approval"]["status"] == "approved"
        assert decided.json()["resume_required"] is True

        resumed = client.post(f"/api/runs/{run_id}/resume",
                              json={"approval_id": approval_id})
        assert resumed.status_code == 200
        payload = resumed.json()
        assert payload["run_status"] == "completed"
        assert payload["result"]["success"] is True
        assert payload["result"]["response"] == (
            "Offline demonstration finished. This is a scripted response.")
        assert payload["result"]["tool_calls"] == 1
        assert payload["result"]["iterations"] == 2
        assert executions == [
            ("approval-demo.txt", "Offline approval demonstration.")]
        assert (root / "approval-demo.txt").read_text(encoding="utf-8") == (
            "Offline approval demonstration.")
        kinds = [event["kind"] for event in payload["events"]]
        assert "approval_decided" in kinds and kinds.count("tool_start") == 1
        assert kinds.count("tool_end") == 1 and kinds[-1] == "agent_end"

        duplicate = client.post(f"/api/runs/{run_id}/resume",
                                json={"approval_id": approval_id})
        assert duplicate.status_code == 409
        assert executions == [
            ("approval-demo.txt", "Offline approval demonstration.")]

    # The private executable payload is deleted once the turn settles; public
    # history remains the redacted projection.
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM web_tool_payloads").fetchone()[0] == 0
        stored = db.execute(
            "SELECT arguments FROM tool_calls WHERE tool_name='write_file'").fetchall()
    assert stored and all("Offline approval demonstration" not in (row[0] or "")
                          for row in stored)

    # A third service start sees a completed, non-resumable history.
    with make_client(root, database) as client:
        session = client.get("/api/sessions/durable").json()
        assert session["session"]["status"] == "completed"
        assert session["session"]["resumable"] is False
        snapshot = client.get(f"/api/runs/{run_id}").json()
        assert snapshot["run"]["status"] == "completed"
        assert snapshot["run"]["resumable"] is False
        assert snapshot["result"]["success"] is True
        roles = [message["role"] for message in session["messages"]]
        assert roles == ["user", "assistant", "tool", "assistant"]
        assert client.post(f"/api/runs/{run_id}/resume", json={}).status_code == 409
        assert client.post("/api/sessions/durable/resume", json={}).status_code == 409
        assert executions == [
            ("approval-demo.txt", "Offline approval demonstration.")]

        checkpoints_url = "/api/sessions/durable/checkpoints"
        listed = client.get(checkpoints_url)
        assert listed.status_code == 200, listed.text
        [checkpoint] = [row for row in listed.json()["checkpoints"]
                        if row["kind"] == "write"]
        assert checkpoint["kind"] == "write"
        assert checkpoint["target"] == "approval-demo.txt"
        rollback_url = f"{checkpoints_url}/{checkpoint['id']}"
        preview = client.get(f"{rollback_url}/preview")
        assert preview.status_code == 200, preview.text
        assert preview.json()["counts"]["ready"] == 1
        rolled_back = client.post(f"{rollback_url}/rollback", json={})
        assert rolled_back.status_code == 200, rolled_back.text
        assert not (root / "approval-demo.txt").exists()
        assert len(executions) == 1


def test_approved_before_restart_resumes_once_with_concurrent_duplicate_guard(
        tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "approved.db"
    with make_client(root, database) as client:
        body = client.post("/api/runs", json={
            "prompt": "write after approval", "session_id": "approved",
            "tools": ["write_file"], "permission": "read_only",
        }).json()
        approval = body["pending_approval"]
        run_id, approval_id = body["result"]["run_id"], approval["id"]
        assert client.post(f"/api/approvals/{approval_id}",
                           json={"decision": "approved", "actor": "reviewer"}).status_code == 200
        assert executions == [] and not (root / "approval-demo.txt").exists()

    with make_client(root, database) as client:
        with ThreadPoolExecutor(max_workers=2) as workers:
            responses = list(workers.map(
                lambda _: client.post(f"/api/runs/{run_id}/resume",
                                      json={"approval_id": approval_id}),
                range(2),
            ))
        statuses = sorted(response.status_code for response in responses)
        assert statuses == [200, 409]
        winner = next(response for response in responses if response.status_code == 200)
        assert winner.json()["run_status"] == "completed"
        assert winner.json()["result"]["success"] is True
        assert executions == [
            ("approval-demo.txt", "Offline approval demonstration.")]
        assert (root / "approval-demo.txt").read_text(encoding="utf-8") == (
            "Offline approval demonstration.")
        assert client.post(f"/api/runs/{run_id}/resume",
                           json={"approval_id": approval_id}).status_code == 409
        assert executions == [
            ("approval-demo.txt", "Offline approval demonstration.")]


def write_skill(root, name="review", body="MARKER-ORIGINAL-77: inspect every diff."):
    folder = root / ".harness" / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        "description: Review changed files\n"
        "---\n"
        f"{body}\n",
        encoding="utf-8",
    )


def test_resume_uses_original_messages_attachments_permission_profile_and_locked_context(
        tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    root = tmp_path / "root"
    root.mkdir()
    (root / "AGENTS.md").write_text("Rule V1: cite the source of every claim.",
                                    encoding="utf-8")
    write_skill(root)
    env = tmp_path / ".env"
    profiles = json.dumps([
        {"id": "p-locked", "label": "Locked model", "model": "locked-model",
         "provider": "openai-compatible"},
    ]).replace('"', '\\"')
    env.write_text(f'MODEL_PROFILES="{profiles}"\n', encoding="utf-8")
    database = tmp_path / "context.db"

    first_provider = FakeProvider([
        ModelResponse(tool_calls=[call("write_file", {
            "file_path": "out.txt", "content": "context body",
        }, "w-context")], finish_reason="tool_calls", tokens=3),
    ])
    second_provider = FakeProvider([
        ModelResponse(content="context resumed", tokens=2),
    ])
    providers = [first_provider, second_provider]
    with make_client(root, database, factory=lambda: providers.pop(0),
                     provider_env_file=env) as client:
        started = client.post("/api/runs", json={
            "prompt": "Use @review and write the file",
            "session_id": "context",
            "tools": ["write_file"],
            "permission": "read_only",
            "profile_id": "p-locked",
            "attachments": [{
                "name": "notes.txt", "media_type": "text/plain",
                "content": "ATTACHMENT-MARKER-9",
            }],
        })
        assert started.status_code == 200
        body = started.json()
        assert body["run_status"] == "waiting_approval"
        assert body["model"]["profile_id"] == "p-locked"
        assert body["model"]["model"] == "locked-model"
        assert body["permission"] == "read_only"
        assert body["attachments"][0]["name"] == "notes.txt"
        approval = body["pending_approval"]
        run_id, approval_id = body["result"]["run_id"], approval["id"]
        initial = first_provider.requests[0]["messages"]
        assert "Rule V1: cite the source of every claim." in initial[0]["content"]
        assert any("ATTACHMENT-MARKER-9" in (item.get("content") or "")
                   for item in initial)
        assert any("MARKER-ORIGINAL-77" in (item.get("content") or "")
                   for item in initial)

    # The locked project snapshot, model profile and attachment prompt must
    # survive later edits to AGENTS.md/skills/profiles.
    (root / "AGENTS.md").write_text("Rule V2: unrelated new rule.",
                                    encoding="utf-8")
    write_skill(root, body="MARKER-CHANGED-99: rewritten skill.")
    env.write_text(f'MODEL_PROFILES="{profiles.replace("locked-model", "changed-model")}"\n',
                   encoding="utf-8")
    with make_client(root, database, factory=lambda: providers.pop(0),
                     provider_env_file=env) as client:
        snapshot = client.get(f"/api/runs/{run_id}").json()
        assert snapshot["run"]["permission"] == "read_only"
        assert snapshot["run"]["model"]["profile_id"] == "p-locked"
        assert snapshot["run"]["model"]["model"] == "locked-model"
        assert snapshot["attachments"][0]["name"] == "notes.txt"
        decided = client.post(
            f"/api/sessions/context/approvals/{approval_id}",
            json={"decision": "approved", "actor": "reviewer"})
        assert decided.status_code == 200
        resumed = client.post("/api/sessions/context/resume",
                              json={"approval_id": approval_id})
        assert resumed.status_code == 200
        payload = resumed.json()
        assert payload["run_status"] == "completed"
        assert payload["result"]["success"] is True
        assert payload["result"]["response"] == "context resumed"
        assert payload["permission"] == "read_only"
        assert payload["model"]["profile_id"] == "p-locked"
        assert payload["model"]["model"] == "locked-model"
        assert payload["attachments"][0]["name"] == "notes.txt"
        assert executions == [("out.txt", "context body")]
        assert (root / "out.txt").read_text(encoding="utf-8") == "context body"
        request = second_provider.requests[0]["messages"]
        assert "Rule V1: cite the source of every claim." in request[0]["content"]
        assert "Rule V2" not in request[0]["content"]
        assert any("ATTACHMENT-MARKER-9" in (item.get("content") or "")
                   for item in request)
        assert any("MARKER-ORIGINAL-77" in (item.get("content") or "")
                   for item in request)
        assert all("MARKER-CHANGED-99" not in (item.get("content") or "")
                   for item in request)
        assistant = next(item for item in request
                         if item.get("role") == "assistant" and item.get("tool_calls"))
        tool = next(item for item in request if item.get("role") == "tool")
        assert assistant["tool_calls"][0]["id"] == tool["tool_call_id"] == "w-context"
        assert second_provider.requests[0]["tools"]


@pytest.mark.parametrize(("provider", "profile_id"), [
    ("openai-compatible", "default"), ("openai", "default"), ("openai", "p-native"),
])
def test_resume_rejects_unavailable_server_connection_without_dispatch(
        tmp_path, monkeypatch, provider, profile_id):
    import httpx
    from openai import OpenAI

    from app.web import run_recovery, runtime as web_runtime

    for name in ("PROVIDER", "MODEL", "BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    executions = tracked_writes(monkeypatch)
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "configured.db"
    env = tmp_path / ".env"
    locked_url = "https://locked.invalid/v1"
    changed_url = "https://changed.invalid/v1"

    def configure(provider, url, key, model):
        config = f"BASE_URL={url}\nOPENAI_API_KEY={key}\n"
        if profile_id == "default":
            config += f"PROVIDER={provider}\nMODEL={model}\n"
        else:
            profiles = json.dumps([{"id": profile_id, "label": "Native",
                                    "provider": provider, "model": model}])
            config += f"PROVIDER=deepseek\nMODEL=default-model\nMODEL_PROFILES='{profiles}'\n"
        env.write_text(config, encoding="utf-8")

    configure(provider, locked_url, "configured-key-123", "locked-model")
    requests_seen = []
    connections = []

    def build_client(config):
        connections.append(("openai", config["base_url"], config["api_key"], config["model"]))

        def handler(request):
            payload = json.loads(request.content)
            requests_seen.append(payload)
            messages = payload.get("messages") or []
            if any(item.get("role") == "tool" for item in messages):
                response = {
                    "choices": [{"finish_reason": "stop",
                                 "message": {"role": "assistant",
                                             "content": "configured resumed"}}],
                    "usage": {"total_tokens": 2},
                }
            else:
                response = {
                    "choices": [{"finish_reason": "tool_calls", "message": {
                        "role": "assistant", "content": None,
                        "tool_calls": [{
                            "id": "cw-1", "type": "function",
                            "function": {"name": "write_file",
                                         "arguments": json.dumps({
                                             "file_path": "locked.txt",
                                             "content": "locked body"})},
                        }],
                    }}],
                    "usage": {"total_tokens": 1},
                }
            return httpx.Response(200, json=response)

        client = OpenAI(
            api_key=config["api_key"], base_url=config["base_url"],
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        client._harness_model = config["model"]
        client._harness_api_key = config["api_key"]
        client._harness_base_url = config["base_url"]
        return client

    class ScriptedAdapter:
        provider_name = "openai"

        def __init__(self, model):
            self.model = model

        async def complete(self, request):
            requests_seen.append({"model": self.model, "messages": request.messages})
            if any(item["role"] == "tool" for item in request.messages):
                return ApiResponse(content="configured resumed", tokens=2)
            return ApiResponse(tool_calls=[api_call("write_file", {
                "file_path": "locked.txt", "content": "locked body",
            }, "cw-1")], finish_reason="tool_calls", tokens=1)

    def build_adapter(resolved):
        connections.append((resolved.adapter, resolved.base_url, resolved.api_key, resolved.model))
        return ScriptedAdapter(resolved.model)

    if provider == "openai":
        monkeypatch.setattr(web_runtime, "build_provider", build_adapter)
        monkeypatch.setattr(web_runtime, "client_from_config",
                            lambda _: pytest.fail("native profile used the legacy factory"))
    else:
        monkeypatch.setattr(web_runtime, "client_from_config", build_client)
        monkeypatch.setattr(web_runtime, "build_provider",
                            lambda _: pytest.fail("legacy profile used the native factory"))
    with make_client(root, database, offline=False, provider_env_file=env) as client:
        started = client.post("/api/runs", json={
            "prompt": "write locked", "session_id": "configured", "profile_id": profile_id,
            "tools": ["write_file"], "permission": "read_only",
        })
        assert started.status_code == 200
        body = started.json()
        assert body["run_status"] == "waiting_approval"
        approval = body["pending_approval"]
        run_id, approval_id = body["result"]["run_id"], approval["id"]
        assert client.post(f"/api/approvals/{approval_id}",
                           json={"decision": "approved"}).status_code == 200
        assert executions == [] and not (root / "locked.txt").exists()

    env.unlink()
    with TestClient(create_app(root, offline=False, provider_env_file=env,
                               database_path=database), base_url=BASE_URL) as client:
        snapshot = client.get(f"/api/runs/{run_id}").json()
        assert snapshot["run"]["resumable"] is True
        rejected = client.post(f"/api/runs/{run_id}/resume",
                               json={"approval_id": approval_id})
        assert rejected.status_code == 503
        assert rejected.json()["error"] == "provider_unavailable"
        assert executions == [] and not (root / "locked.txt").exists()
        approvals = client.get(
            "/api/sessions/configured/approvals").json()["approvals"]
        assert [(row["status"], row["decided_by"]) for row in approvals] == [
            ("approved", "web-user")]
        session = client.get("/api/sessions/configured").json()
        assert [(row["id"], row["status"]) for row in session["tool_calls"]] == [
            ("cw-1", "awaiting_approval")]
        assert session["session"]["status"] == "waiting_approval"
        assert session["session"]["resumable"] is True
        assert client.post("/api/sessions/configured/resume",
                           json={"approval_id": approval_id}).status_code == 503
        assert executions == []

    # No connection may be constructed and no claim may be taken, either for a
    # changed endpoint or for a different adapter on the original endpoint.
    for current_provider, current_url in [(provider, changed_url), ("deepseek", locked_url)]:
        configure(current_provider, current_url, "unmatched-key", "changed-model")
        with make_client(root, database, offline=False, provider_env_file=env) as client:
            rejected = client.post(f"/api/runs/{run_id}/resume", json={"approval_id": approval_id})
            assert rejected.status_code == 503
            assert rejected.json()["error"] == "provider_unavailable"
            session = client.get("/api/sessions/configured").json()
            assert [(row["id"], row["status"]) for row in session["tool_calls"]] == [
                ("cw-1", "awaiting_approval")]
            assert executions == [] and not (root / "locked.txt").exists()
        assert connections == [("openai", locked_url, "configured-key-123", "locked-model")]
        assert len(requests_seen) == 1

    # Another rotation after snapshot resolution must not influence this resume.
    configure(provider, locked_url + "/", "new-key-456", "changed-model")
    original_config = run_recovery.effective_config
    reads = []

    def resolve_then_rotate(*args, **kwargs):
        config = original_config(*args, **kwargs)
        reads.append(True)
        configure(provider, changed_url, "rogue-key", "changed-model")
        return config

    monkeypatch.setattr(run_recovery, "effective_config", resolve_then_rotate)
    with make_client(root, database, offline=False, provider_env_file=env) as client:
        retried = client.post(f"/api/runs/{run_id}/resume",
                              json={"approval_id": approval_id})
        assert retried.status_code == 200, retried.text
        payload = retried.json()
        assert payload["run_status"] == "completed"
        assert payload["result"]["success"] is True
        assert payload["result"]["response"] == "configured resumed"
        assert payload["model"]["profile_id"] == profile_id
        assert payload["model"]["model"] == "locked-model"
        assert executions == [("locked.txt", "locked body")]
        assert (root / "locked.txt").read_text(encoding="utf-8") == "locked body"
        assert client.post(f"/api/runs/{run_id}/resume",
                           json={"approval_id": approval_id}).status_code == 409
        assert executions == [("locked.txt", "locked body")]
    assert reads == [True]
    assert connections == [
        ("openai", locked_url, "configured-key-123", "locked-model"),
        ("openai", locked_url, "new-key-456", "locked-model"),
    ]
    assert len(requests_seen) == 2
    assert requests_seen[-1]["model"] == "locked-model"
    with sqlite3.connect(database) as db:
        row = db.execute("SELECT profile_json FROM web_turn_resume WHERE turn_id = ?",
                         (run_id,)).fetchone()
        assert json.loads(row[0])["base_url"] == locked_url
        assert not any(key in row[0] for key in ("configured-key-123", "new-key-456", "rogue-key"))


def test_unknown_dispatched_write_stays_blocked_and_never_auto_dispatches(
        tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "unknown.db"

    async def prepare():
        store = SqliteStore(database, workspace=root)
        sid = (await store.create_session(title="unknown")).id
        await store.start_turn(sid, "dispatch a write and crash")
        await store.record_assistant_turn(sid, ApiResponse(tool_calls=[
            api_call("write_file", {"file_path": "unknown.txt", "content": "side effect"},
                     "write-unknown")]))
        call = (await store.list_tool_calls(sid))[0]
        assert await store.claim_tool_call(
            call.id, from_status=ToolCallStatus.PENDING,
            to_status=ToolCallStatus.DISPATCHED)
        turn = (await store.list_turns(sid))[0]
        return sid, turn.id

    session_id, turn_id = asyncio.run(prepare())
    with make_client(root, database) as client:
        detail = client.get(f"/api/sessions/{session_id}").json()
        assert detail["session"]["status"] == "failed"
        assert detail["session"]["resumable"] is False
        assert [(row["id"], row["status"]) for row in detail["tool_calls"]] == [
            ("write-unknown", "unknown")]
        assert client.post(f"/api/runs/{turn_id}/resume", json={}).status_code == 409
        assert client.post(f"/api/sessions/{session_id}/resume", json={}).status_code == 409
        assert client.post("/api/runs", json={
            "prompt": "do not replay", "session_id": session_id}).status_code == 409
        kinds = [row["kind"] for row in detail["events"]]
        assert kinds.count("tool_unknown") == 1 and "tool_completed" not in kinds
        assert executions == [] and not (root / "unknown.txt").exists()

    # Repeated starts and repeated resume attempts stay blocked and idempotent.
    with make_client(root, database) as client:
        detail = client.get(f"/api/sessions/{session_id}").json()
        assert detail["session"]["status"] == "failed"
        assert [(row["id"], row["status"]) for row in detail["tool_calls"]] == [
            ("write-unknown", "unknown")]
        kinds = [row["kind"] for row in detail["events"]]
        assert kinds.count("tool_unknown") == 1
        assert client.post(f"/api/runs/{turn_id}/resume", json={}).status_code == 409
        assert client.post(f"/api/sessions/{session_id}/resume", json={}).status_code == 409
        assert executions == [] and not (root / "unknown.txt").exists()


def test_legacy_history_without_resume_tables_stays_readable(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    database = tmp_path / "legacy.db"

    async def prepare():
        store = SqliteStore(database, workspace=root)
        sid = (await store.create_session(title="legacy")).id
        await store.start_turn(sid, "old prompt")
        await store.record_assistant_turn(sid, ApiResponse(content="old answer", tokens=2))
        turn = (await store.list_turns(sid))[0]
        return sid, turn.id

    session_id, turn_id = asyncio.run(prepare())
    with sqlite3.connect(database) as db:
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "web_turn_resume" not in tables and "web_tool_payloads" not in tables
    with make_client(root, database) as client:
        sessions = client.get("/api/sessions").json()["sessions"]
        assert [(row["id"], row["status"], row["resumable"]) for row in sessions] == [
            (session_id, "completed", False)]
        detail = client.get(f"/api/sessions/{session_id}").json()
        assert [message["role"] for message in detail["messages"]] == [
            "user", "assistant"]
        assert detail["session"]["status"] == "completed"
        assert detail["runs"][0]["run_id"] == turn_id
        assert client.get(f"/api/runs/{turn_id}").json()["result"]["success"] is True
        assert client.post(f"/api/runs/{turn_id}/resume", json={}).status_code == 409
        assert client.post(f"/api/sessions/{session_id}/resume", json={}).status_code == 409


def test_store_written_pending_approval_and_pending_call_resume_after_restart(
        tmp_path, monkeypatch):
    executions = tracked_writes(monkeypatch)
    root = tmp_path / "root"
    root.mkdir()

    # An old/store-written waiting approval row kept the bare call id and raw
    # arguments (no Web resume metadata table yet).
    waiting_db = tmp_path / "waiting.db"

    async def prepare_waiting():
        store = SqliteStore(waiting_db, workspace=root)
        sid = (await store.create_session(title="waiting")).id
        await store.start_turn(sid, "write waiting")
        await store.record_assistant_turn(sid, ApiResponse(tool_calls=[
            api_call("write_file", {"file_path": "waiting.txt", "content": "waiting body"},
                     "write-waiting")]))
        turn = (await store.list_turns(sid))[0]
        call = (await store.list_tool_calls(sid))[0]
        approval = await store.record_approval_request(
            sid, call.id, call.tool_name, call.arguments, "write_file: waiting.txt")
        return sid, turn.id, approval.id

    session_id, turn_id, approval_id = asyncio.run(prepare_waiting())
    with make_client(root, waiting_db) as client:
        assert [row["id"] for row in client.get(
            f"/api/sessions/{session_id}/approvals?pending=1").json()["approvals"]] == [
                approval_id]
        assert client.post(f"/api/approvals/{approval_id}",
                           json={"decision": "approved"}).status_code == 200
        resumed = client.post(f"/api/runs/{turn_id}/resume",
                              json={"approval_id": approval_id})
        assert resumed.status_code == 200, resumed.text
        payload = resumed.json()
        assert payload["run_status"] == "completed"
        assert payload["result"]["success"] is True
        assert executions == [("waiting.txt", "waiting body")]
        assert (root / "waiting.txt").read_text(encoding="utf-8") == "waiting body"
        assert client.post(f"/api/runs/{turn_id}/resume",
                           json={"approval_id": approval_id}).status_code == 409
        assert executions == [("waiting.txt", "waiting body")]

    # A call that was persisted but provably never dispatched (still pending,
    # no approval requested yet) resumes by queueing approval first, then
    # executes once after the human decision.
    pending_db = tmp_path / "pending.db"

    async def prepare_pending():
        store = SqliteStore(pending_db, workspace=root)
        sid = (await store.create_session(title="pending")).id
        await store.start_turn(sid, "write pending")
        await store.record_assistant_turn(sid, ApiResponse(tool_calls=[
            api_call("write_file", {"file_path": "pending.txt", "content": "pending body"},
                     "write-pending")]))
        turn = (await store.list_turns(sid))[0]
        return sid, turn.id

    pending_session, pending_turn = asyncio.run(prepare_pending())
    executions.clear()
    with make_client(root, pending_db) as client:
        reopened = client.post(f"/api/runs/{pending_turn}/resume", json={})
        assert reopened.status_code == 200, reopened.text
        body = reopened.json()
        assert body["run_status"] == "waiting_approval"
        approval = body["pending_approval"]
        assert approval["status"] == "pending"
        assert executions == [] and not (root / "pending.txt").exists()
        assert client.post(f"/api/approvals/{approval['id']}",
                           json={"decision": "approved"}).status_code == 200
        resumed = client.post(f"/api/sessions/{pending_session}/resume",
                              json={"approval_id": approval["id"]})
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["run_status"] == "completed"
        assert resumed.json()["result"]["success"] is True
        assert executions == [("pending.txt", "pending body")]
        assert (root / "pending.txt").read_text(encoding="utf-8") == "pending body"
        assert client.post(f"/api/sessions/{pending_session}/resume",
                           json={"approval_id": approval["id"]}).status_code == 409
        assert executions == [("pending.txt", "pending body")]

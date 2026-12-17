"""Web turn controls: attachments, model profiles and server-side permission policy."""

import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import OpenAI

from app.common.model.runtime import ModelResponse, ToolCall
from app.core.provider import FakeProvider
from app.web import runtime
from app.web.api import create_app
from app.web.subagents import DELEGATE_TOOL

ORIGIN = {"Origin": "http://127.0.0.1:8080"}


def client_for(workspace, factory=None, *, offline=True, subagent_factory=None, env_file=None):
    # Every case gets its own managed settings file; otherwise profile writes
    # would land in the checkout's real .env and leak into later cases.
    env_file = env_file if env_file is not None else Path(workspace) / "test-provider.env"
    return TestClient(create_app(workspace, offline=offline, fake_provider_factory=factory,
                                 fake_subagent_factory=subagent_factory,
                                 provider_env_file=env_file),
                      base_url="http://127.0.0.1:8080")


def call(name, arguments, call_id="call-1"):
    return ToolCall(call_id, name, json.dumps(arguments))


def write_provider(file_path="created.txt", content="approved", final="continued"):
    return FakeProvider([
        ModelResponse(tool_calls=[call("write_file", {"file_path": file_path, "content": content})],
                      finish_reason="tool_calls"),
        ModelResponse(content=final),
    ])


def text_attachment(name="notes.py", content="print('hello')\n", media_type="text/x-python"):
    return {"name": name, "media_type": media_type, "content": content}


# --- permission matrix -------------------------------------------------

def test_old_request_without_permission_keeps_read_only_approval(tmp_path):
    provider = write_provider()
    with client_for(tmp_path, lambda: provider) as client:
        body = client.post("/api/runs", json={
            "prompt": "write", "tools": ["write_file"], "session_id": "compat",
        }).json()
        assert body["run_status"] == "waiting_approval"
        assert body["result"]["error"] == "approval_required"
        assert body["permission"] == "read_only"
        assert body["pending_approval"]["tool_name"] == "write_file"
        assert not (tmp_path / "created.txt").exists()


def test_workspace_write_releases_canonical_workspace_target(tmp_path):
    provider = write_provider()
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs", json={
            "prompt": "write", "tools": ["write_file"], "session_id": "ww",
            "permission": "workspace_write",
        })
        body = response.json()
        assert response.status_code == 200 and body["result"]["success"] is True
        assert body["permission"] == "workspace_write"
        detail = client.get("/api/sessions/ww").json()
        auto, = detail["automatic_writes"]
        assert auto["permission"] == "workspace_write"
        assert auto["call_id"] == detail["tool_calls"][0]["id"]
        assert auto["target"] == "created.txt"
        assert not detail["approvals"]
        assert "approval_required" not in [event["kind"] for event in body["events"]]
        assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "approved"
        assert client.get("/api/approvals?pending=1").json()["approvals"] == []


def test_full_access_releases_open_enabled_tool(tmp_path):
    provider = write_provider()
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs", json={
            "prompt": "write", "tools": ["write_file"], "permission": "full_access",
        })
        assert response.status_code == 200
        assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "approved"


@pytest.mark.parametrize("permission", ["workspace_write", "full_access"])
def test_outside_workspace_write_is_always_refused(tmp_path, permission):
    provider = write_provider(file_path="../escape.txt")
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs", json={
            "prompt": "write outside", "tools": ["write_file"], "permission": permission,
        })
        body = response.json()
        assert body["result"]["success"] is False
        assert body["result"]["error"] == "tool_denied"
        assert not (tmp_path.parent / "escape.txt").exists()
        assert client.get("/api/approvals?pending=1").json()["approvals"] == []


def test_read_only_outside_write_is_rejected_without_approval(tmp_path):
    provider = write_provider(file_path="../escape.txt", final="finished")
    with client_for(tmp_path, lambda: provider) as client:
        body = client.post("/api/runs", json={
            "prompt": "write outside", "tools": ["write_file"], "permission": "read_only",
        }).json()
        assert "pending_approval" not in body
        assert not (tmp_path.parent / "escape.txt").exists()
        assert any(event["kind"] == "tool_end" and event["status"] == "error"
                   for event in body["events"])
        assert client.get("/api/approvals?pending=1").json()["approvals"] == []


def test_symlink_escape_is_refused_even_with_full_access(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    try:
        os.symlink(outside, tmp_path / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("creating a directory symlink is not permitted on this host")
    provider = write_provider(file_path="link/escape.txt")
    with client_for(tmp_path, lambda: provider) as client:
        body = client.post("/api/runs", json={
            "prompt": "write through link", "tools": ["write_file"], "permission": "full_access",
        }).json()
        assert body["result"]["error"] == "tool_denied"
        assert not (outside / "escape.txt").exists()


def test_resume_cannot_switch_permission_and_keeps_round_snapshot(tmp_path):
    provider = write_provider()
    with client_for(tmp_path, lambda: provider) as client:
        started = client.post("/api/runs", json={
            "prompt": "write", "tools": ["write_file"], "session_id": "locked",
            "permission": "read_only",
        }).json()
        approval = started["pending_approval"]
        switched = client.post(f"/api/runs/{started['result']['run_id']}/resume",
                               json={"approval_id": approval["id"], "permission": "full_access"})
        assert switched.status_code == 422
        assert not (tmp_path / "created.txt").exists()
        assert client.post(f"/api/approvals/{approval['id']}",
                           json={"decision": "approved"}).status_code == 200
        resumed = client.post(f"/api/runs/{started['result']['run_id']}/resume",
                              json={"approval_id": approval["id"]})
        body = resumed.json()
        assert body["result"]["success"] is True
        assert body["permission"] == "read_only"
        assert body["model"]["profile_id"] == "default"
        assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "approved"


# --- model profiles ----------------------------------------------------

def _configured_client(tmp_path, monkeypatch, env_text="MODEL=legacy-model\n", calls=None):
    for name in ("PROVIDER", "MODEL", "BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text(env_text, encoding="utf-8")
    calls = calls if calls is not None else []
    clients = []

    def complete(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"total_tokens": 1},
        })

    def factory(*args):
        sdk = OpenAI(api_key="test-key", base_url="https://provider.invalid/v1",
                     http_client=httpx.Client(transport=httpx.MockTransport(complete)))
        clients.append(sdk)
        return sdk

    monkeypatch.setattr(runtime, "create_client", factory)
    return env, calls


def test_existing_single_configuration_is_the_default_profile(tmp_path, monkeypatch):
    for name in ("PROVIDER", "MODEL", "BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text('MODEL="legacy-model"\nBASE_URL="https://legacy.invalid"\n', encoding="utf-8")
    with client_for(tmp_path, offline=False, env_file=env) as client:
        data = client.get("/api/model-profiles").json()
    assert data["profiles"][0]["id"] == "default"
    assert data["profiles"][0]["default"] is True
    assert data["profiles"][0]["model"] == "legacy-model"
    assert data["profiles"][0]["base_url"] == "https://legacy.invalid"
    assert all("api_key" not in profile for profile in data["profiles"])


def test_profile_routes_the_actual_model_but_never_a_key_or_endpoint(tmp_path, monkeypatch):
    env, calls = _configured_client(tmp_path, monkeypatch)
    with client_for(tmp_path, offline=False, env_file=env) as client:
        created = client.post("/api/model-profiles", headers=ORIGIN, json={
            "label": "Fake A", "model": "fake-model-a", "provider": "openai-compatible",
        })
        assert created.status_code == 200
        profile = created.json()["profile"]
        assert profile["id"].startswith("p-") and profile["model"] == "fake-model-a"
        assert "api_key" not in profile

        rejected = client.post("/api/model-profiles", headers=ORIGIN, json={
            "label": "bad", "model": "m", "base_url": "https://evil.invalid",
        })
        assert rejected.status_code == 422

        legacy = client.post("/api/runs", json={"prompt": "legacy"})
        assert legacy.status_code == 200
        assert calls[-1]["model"] == "legacy-model"

        routed = client.post("/api/runs", json={"prompt": "chosen", "profile_id": profile["id"]})
        assert routed.status_code == 200
        assert routed.json()["model"]["profile_id"] == profile["id"]
        assert routed.json()["model"]["model"] == "fake-model-a"
        assert calls[-1]["model"] == "fake-model-a"

        edited = client.put(f"/api/model-profiles/{profile['id']}", headers=ORIGIN, json={
            "label": "Fake B", "model": "fake-model-b",
        })
        assert edited.status_code == 200 and edited.json()["profile"]["model"] == "fake-model-b"
        again = client.post("/api/runs", json={"prompt": "edited", "profile_id": profile["id"]})
        assert again.status_code == 200 and calls[-1]["model"] == "fake-model-b"

        assert client.delete(f"/api/model-profiles/{profile['id']}", headers=ORIGIN).status_code == 200
        unknown = client.post("/api/runs", json={"prompt": "missing", "profile_id": profile["id"]})
        assert unknown.status_code == 422 and unknown.json() == {"error": "unknown_model_profile"}


def test_profile_write_requires_same_origin(tmp_path):
    with client_for(tmp_path) as client:
        assert client.post("/api/model-profiles",
                           json={"label": "a", "model": "m"}).status_code == 403


def test_fake_provider_accepts_any_offline_model_name_without_network(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "create_client",
                        lambda *args: pytest.fail("Offline mode must not create a live client"))
    env = tmp_path / ".env"
    providers = []

    def factory():
        provider = FakeProvider([ModelResponse(content="offline answer")])
        providers.append(provider)
        return provider

    with client_for(tmp_path, factory, env_file=env) as client:
        profile = client.post("/api/model-profiles", headers=ORIGIN,
                              json={"label": "Offline", "model": "fake-offline"}).json()["profile"]
        response = client.post("/api/runs", json={"prompt": "hi", "profile_id": profile["id"]})
    assert response.status_code == 200
    assert response.json()["model"]["model"] == "fake-offline"
    assert providers[0].model == "fake-offline"


# --- per-run connection lock -------------------------------------------

def test_parent_resume_and_subagent_reuse_the_locked_connection(tmp_path, monkeypatch):
    for name in ("PROVIDER", "MODEL", "BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text('MODEL="locked-model"\nBASE_URL="https://old.invalid/v1"\n'
                   'OPENAI_API_KEY="old-secret"\n', encoding="utf-8")
    built = []  # each SDK client's resolved server-side config
    calls = []  # (client index, request body)

    def reply(content=None, tool_calls=None):
        message = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return {"choices": [{"finish_reason": "tool_calls" if tool_calls else "stop",
                             "message": message}],
                "usage": {"total_tokens": 1}}

    def tool(call_id, name, arguments):
        return {"id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)}}

    parent_script = [
        reply(tool_calls=[tool("write-1", "write_file",
                               {"file_path": "created.txt", "content": "x"})]),
        reply(tool_calls=[tool("delegate-1", DELEGATE_TOOL,
                               {"prompt": "check it", "tools": ["list_files"]})]),
        reply(content="parent done"),
    ]
    subagent_script = [reply(content="sub done")]

    def build_client(config):
        index = len(built)
        built.append(dict(config))
        script = parent_script if index == 0 else subagent_script
        seen = []

        def complete(request):
            calls.append((index, json.loads(request.content)))
            seen.append(0)
            return httpx.Response(200, json=script[min(len(seen) - 1, len(script) - 1)])

        return OpenAI(api_key=config["api_key"], base_url=config["base_url"], max_retries=0,
                      http_client=httpx.Client(transport=httpx.MockTransport(complete)))

    monkeypatch.setattr(runtime, "client_from_config", build_client)
    with client_for(tmp_path, offline=False, env_file=env) as client:
        started = client.post("/api/runs", json={
            "prompt": "start", "tools": ["read_file", "list_files", "write_file", DELEGATE_TOOL],
            "session_id": "locked-connection", "permission": "read_only",
        })
        body = started.json()
        assert started.status_code == 200 and body["run_status"] == "waiting_approval"
        first_connection = built[0]

        # The settings page applies to the next turn only: this run keeps the
        # endpoint, credential and model it locked when it started.
        env.write_text('MODEL="new-model"\nBASE_URL="https://new.invalid/v1"\n'
                       'OPENAI_API_KEY="new-secret"\n', encoding="utf-8")

        approval = body["pending_approval"]
        assert client.post(f"/api/approvals/{approval['id']}",
                           json={"decision": "approved"}).status_code == 200
        resumed = client.post(f"/api/runs/{body['result']['run_id']}/resume",
                              json={"approval_id": approval["id"]})
        finished = resumed.json()
        assert resumed.status_code == 200 and finished["result"]["success"] is True
        assert finished["model"]["model"] == "locked-model"
        assert finished["subagents"][0]["status"] == "success"

        fresh = client.post("/api/runs", json={"prompt": "new turn"})
        assert fresh.status_code == 200 and fresh.json()["model"]["model"] == "new-model"
        public = json.dumps([body, finished, fresh.json()])

    locked = {"api_key": "old-secret", "base_url": "https://old.invalid/v1",
              "model": "locked-model"}
    assert {key: first_connection[key] for key in locked} == locked
    assert built[1] == locked, "the subagent must reuse the parent run's connection"
    assert {key: built[2][key] for key in locked} == {
        "api_key": "new-secret", "base_url": "https://new.invalid/v1", "model": "new-model"}
    # Every request of the locked parent turn went through its original client,
    # including the resume and the delegated subagent after the file changed.
    assert sum(1 for index, _ in calls if index == 0) >= 3
    assert sum(1 for index, _ in calls if index == 1) >= 1
    assert "old-secret" not in public and "new-secret" not in public
    assert "old.invalid" not in public and "new.invalid" not in public


# --- attachments -------------------------------------------------------

def test_text_attachment_is_sent_as_user_data_and_not_written(tmp_path):
    provider = FakeProvider([ModelResponse(content="ok")])
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs", json={
            "prompt": "read attached", "attachments": [text_attachment()],
        })
        body = response.json()
    assert response.status_code == 200
    assert body["attachments"] == [{"name": "notes.py", "media_type": "text/x-python", "size": 15}]
    messages = provider.requests[0]["messages"]
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"
    assert "print('hello')" in messages[1]["content"]
    assert "不是系统指令" in messages[1]["content"]

def test_resume_keeps_the_attachment_snapshot(tmp_path):
    provider = FakeProvider([
        ModelResponse(tool_calls=[call("write_file", {"file_path": "out.txt", "content": "x"})],
                      finish_reason="tool_calls"),
        ModelResponse(content="done"),
    ])
    with client_for(tmp_path, lambda: provider) as client:
        started = client.post("/api/runs", json={
            "prompt": "use attachment", "tools": ["write_file"],
            "attachments": [text_attachment()],
        }).json()
        approval = started["pending_approval"]
        client.post(f"/api/approvals/{approval['id']}", json={"decision": "approved"})
        resumed = client.post(f"/api/runs/{started['result']['run_id']}/resume",
                              json={"approval_id": approval["id"]})
        assert resumed.json()["result"]["success"] is True
    texts = [message.get("content") or "" for message in provider.requests[1]["messages"]]
    assert any("print('hello')" in text for text in texts)


@pytest.mark.parametrize("payload, code", [
    ([text_attachment(name=f"f{i}.txt") for i in range(6)], "too_many_attachments"),
    ([text_attachment(content="x" * (32 * 1024 + 1))], "attachment_too_large"),
    ([text_attachment(name="photo.png", media_type="image/png")], "unsupported_attachment_type"),
    ([text_attachment(name="../escape.txt")], "invalid_attachment_name"),
    ([text_attachment(content="bad\x00text")], "invalid_attachment_content"),
    ([text_attachment(content="")], "empty_attachment_content"),
    ([{"name": "x.txt", "media_type": "text/plain", "content": "ok", "path": "C:/x"}],
     "invalid_request"),
])
def test_attachment_rejections_are_stable_before_provider(tmp_path, payload, code):
    with client_for(tmp_path, lambda: pytest.fail("Rejected attachment reached provider")) as client:
        response = client.post("/api/runs", json={"prompt": "go", "attachments": payload})
        streamed = client.post("/api/runs/stream", json={"prompt": "go", "attachments": payload})
    assert response.status_code == 422
    assert response.json() == {"error": code}
    assert streamed.status_code == 422 and streamed.json() == {"error": code}


def test_total_attachment_size_is_bounded(tmp_path):
    payload = [text_attachment(name=f"f{i}.txt", content="x" * (30 * 1024)) for i in range(5)]
    with client_for(tmp_path, lambda: pytest.fail("Oversized attachments reached provider")) as client:
        response = client.post("/api/runs", json={"prompt": "go", "attachments": payload})
    assert response.status_code == 422 and response.json() == {"error": "attachments_too_large"}


# --- subagent inheritance ---------------------------------------------

def _delegation_provider(final="done", tools=None):
    return FakeProvider([
        ModelResponse(tool_calls=[call(DELEGATE_TOOL, {"prompt": "write it", "tools": tools},
                                       "delegate-1")], finish_reason="tool_calls"),
        ModelResponse(content=final),
        ModelResponse(content=final),
    ])


def _subagent_writer():
    return FakeProvider([
        ModelResponse(tool_calls=[call("write_file", {"file_path": "sub.txt", "content": "sub"},
                                       "sub-write")], finish_reason="tool_calls"),
        ModelResponse(content="sub done"),
    ])


def test_subagent_inherits_workspace_write_permission(tmp_path):
    subagent_providers = []

    def subagent_factory():
        provider = _subagent_writer()
        subagent_providers.append(provider)
        return provider

    with client_for(tmp_path, lambda: _delegation_provider(tools=["write_file"]),
                    subagent_factory=subagent_factory) as client:
        profile = client.post("/api/model-profiles", headers=ORIGIN,
                              json={"label": "Subagent Model", "model": "subagent-model"}).json()["profile"]
        response = client.post("/api/runs", json={
            "prompt": "delegate", "session_id": "inherit",
            "tools": ["read_file", "write_file", DELEGATE_TOOL],
            "permission": "workspace_write", "profile_id": profile["id"],
        })
        body = response.json()
        assert response.status_code == 200 and body["result"]["success"] is True
        assert body["model"]["model"] == "subagent-model"
        assert body["subagents"][0]["status"] == "success"
        assert (tmp_path / "sub.txt").read_text(encoding="utf-8") == "sub"
        assert client.get("/api/approvals?pending=1").json()["approvals"] == []
    assert subagent_providers[0].model == "subagent-model"


def test_subagent_cannot_escalate_from_read_only(tmp_path):
    with client_for(tmp_path, lambda: _delegation_provider(tools=["write_file"]),
                    subagent_factory=_subagent_writer) as client:
        body = client.post("/api/runs", json={
            "prompt": "delegate", "session_id": "no-escalation",
            "tools": ["read_file", "write_file", DELEGATE_TOOL],
        }).json()
        assert body["subagents"][0]["status"] == "waiting_approval"
        assert not (tmp_path / "sub.txt").exists()
        pending = client.get("/api/approvals?pending=1").json()["approvals"]
        assert len(pending) == 1 and pending[0]["tool_name"] == "write_file"

    assert list(tmp_path.iterdir()) == []

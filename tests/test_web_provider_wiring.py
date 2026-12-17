"""Web wiring for the independent provider adapters.

The Web turn engine is synchronous; the adapter package is asynchronous.  These
tests prove the projection in both directions without opening a socket: the
factory routing for all three adapters, legacy ``.env``/FakeProvider
compatibility, the per-run connection lock shared by approval resume and
subagents, and public responses that never carry credentials.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.common.api.llm_provider import (
    ModelResponse as AdapterModelResponse,
    ModelToolCall,
)
from app.common.model.runtime import ModelResponse
from app.core.provider import FakeProvider, OpenAIProvider
from app.core.provider_adapters import (
    ClaudeProvider,
    DeepSeekProvider,
    OpenAIChatProvider,
    build_provider as real_build_provider,
)
from app.core.provider_adapters.factory import ADAPTERS
from app.web import runtime
from app.web.api import create_app
from app.web.provider_settings import read_profiles, read_settings, resolve_profile
from app.web.subagents import DELEGATE_TOOL


class ScriptedAdapter:
    """Minimal async adapter used to exercise the sync projection."""

    def __init__(self, responses, *, provider_name, model, fallback=None):
        self._responses = list(responses)
        self._fallback = fallback
        self.requests = []
        self.provider_name = provider_name
        self.model = model

    async def complete(self, request):
        self.requests.append(request)
        if self._responses:
            return self._responses.pop(0)
        if self._fallback is not None:
            return self._fallback
        raise AssertionError("adapter script exhausted")


def _env(tmp_path: Path, *, provider=None, model, base_url, key) -> Path:
    lines = []
    if provider is not None:
        lines.append(f"PROVIDER={provider}")
    lines.extend([f"MODEL={model}", f"BASE_URL={base_url}", f"OPENAI_API_KEY={key}"])
    path = tmp_path / ".env"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _runtime(tmp_path: Path, env: Path, **kwargs) -> runtime.Runtime:
    return runtime.Runtime(tmp_path, provider_env_file=env,
                           database_path=tmp_path / "state.db", **kwargs)


@pytest.mark.parametrize(("provider", "adapter", "model", "provider_type"), [
    ("openai", "openai", "gpt-wired", OpenAIChatProvider),
    ("deepseek", "deepseek", "deepseek-wired", DeepSeekProvider),
    ("claude", "claude", "claude-wired", ClaudeProvider),
])
def test_each_adapter_route_builds_its_own_provider(
    tmp_path, monkeypatch, provider, adapter, model, provider_type
):
    env = _env(tmp_path, provider=provider, model=model,
               base_url="https://wired.invalid/v1", key="secret-wired")
    captured = []

    def fake_build(resolved, *, client_factory=None):
        captured.append(resolved)
        # The real factory chooses the adapter class without constructing a
        # vendor SDK or opening a connection.
        return real_build_provider(resolved, client_factory=lambda _adapter, _resolved: object())

    monkeypatch.setattr(runtime, "build_provider", fake_build)
    rt = _runtime(tmp_path, env)
    tools = rt.tools_for(["read_file"])
    profile = rt.profile_for(None)
    built, private_values, client, connection = rt._build_provider(tools, profile)

    assert profile["provider"] == provider
    assert profile["adapter"] == adapter
    assert captured[0].adapter == adapter
    assert captured[0].model == model
    assert captured[0].api_key == "secret-wired"
    assert captured[0].base_url == "https://wired.invalid/v1"
    assert type(built._provider) is provider_type
    assert built.adapter == adapter
    assert built.model == model
    assert connection.model == model
    assert connection.base_url == "https://wired.invalid/v1"
    assert "secret-wired" in private_values


def test_legacy_profile_keeps_the_legacy_client_and_fake_provider(
    tmp_path, monkeypatch
):
    env = _env(tmp_path, model="legacy-model", base_url="https://legacy.invalid/v1",
               key="legacy-secret")

    class LegacyClient:
        _harness_model = "legacy-model"
        _harness_base_url = "https://legacy.invalid/v1"
        _harness_api_key = "legacy-secret"

        def close(self):
            self.closed = True

    created = LegacyClient()
    monkeypatch.setattr(runtime, "create_client", lambda *args: created)
    monkeypatch.setattr(runtime, "build_provider",
                        lambda *args, **kwargs: pytest.fail("legacy profile used an adapter"))
    rt = _runtime(tmp_path, env)
    profile = rt.profile_for(None)
    assert profile["provider"] == "openai-compatible"
    assert profile["adapter"] == "openai"
    assert profile["legacy"] is True

    provider, private_values, client, connection = rt._build_provider(
        rt.tools_for(["read_file"]), profile)
    assert isinstance(provider, OpenAIProvider)
    assert provider.client is created
    assert client is created
    assert connection.model == "legacy-model"
    assert private_values == ("legacy-secret", "https://legacy.invalid/v1")

    scripted = FakeProvider([ModelResponse(content="offline")])
    offline = _runtime(tmp_path, env, offline=True,
                       fake_provider_factory=lambda *_args: scripted)
    built, values, client, connection = offline._build_provider(
        offline.tools_for(["read_file"]), offline.profile_for(None))
    assert built is scripted and built.model == "legacy-model"
    assert (values, client, connection) == ((), None, None)


def _adapter_reply(content=None, calls=()):
    return AdapterModelResponse(
        content=content,
        tool_calls=[ModelToolCall(call_id, name, json.dumps(arguments))
                    for call_id, name, arguments in calls],
        finish_reason="tool_calls" if calls else "stop",
        tokens=1,
    )


def test_approval_resume_and_subagent_reuse_the_locked_adapter_connection(
    tmp_path, monkeypatch
):
    for name in ("PROVIDER", "MODEL", "BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    env = _env(tmp_path, provider="deepseek", model="locked-model",
               base_url="https://old.invalid/v1", key="old-secret")

    parent_script = [
        _adapter_reply(calls=[("write-1", "write_file",
                                {"file_path": "created.txt", "content": "x"})]),
        _adapter_reply(calls=[("delegate-1", DELEGATE_TOOL,
                                {"prompt": "check it", "tools": ["list_files"]})]),
        _adapter_reply(content="parent done"),
        # The background subagent may finish before the parent's answer is
        # accepted; the engine then spends one more iteration merging it.
        _adapter_reply(content="parent done after merge"),
    ]
    subagent_script = [_adapter_reply(content="sub done")]
    built = []

    def fake_build(resolved, *, client_factory=None):
        index = len(built)
        script = parent_script if index == 0 else subagent_script
        # The subagent can finish at any point around the parent's final call;
        # a merge iteration may ask the parent once more.
        fallback = _adapter_reply(content="parent done final") if index == 0 else None
        instance = ScriptedAdapter(script, provider_name=resolved.adapter,
                                   model=resolved.model or "", fallback=fallback)
        built.append((resolved, instance))
        return instance

    monkeypatch.setattr(runtime, "build_provider", fake_build)
    app = create_app(tmp_path, offline=False, provider_env_file=env,
                     database_path=tmp_path / "state.db")
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        started = client.post("/api/runs", json={
            "prompt": "start",
            "tools": ["read_file", "list_files", "write_file", DELEGATE_TOOL],
            "session_id": "locked-adapter", "permission": "read_only",
        })
        body = started.json()
        assert started.status_code == 200 and body["run_status"] == "waiting_approval"
        assert body["model"]["model"] == "locked-model"

        # Editing the managed settings must only affect the next turn.
        env.write_text('PROVIDER="deepseek"\nMODEL="new-model"\n'
                       'BASE_URL="https://new.invalid/v1"\n'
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
        fresh_body = fresh.json()
        assert fresh.status_code == 200 and fresh_body["model"]["model"] == "new-model"
        public = json.dumps([body, finished, fresh_body])

    assert len(built) == 3
    parent, parent_adapter = built[0]
    subagent, subagent_adapter = built[1]
    fresh, _ = built[2]
    assert (parent.adapter, parent.model, parent.base_url, parent.api_key) == (
        "deepseek", "locked-model", "https://old.invalid/v1", "old-secret")
    assert (subagent.adapter, subagent.model, subagent.base_url, subagent.api_key) == (
        "deepseek", "locked-model", "https://old.invalid/v1", "old-secret")
    assert subagent_adapter is not parent_adapter
    assert (fresh.adapter, fresh.model, fresh.base_url, fresh.api_key) == (
        "deepseek", "new-model", "https://new.invalid/v1", "new-secret")
    assert "old-secret" not in public and "new-secret" not in public
    assert "old.invalid" not in public and "new.invalid" not in public


def test_settings_and_profiles_expose_only_buildable_adapters_without_secrets(
    tmp_path, monkeypatch
):
    for name in ("PROVIDER", "MODEL", "BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    env = _env(tmp_path, provider="claude", model="claude-wired",
               base_url="https://private.invalid/v1", key="private-secret")

    settings = read_settings(env)
    ids = {item["id"] for item in settings["available_providers"]}
    assert ids == set(ADAPTERS)
    assert all(item["adapter"] in ADAPTERS for item in settings["available_providers"])
    assert {"openai-compatible", "custom-gateway"} <= {
        item["id"] for item in settings["legacy_providers"]}
    assert "api_key" not in settings
    assert settings["api_key_configured"] is True
    assert "private-secret" not in json.dumps(settings, ensure_ascii=False)

    profiles = read_profiles(env)
    assert all("api_key" not in profile for profile in profiles["profiles"])
    assert profiles["profiles"][0]["adapter"] == "claude"
    assert "private-secret" not in json.dumps(profiles, ensure_ascii=False)

    resolved = resolve_profile(env, None)
    assert resolved["adapter"] == "claude"
    assert "api_key" not in resolved and "private-secret" not in json.dumps(resolved)

    with TestClient(create_app(tmp_path, offline=True, provider_env_file=env,
                               database_path=tmp_path / "state.db"),
                    base_url="http://127.0.0.1:8080") as client:
        response = client.get("/api/provider-settings")
        profile_response = client.get("/api/model-profiles")
        created = client.post("/api/model-profiles",
                              headers={"Origin": "http://127.0.0.1:8080"},
                              json={"label": "Claude extra", "model": "claude-extra",
                                    "provider": "claude"})
    assert response.status_code == 200 and profile_response.status_code == 200
    assert "private-secret" not in response.text
    assert "private-secret" not in profile_response.text
    assert "api_key" not in response.json()
    assert all("api_key" not in item for item in profile_response.json()["profiles"])
    assert created.status_code == 200
    saved = created.json()["profile"]
    assert saved["provider"] == "claude" and saved["adapter"] == "claude"
    assert "api_key" not in saved and "private-secret" not in created.text


def test_switching_chat_profiles_routes_to_each_providers_own_key_and_endpoint(
    tmp_path, monkeypatch
):
    from app.core.config.settings import ResolvedProvider
    from app.web.provider_settings import add_profile, write_settings

    for name in ("PROVIDER", "MODEL", "BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    write_settings({
        "provider": "openai",
        "model": "gpt-5.6-sol",
        "base_url": "https://oa.invalid/v1",
        "api_key": "oa-key-1234567890",
    }, env)
    write_settings({
        "provider": "deepseek",
        "model": "deepseek-flash",
        "base_url": "https://ds.invalid/v1",
        "api_key": "ds-key-1234567890",
    }, env)
    oa_profile = add_profile({
        "label": "OpenAI Sol",
        "model": "gpt-5.6-sol",
        "provider": "openai",
    }, env)

    captured: list[ResolvedProvider] = []

    def fake_build(resolved: ResolvedProvider):
        captured.append(resolved)
        return ScriptedAdapter(
            [AdapterModelResponse(content=f"answered by {resolved.adapter}/{resolved.model}", finish_reason="stop", tokens=5)],
            provider_name=resolved.adapter,
            model=resolved.model,
        )

    monkeypatch.setattr(runtime, "build_provider", fake_build)
    with TestClient(
        create_app(tmp_path, offline=False, provider_env_file=env,
                   database_path=tmp_path / "state.db"),
        base_url="http://127.0.0.1:8080",
    ) as client:
        r1 = client.post("/api/runs", json={"prompt": "use default", "profile_id": "default"})
        r2 = client.post("/api/runs", json={"prompt": "use openai", "profile_id": oa_profile["id"]})

    assert r1.status_code == 200 and r2.status_code == 200
    assert len(captured) == 2
    assert (captured[0].adapter, captured[0].model, captured[0].base_url, captured[0].api_key) == (
        "deepseek", "deepseek-flash", "https://ds.invalid/v1", "ds-key-1234567890")
    assert (captured[1].adapter, captured[1].model, captured[1].base_url, captured[1].api_key) == (
        "openai", "gpt-5.6-sol", "https://oa.invalid/v1", "oa-key-1234567890")
    assert "ds-key-1234567890" not in r1.text and "oa-key-1234567890" not in r2.text

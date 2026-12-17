from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.web.api import create_app
from app.web.provider_settings import ProviderSettingsError, read_settings, write_settings


def test_env_round_trip_preserves_comments_and_unknown_keys(tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text("# keep me\nOTHER=value\nBASE_URL=https://old.invalid\nOPENAI_API_KEY=old-secret\n", encoding="utf-8")
    result = write_settings({"provider": "custom-gateway", "model": "campus-model",
                             "base_url": "https://campus.invalid/chat", "api_key": "new-secret"}, env)
    text = env.read_text(encoding="utf-8")
    assert "# keep me" in text and "OTHER=value" in text
    assert "api_key_configured" in result and "api_key" not in result
    assert result["model"] == "campus-model" and result["base_url"] == "https://campus.invalid/chat"
    assert read_settings(env)["api_key_configured"]


def test_blank_key_keeps_same_connection_but_not_new_gateway(tmp_path: Path):
    env = tmp_path / ".env"
    write_settings({"provider": "openai-compatible", "model": "m", "base_url": "https://one.invalid", "api_key": "secret"}, env)
    write_settings({"provider": "openai-compatible", "model": "m2", "base_url": "https://one.invalid", "api_key": ""}, env)
    with pytest.raises(ProviderSettingsError, match="new_connection"):
        write_settings({"provider": "custom-gateway", "model": "m", "base_url": "https://two.invalid", "api_key": ""}, env)


def test_api_requires_explicit_same_origin_for_writes(tmp_path: Path):
    env = tmp_path / ".env"
    with TestClient(create_app(tmp_path, offline=True, provider_env_file=env), base_url="http://127.0.0.1:8080") as client:
        body = {"provider": "openai-compatible", "model": "m", "base_url": "https://one.invalid", "api_key": "fake"}
        assert client.put("/api/provider-settings", json=body).status_code == 403
        response = client.put("/api/provider-settings", json=body, headers={"Origin": "http://127.0.0.1:8080"})
        assert response.status_code == 200
        assert "api_key" not in response.json()


def test_write_rejects_invalid_process_override_without_mutating_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = tmp_path / ".env"
    original = "# keep me\nBASE_URL=https://old.invalid\nOPENAI_API_KEY=old-secret\n"
    env.write_text(original, encoding="utf-8")
    monkeypatch.setenv("BASE_URL", "https://invalid host")
    with TestClient(create_app(tmp_path, offline=True, provider_env_file=env),
                    base_url="http://127.0.0.1:8080") as client:
        response = client.put(
            "/api/provider-settings",
            json={"provider": "openai-compatible", "model": "new-model",
                  "base_url": "https://new.invalid", "api_key": "new-secret"},
            headers={"Origin": "http://127.0.0.1:8080"},
        )
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_provider_settings"}
    assert env.read_text(encoding="utf-8") == original


def test_write_response_uses_effective_snapshot_for_override_and_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = tmp_path / ".env"
    env.write_text("BASE_URL=https://old.invalid\nOPENAI_API_KEY=old-secret\n", encoding="utf-8")
    monkeypatch.setenv("BASE_URL", "https://process.invalid")
    monkeypatch.setenv("OPENAI_API_KEY", "process-secret")
    with TestClient(create_app(tmp_path, offline=True, provider_env_file=env),
                    base_url="http://127.0.0.1:8080") as client:
        response = client.put(
            "/api/provider-settings",
            json={"provider": "custom-gateway", "model": "new-model",
                  "base_url": "https://new.invalid", "api_key": "new-secret"},
            headers={"Origin": "http://127.0.0.1:8080"},
        )
    assert response.status_code == 200
    data = response.json()
    assert data["base_url"] == "https://process.invalid"
    assert data["api_key_configured"] is True
    assert data["overrides"]["base_url"] is True
    assert data["overrides"]["api_key"] is True
    assert "new-secret" not in response.text and "process-secret" not in response.text
    assert 'BASE_URL="https://new.invalid"' in env.read_text(encoding="utf-8")


def test_write_response_uses_saved_file_snapshot_without_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    env = tmp_path / ".env"
    with TestClient(create_app(tmp_path, offline=True, provider_env_file=env),
                    base_url="http://127.0.0.1:8080") as client:
        response = client.put(
            "/api/provider-settings",
            json={"provider": "openai-compatible", "model": "new-model",
                  "base_url": "https://new.invalid", "api_key": "new-secret"},
            headers={"Origin": "http://127.0.0.1:8080"},
        )
    assert response.status_code == 200
    data = response.json()
    assert data["base_url"] == "https://new.invalid"
    assert data["model"] == "new-model"
    assert not any(data["overrides"].values())
    assert "new-secret" not in response.text


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("escaped", [False, True])
def test_multiline_managed_values_are_rejected_without_partial_replacement(
    tmp_path: Path, quote: str, escaped: bool
):
    env = tmp_path / ".env"
    continuation = "\\" if escaped else ""
    original = (
        "# before\n"
        "OTHER=keep\n"
        f"BASE_URL=https://old.invalid\n"
        f"OPENAI_API_KEY={quote}old-secret{continuation}\n"
        "old-secret-tail"
        f"{quote}\n"
        "# after\n"
    )
    env.write_text(original, encoding="utf-8")
    with pytest.raises(ProviderSettingsError, match="unsupported_multiline_env"):
        read_settings(env)
    with pytest.raises(ProviderSettingsError, match="unsupported_multiline_env"):
        write_settings({
            "provider": "openai-compatible",
            "model": "m",
            "base_url": "https://new.invalid",
            "api_key": "new-secret",
        }, env)
    assert env.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("quote", ["'", '"'])
def test_api_maps_multiline_env_parse_error_without_secret(tmp_path: Path, quote: str):
    env = tmp_path / ".env"
    secret = "old-secret"
    env.write_text(
        f"OPENAI_API_KEY={quote}{secret}\nsecret-tail{quote}\n",
        encoding="utf-8",
    )
    with TestClient(create_app(tmp_path, offline=True, provider_env_file=env),
                    base_url="http://127.0.0.1:8080") as client:
        response = client.get("/api/provider-settings")
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_provider_settings"}
    assert secret not in response.text


def test_get_rejects_private_base_url_from_file_without_echoing_it(tmp_path: Path):
    env = tmp_path / ".env"
    secret = "file-url-secret"
    env.write_text(f"BASE_URL=https://user:{secret}@campus.invalid\n", encoding="utf-8")
    with TestClient(create_app(tmp_path, offline=True, provider_env_file=env),
                    base_url="http://127.0.0.1:8080") as client:
        response = client.get("/api/provider-settings")
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_provider_settings"}
    assert secret not in response.text


def test_get_rejects_private_base_url_from_process_environment_without_echoing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secret = "process-url-secret"
    monkeypatch.setenv("BASE_URL", f"https://user:{secret}@campus.invalid")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("# no endpoint in file\n", encoding="utf-8")
    with TestClient(create_app(tmp_path, offline=True, provider_env_file=env),
                    base_url="http://127.0.0.1:8080") as client:
        response = client.get("/api/provider-settings")
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_provider_settings"}
    assert secret not in response.text


def test_per_provider_connections_store_independent_keys_and_never_leak_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from app.web.provider_settings import (
        add_profile,
        all_private_values,
        effective_config,
        read_profiles,
    )

    for name in ("PROVIDER", "MODEL", "BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"

    write_settings({
        "provider": "deepseek",
        "model": "deepseek-flash",
        "base_url": "https://ds.invalid/v1",
        "api_key": "ds-secret-key",
    }, env)
    write_settings({
        "provider": "openai",
        "model": "gpt-5.4-mini",
        "base_url": "https://oa.invalid/v1",
        "api_key": "oa-secret-key",
    }, env)
    oa_profile = add_profile({
        "label": "OpenAI Mini",
        "model": "gpt-5.4-mini",
        "provider": "openai",
    }, env)

    # Switch active back to deepseek with blank key on the SAME saved URL -> reuses deepseek's own key.
    switched = write_settings({
        "provider": "deepseek",
        "model": "deepseek-v3",
        "base_url": "https://ds.invalid/v1",
        "api_key": "",
    }, env)
    assert switched["provider"] == "deepseek"
    assert switched["model"] == "deepseek-v3"
    assert switched["connections"]["deepseek"]["api_key_configured"] is True
    assert switched["connections"]["deepseek"]["base_url"] == "https://ds.invalid/v1"
    assert switched["connections"]["openai"]["api_key_configured"] is True
    assert switched["connections"]["openai"]["base_url"] == "https://oa.invalid/v1"
    assert switched["connections"]["openai"]["model"] == "gpt-5.4-mini"
    assert switched["connections"]["claude"]["api_key_configured"] is False
    assert switched["connections"]["claude"]["model"] == "claude-sonnet-4-5"

    # Secrets must never appear in public settings or profiles payloads.
    public_blob = str(switched) + str(read_profiles(env))
    assert "ds-secret-key" not in public_blob and "oa-secret-key" not in public_blob
    assert all("api_key" not in row for row in switched["connections"].values())

    # Changing URL or picking an unconfigured provider with blank key is still rejected.
    with pytest.raises(ProviderSettingsError, match="api_key_required_for_new_connection"):
        write_settings({
            "provider": "deepseek",
            "model": "deepseek-flash",
            "base_url": "https://other.invalid/v1",
            "api_key": "",
        }, env)
    with pytest.raises(ProviderSettingsError, match="api_key_required_for_new_connection"):
        write_settings({
            "provider": "claude",
            "model": "claude-sonnet-4-5",
            "base_url": "https://claude.invalid/v1",
            "api_key": "",
        }, env)

    # Per-profile runtime config resolves each provider's own URL and key independently.
    ds_cfg = effective_config(env, profile_id="default")
    oa_cfg = effective_config(env, profile_id=oa_profile["id"])
    assert (ds_cfg["provider"], ds_cfg["base_url"], ds_cfg["api_key"]) == (
        "deepseek", "https://ds.invalid/v1", "ds-secret-key")
    assert (oa_cfg["provider"], oa_cfg["base_url"], oa_cfg["api_key"]) == (
        "openai", "https://oa.invalid/v1", "oa-secret-key")

    # All saved keys are included in redaction private values.
    private = all_private_values(env)
    assert "ds-secret-key" in private and "oa-secret-key" in private

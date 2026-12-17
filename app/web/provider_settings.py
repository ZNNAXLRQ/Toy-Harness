"""Safe, local-only management of the project's provider .env file."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import threading
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from uuid import uuid4

from dotenv import dotenv_values

from app.core.provider_adapters.factory import ADAPTERS as ADAPTER_NAMES
from app.core.provider_adapters.factory import DEFAULT_MODELS as ADAPTER_DEFAULT_MODELS

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"
PROFILES_KEY = "MODEL_PROFILES"
CONNECTIONS_KEY = "PROVIDER_CONNECTIONS"
MANAGED_KEYS = ("PROVIDER", "MODEL", "BASE_URL", "OPENAI_API_KEY", PROFILES_KEY, CONNECTIONS_KEY)
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_PROVIDER = "openai-compatible"
DEFAULT_PROFILE_ID = "default"
DEFAULT_PROFILE_LABEL = "默认模型配置"
MAX_VALUE = 2048
MAX_PROFILES = 12
MAX_PROFILE_LABEL = 80
MAX_PROFILE_JSON = 32768
MAX_CONNECTIONS_JSON = 32768
LEGACY_PROVIDERS = ("openai-compatible", "custom-gateway")
# Stable ids accepted on the wire.  Legacy ids remain valid so an existing .env
# or stored profile keeps working, while the core adapter names select the new
# independent factories.
PROVIDERS = (*LEGACY_PROVIDERS, *ADAPTER_NAMES)
PROVIDER_ADAPTERS = {
    "openai-compatible": "openai",
    "custom-gateway": "openai",
    **{adapter: adapter for adapter in ADAPTER_NAMES},
}
PROVIDER_LABELS = {
    "openai-compatible": "OpenAI-compatible",
    "custom-gateway": "自定义兼容网关",
    "openai": "OpenAI",
    "deepseek": "DeepSeek",
    "claude": "Claude",
}
_ADAPTER_MODULES = {"openai": "openai", "deepseek": "openai", "claude": "anthropic"}
_PROFILE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_LOCK = threading.RLock()


class ProviderSettingsError(ValueError):
    pass


def _adapter_available(adapter: str) -> bool:
    module = _ADAPTER_MODULES.get(adapter)
    if module is None:
        return False
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def provider_adapter(provider: str | None) -> str:
    """Map a legacy provider id or an adapter name to the factory adapter."""

    value = provider or DEFAULT_PROVIDER
    adapter = PROVIDER_ADAPTERS.get(value)
    if adapter is None:
        raise ProviderSettingsError("unsupported_provider")
    return adapter


def default_model(provider: str | None) -> str:
    """Use the selected adapter's model fallback, not another vendor's."""

    value = provider or DEFAULT_PROVIDER
    return (ADAPTER_DEFAULT_MODELS.get(value, DEFAULT_MODEL)
            if value in ADAPTER_NAMES else DEFAULT_MODEL)


def available_providers() -> list[dict]:
    """Report only concrete adapters whose vendor SDK is installed.

    The settings page must not hardcode a vendor the server cannot build.  Old
    ``openai-compatible`` ids are still accepted on the wire and are advertised
    separately so an existing configuration remains editable.
    """

    return [
        {"id": adapter, "label": PROVIDER_LABELS[adapter], "adapter": adapter,
         "default_model": default_model(adapter)}
        for adapter in ADAPTER_NAMES if _adapter_available(adapter)
    ]


def legacy_providers() -> list[dict]:
    """Legacy ids kept for reading and editing an existing profile."""

    return [
        {"id": provider, "label": PROVIDER_LABELS[provider],
         "adapter": PROVIDER_ADAPTERS[provider], "legacy": True,
         "default_model": default_model(provider)}
        for provider in LEGACY_PROVIDERS
        if _adapter_available(PROVIDER_ADAPTERS[provider])
    ]


def _validate_url(value: str) -> str:
    value = value.strip()
    if len(value) > MAX_VALUE:
        raise ProviderSettingsError("base_url_too_long")
    if any(ord(char) < 0x20 or char.isspace() for char in value):
        raise ProviderSettingsError("invalid_base_url")
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ProviderSettingsError("invalid_base_url")
    try:
        parts.port
    except ValueError as exc:
        raise ProviderSettingsError("invalid_base_url") from exc
    hostname = parts.hostname
    if any(ord(char) < 0x21 or char.isspace() for char in hostname):
        raise ProviderSettingsError("invalid_base_url")
    if any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-:" for char in hostname):
        raise ProviderSettingsError("invalid_base_url")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ProviderSettingsError("invalid_base_url")
    return value.rstrip("/")


def _value(name: str, value: object, *, required: bool = False) -> str:
    if not isinstance(value, str):
        raise ProviderSettingsError(f"invalid_{name.lower()}")
    value = value.strip()
    if required and not value:
        raise ProviderSettingsError(f"missing_{name.lower()}")
    if len(value) > MAX_VALUE or "\x00" in value or "\r" in value or "\n" in value:
        raise ProviderSettingsError(f"invalid_{name.lower()}")
    return value


def _parse(path: Path) -> tuple[list[str], dict[str, str]]:
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except OSError as exc:
        raise ProviderSettingsError("env_unreadable") from exc
    # Use the same dotenv decoder as the runtime.  The raw lines are retained
    # separately so comments and keys outside the Web-managed set survive.
    for match in re.finditer(
        r"(?m)^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([\"'])",
        text,
    ):
        key = match.group(1)
        if key not in MANAGED_KEYS:
            continue
        quote = match.group(2)
        cursor, escaped, closed = match.end(), False, False
        while cursor < len(text):
            char = text[cursor]
            # A physical newline always ends the assignment.  In particular,
            # do not let a backslash escape it: python-dotenv may decode that
            # form as a multiline value, while the writer only replaces one
            # physical line and could otherwise leave stale secret fragments.
            if char in "\r\n":
                break
            if char == quote and not escaped:
                closed = True
                break
            if char == "\\" and not escaped:
                escaped = True
            else:
                escaped = False
            cursor += 1
        if not closed:
            raise ProviderSettingsError("unsupported_multiline_env")
    parsed = dotenv_values(stream=StringIO(text), interpolate=False)
    values = {key: value for key, value in parsed.items()
              if key in MANAGED_KEYS and value is not None}
    return text.splitlines(keepends=True), values


def _env_value(key: str, file_values: dict[str, str]) -> tuple[str | None, bool]:
    if key in os.environ:
        return os.environ[key], True
    return file_values.get(key), False


def _decode_connections(raw: object) -> dict[str, dict[str, str]]:
    """Decode per-provider server-managed connections from ``PROVIDER_CONNECTIONS``."""

    if raw is None or raw == "":
        return {}
    if not isinstance(raw, str) or len(raw) > MAX_CONNECTIONS_JSON:
        raise ProviderSettingsError("invalid_provider_connections")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ProviderSettingsError("invalid_provider_connections") from exc
    if not isinstance(value, dict):
        raise ProviderSettingsError("invalid_provider_connections")
    connections: dict[str, dict[str, str]] = {}
    for provider, entry in value.items():
        if provider not in PROVIDERS or not isinstance(entry, dict):
            raise ProviderSettingsError("invalid_provider_connections")
        raw_url = _value("base_url", entry.get("base_url") or "")
        base_url = _validate_url(raw_url) if raw_url else ""
        model = _value("model", entry.get("model") or "")
        api_key = _value("api_key", entry.get("api_key") or "")
        connections[provider] = {
            "base_url": base_url,
            "model": model,
            "api_key": api_key,
        }
    return connections


def _connection_for(
    provider: str,
    file_values: dict[str, str],
    *,
    overrides: dict[str, str] | None = None,
) -> tuple[str, str, str]:
    """Return ``(base_url, api_key, model)`` for one provider.

    Explicit process overrides (``BASE_URL`` + ``OPENAI_API_KEY``) take priority
    over file values.  For the active provider, top-level ``.env`` keys take
    precedence over a stale entry in ``PROVIDER_CONNECTIONS``; for any other
    provider, its own saved connection is preferred and falls back to the active
    top-level connection so legacy single-connection configs keep working.
    """

    env = os.environ if overrides is None else overrides
    active_provider = env.get("PROVIDER") or file_values.get("PROVIDER") or DEFAULT_PROVIDER
    global_base = env.get("BASE_URL") if "BASE_URL" in env else file_values.get("BASE_URL")
    global_key = env.get("OPENAI_API_KEY") if "OPENAI_API_KEY" in env else file_values.get("OPENAI_API_KEY")
    global_model = env.get("MODEL") if "MODEL" in env else file_values.get("MODEL")
    connections = _decode_connections(file_values.get(CONNECTIONS_KEY))
    saved = connections.get(provider)

    env_overridden = "BASE_URL" in env and "OPENAI_API_KEY" in env
    if env_overridden:
        base_url = global_base or ""
        api_key = global_key or ""
    elif provider == active_provider:
        base_url = global_base or (saved["base_url"] if saved else "")
        api_key = global_key or (saved["api_key"] if saved else "")
    elif saved and (saved["base_url"] or saved["api_key"]):
        base_url = saved["base_url"] or (global_base or "")
        api_key = saved["api_key"] or (global_key or "")
    else:
        base_url = global_base or ""
        api_key = global_key or ""

    if provider == active_provider:
        model = global_model or (saved["model"] if saved and saved["model"] else "") or default_model(provider)
    else:
        model = (saved["model"] if saved and saved["model"] else "") or default_model(provider)
    return base_url, api_key, model


def all_private_values(path: Path = ENV_FILE) -> tuple[str, ...]:
    """Collect every configured credential/endpoint across all providers for redaction."""

    try:
        _, file_values = _parse(path)
    except ProviderSettingsError:
        return ()
    seen: list[str] = []
    for candidate in (
        os.environ.get("OPENAI_API_KEY"),
        os.environ.get("BASE_URL"),
        file_values.get("OPENAI_API_KEY"),
        file_values.get("BASE_URL"),
    ):
        if isinstance(candidate, str) and candidate and candidate not in seen:
            seen.append(candidate)
    try:
        connections = _decode_connections(file_values.get(CONNECTIONS_KEY))
    except ProviderSettingsError:
        connections = {}
    for entry in connections.values():
        for field in ("api_key", "base_url"):
            value = entry.get(field)
            if isinstance(value, str) and value and value not in seen:
                seen.append(value)
    return tuple(seen)


def effective_config(
    path: Path = ENV_FILE,
    *,
    profile_id: str | None = None,
    provider: str | None = None,
) -> dict:
    """Resolve the managed connection for the active or selected profile's provider."""
    _, file_values = _parse(path)
    overrides = os.environ.copy()
    if ("BASE_URL" in overrides) != ("OPENAI_API_KEY" in overrides):
        raise ProviderSettingsError("provider_env_override_conflict")
    values = {**file_values, **overrides}
    target_provider = provider or values.get("PROVIDER") or DEFAULT_PROVIDER
    target_model = values.get("MODEL")
    if profile_id not in (None, "", DEFAULT_PROFILE_ID):
        profile = next((item for item in _decode_profiles(file_values.get(PROFILES_KEY))
                        if item["id"] == profile_id), None)
        if profile is None:
            raise ProviderSettingsError("unknown_model_profile")
        target_provider, target_model = profile["provider"], profile["model"]
    base_url, key, resolved_model = _connection_for(target_provider, file_values, overrides=overrides)
    if not base_url or not key or key == "replace-with-your-own-key":
        raise ProviderSettingsError("provider_not_configured")
    return {
        "base_url": _validate_url(base_url),
        "api_key": key,
        "model": target_model or resolved_model or default_model(target_provider),
        "provider": target_provider,
    }


def _public_connections(
    file_values: dict[str, str],
    profiles: list[dict],
    *,
    selected: str,
    active_base_url: str,
    active_model: str,
    active_key_configured: bool,
    offline: bool = False,
) -> dict[str, dict]:
    """Build non-secret per-provider connection state for the Settings UI."""

    saved = _decode_connections(file_values.get(CONNECTIONS_KEY))
    result: dict[str, dict] = {}
    for pid in PROVIDERS:
        entry = saved.get(pid)
        profile_models = [p["model"] for p in profiles if p["provider"] == pid and p.get("model")]
        if pid == selected:
            base_url = active_base_url
            model = active_model
            key_ok = active_key_configured
        elif entry is not None:
            base_url = "" if offline or not entry["base_url"] else entry["base_url"]
            model = entry["model"] or (profile_models[0] if profile_models else default_model(pid))
            key_ok = bool(entry["api_key"] and entry["api_key"] != "replace-with-your-own-key")
        else:
            base_url = ""
            model = profile_models[0] if profile_models else default_model(pid)
            key_ok = False
        models: list[str] = []
        for candidate in (model, *profile_models, default_model(pid)):
            if candidate and candidate not in models:
                models.append(candidate)
        result[pid] = {
            "base_url": base_url,
            "model": model,
            "api_key_configured": key_ok,
            "models": models,
        }
    return result


def _settings_from_values(file_values: dict[str, str], *, offline: bool = False) -> dict:
    base_url, base_overridden = _env_value("BASE_URL", file_values)
    model, model_overridden = _env_value("MODEL", file_values)
    provider, provider_overridden = _env_value("PROVIDER", file_values)
    key, key_overridden = _env_value("OPENAI_API_KEY", file_values)
    # Never expose an invalid legacy endpoint verbatim.  Besides making the
    # value unusable for a connection, credentials embedded in an URL must not
    # reach the browser; the API layer maps this stable error to a generic 422.
    public_base_url = _validate_url(base_url) if base_url else ""
    profiles = [default_profile(file_values, offline=offline),
                *stored_profiles(file_values, offline=offline)]
    selected = provider or DEFAULT_PROVIDER
    resolved_model = model or default_model(selected)
    key_configured = bool(key and key != "replace-with-your-own-key")
    connections = _public_connections(
        file_values,
        profiles,
        selected=selected,
        active_base_url=public_base_url,
        active_model=resolved_model,
        active_key_configured=key_configured,
        offline=offline,
    )
    return {
        "provider": selected,
        "model": resolved_model,
        "base_url": public_base_url,
        "api_key_configured": key_configured,
        "overrides": {"provider": provider_overridden, "model": model_overridden,
                      "base_url": base_overridden, "api_key": key_overridden},
        "env_file": ".env",
        "available_providers": available_providers(),
        "legacy_providers": legacy_providers(),
        "available_models": sorted({profile["model"] for profile in profiles}),
        "connections": connections,
        "profiles": profiles,
        "default_profile_id": DEFAULT_PROFILE_ID,
        "override_conflict": base_overridden != key_overridden,
    }


def _profile_value(name: str, value: object, *, limit: int) -> str:
    if not isinstance(value, str):
        raise ProviderSettingsError(f"invalid_profile_{name}")
    value = value.strip()
    if not value or len(value) > limit:
        raise ProviderSettingsError(f"invalid_profile_{name}")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise ProviderSettingsError(f"invalid_profile_{name}")
    return value


def _decode_profiles(raw: object) -> list[dict]:
    """Decode the server-managed extra profiles without trusting their shape."""

    if raw is None or raw == "":
        return []
    if not isinstance(raw, str) or len(raw) > MAX_PROFILE_JSON:
        raise ProviderSettingsError("invalid_model_profiles")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ProviderSettingsError("invalid_model_profiles") from exc
    if not isinstance(value, list) or len(value) > MAX_PROFILES:
        raise ProviderSettingsError("invalid_model_profiles")
    profiles = []
    for item in value:
        if not isinstance(item, dict):
            raise ProviderSettingsError("invalid_model_profiles")
        identifier = item.get("id")
        if (not isinstance(identifier, str) or not _PROFILE_ID.fullmatch(identifier)
                or identifier == DEFAULT_PROFILE_ID):
            raise ProviderSettingsError("invalid_model_profiles")
        provider = item.get("provider") or DEFAULT_PROVIDER
        if provider not in PROVIDERS:
            raise ProviderSettingsError("invalid_model_profiles")
        profiles.append({
            "id": identifier,
            "label": _profile_value("label", item.get("label"), limit=MAX_PROFILE_LABEL),
            "model": _profile_value("model", item.get("model"), limit=MAX_VALUE),
            "provider": provider,
        })
    if len({profile["id"] for profile in profiles}) != len(profiles):
        raise ProviderSettingsError("invalid_model_profiles")
    return profiles


def _public_profile(profile: dict, base_url: str, *, default: bool) -> dict:
    provider = profile["provider"]
    return {
        "id": profile["id"],
        "label": profile["label"],
        "provider": provider,
        "adapter": provider_adapter(provider),
        "legacy": provider in LEGACY_PROVIDERS,
        "model": profile["model"],
        # The endpoint and credential stay server-side.  A profile can never
        # point a request at another host or carry its own key.
        "base_url": base_url,
        "default": default,
        "editable": True,
    }


def default_profile(file_values: dict[str, str], *, offline: bool = False) -> dict:
    """The single legacy configuration stays the default, selectable profile."""

    provider, _ = _env_value("PROVIDER", file_values)
    model, _ = _env_value("MODEL", file_values)
    base_url, _ = _env_value("BASE_URL", file_values)
    provider = provider or DEFAULT_PROVIDER
    return {
        "id": DEFAULT_PROFILE_ID,
        "label": DEFAULT_PROFILE_LABEL,
        "provider": provider,
        "adapter": provider_adapter(provider),
        "legacy": provider in LEGACY_PROVIDERS,
        "model": model or default_model(provider),
        # Offline mode never connects, so a legacy endpoint is neither needed
        # nor echoed; a malformed value must not break the offline page.
        "base_url": "" if offline or not base_url else _validate_url(base_url),
        "default": True,
        "editable": True,
    }


def _profile_base_url(
    provider: str,
    file_values: dict[str, str],
    default_base_url: str,
    *,
    offline: bool = False,
) -> str:
    if offline:
        return ""
    if "BASE_URL" in os.environ and "OPENAI_API_KEY" in os.environ:
        return default_base_url
    connections = _decode_connections(file_values.get(CONNECTIONS_KEY))
    saved = connections.get(provider)
    if saved and saved["base_url"]:
        return saved["base_url"]
    return default_base_url


def stored_profiles(file_values: dict[str, str], *, offline: bool = False) -> list[dict]:
    default = default_profile(file_values, offline=offline)
    return [
        _public_profile(
            profile,
            _profile_base_url(profile["provider"], file_values, default["base_url"], offline=offline),
            default=False,
        )
        for profile in _decode_profiles(file_values.get(PROFILES_KEY))
    ]


def read_profiles(path: Path = ENV_FILE, *, offline: bool = False) -> dict:
    _, file_values = _parse(path)
    default = default_profile(file_values, offline=offline)
    return {
        "profiles": [default, *stored_profiles(file_values, offline=offline)],
        "default_profile_id": DEFAULT_PROFILE_ID,
        "offline": bool(offline),
        "base_url_managed": True,
        "available_providers": available_providers(),
        "legacy_providers": legacy_providers(),
    }


def resolve_profile(path: Path = ENV_FILE, profile_id: str | None = None,
                    *, offline: bool = False) -> dict:
    """Resolve a stable profile id to the snapshot locked into one run.

    The request only ever sends the id.  Endpoint and credential stay in the
    server-managed configuration, so a model selection cannot redirect a run.
    """

    _, file_values = _parse(path)
    default = default_profile(file_values, offline=offline)
    if profile_id in (None, "", DEFAULT_PROFILE_ID):
        profile = default
    else:
        profile = next((item for item in stored_profiles(file_values, offline=offline)
                        if item["id"] == profile_id), None)
        if profile is None:
            raise ProviderSettingsError("unknown_model_profile")
    provider = profile["provider"]
    return {
        "id": profile["id"],
        "label": profile["label"],
        "provider": provider,
        "adapter": provider_adapter(provider),
        "legacy": provider in LEGACY_PROVIDERS,
        "model": profile["model"],
        "base_url": profile["base_url"],
    }


def read_settings(path: Path = ENV_FILE) -> dict:
    _, file_values = _parse(path)
    return _settings_from_values(file_values)


def _serialize(key: str, value: str) -> str:
    # JSON-style double quotes make whitespace and # round-trip without env syntax.
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'{key}="{escaped}"\n'


def _inline_comment(line: str) -> str:
    """Keep a trailing dotenv comment when replacing a managed assignment."""
    match = re.match(
        r"^\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=\s*"
        r"(?:\"(?:\\.|[^\"])*\"|'[^']*'|[^#\r\n]*?)"
        r"(\s+#.*?)(?:\r?\n)?$",
        line,
    )
    return match.group(1) if match else ""


def write_settings(payload: dict, path: Path = ENV_FILE) -> dict:
    if not isinstance(payload, dict):
        raise ProviderSettingsError("invalid_request")
    provider = _value("provider", payload.get("provider"), required=True)
    if provider not in PROVIDERS:
        raise ProviderSettingsError("unsupported_provider")
    model = _value("model", payload.get("model"), required=True)
    base_url = _validate_url(_value("base_url", payload.get("base_url"), required=True))
    supplied_key = payload.get("api_key")
    if supplied_key is None:
        supplied_key = ""
    supplied_key = _value("api_key", supplied_key)
    with _LOCK:
        _, old = _parse(path)
        old_provider = old.get("PROVIDER") or DEFAULT_PROVIDER
        old_url = old.get("BASE_URL", "").strip().rstrip("/")
        old_key = old.get("OPENAI_API_KEY", "")
        old_model = old.get("MODEL", "").strip()
        connections = _decode_connections(old.get(CONNECTIONS_KEY))
        # Preserve the previously active provider's connection before switching away.
        if old_provider in PROVIDERS and old_url and old_key and old_key != "replace-with-your-own-key":
            connections[old_provider] = {
                "base_url": _validate_url(old_url),
                "model": old_model or default_model(old_provider),
                "api_key": old_key,
            }
        existing = connections.get(provider)
        prev_url = old_url if provider == old_provider and old_url else (existing["base_url"] if existing else "")
        prev_key = old_key if provider == old_provider and old_key else (existing["api_key"] if existing else "")
        same_connection = bool(prev_key) and prev_key != "replace-with-your-own-key" and prev_url == base_url
        if not supplied_key:
            if not same_connection:
                raise ProviderSettingsError("api_key_required_for_new_connection")
            key = prev_key
        else:
            key = supplied_key
        connections[provider] = {"base_url": base_url, "model": model, "api_key": key}
        encoded_connections = json.dumps(connections, ensure_ascii=False, separators=(",", ":"))
        if len(encoded_connections) > MAX_CONNECTIONS_JSON:
            raise ProviderSettingsError("invalid_provider_connections")
        updates = {
            "PROVIDER": provider,
            "MODEL": model,
            "BASE_URL": base_url,
            "OPENAI_API_KEY": key,
            CONNECTIONS_KEY: encoded_connections,
        }
        return _replace_values(path, updates)


def _replace_values(path: Path, updates: dict[str, str], *, offline: bool = False) -> dict:
    """Atomically replace managed assignments, preserving everything else.

    The effective snapshot is validated before the file is touched, so an
    invalid explicit process override cannot leave a half-written ``.env``.
    """

    with _LOCK:
        lines, old = _parse(path)
        prospective = {**old, **updates}
        snapshot = _settings_from_values(prospective, offline=offline)
        seen: set[str] = set()
        output: list[str] = []
        for line in lines:
            match = re.match(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*=).*$", line)
            if match and match.group(2) in updates:
                name = match.group(2)
                if name not in seen:
                    output.append(_serialize(name, updates[name]).rstrip("\n")
                                  + _inline_comment(line) + "\n")
                    seen.add(name)
                continue
            output.append(line)
        if output and not output[-1].endswith(("\n", "\r")):
            output.append("\n")
        output.extend(_serialize(name, value) for name, value in updates.items() if name not in seen)
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent, delete=False) as temp:
            temp.write("".join(output))
            temporary = Path(temp.name)
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return snapshot


def _profile_payload(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ProviderSettingsError("invalid_request")
    provider = payload.get("provider") or DEFAULT_PROVIDER
    if provider not in PROVIDERS:
        raise ProviderSettingsError("unsupported_provider")
    provider_adapter(provider)
    return {
        "label": _profile_value("label", payload.get("label"), limit=MAX_PROFILE_LABEL),
        "model": _profile_value("model", payload.get("model"), limit=MAX_VALUE),
        "provider": provider,
    }


def _write_profiles(path: Path, profiles: list[dict], *, offline: bool = False) -> None:
    raw = json.dumps(profiles, ensure_ascii=False, separators=(",", ":")) if profiles else ""
    if len(raw) > MAX_PROFILE_JSON:
        raise ProviderSettingsError("too_many_profiles")
    _replace_values(path, {PROFILES_KEY: raw}, offline=offline)


def add_profile(payload: dict, path: Path = ENV_FILE, *, offline: bool = False) -> dict:
    values = _profile_payload(payload)
    with _LOCK:
        _, file_values = _parse(path)
        profiles = _decode_profiles(file_values.get(PROFILES_KEY))
        if len(profiles) >= MAX_PROFILES:
            raise ProviderSettingsError("too_many_profiles")
        identifier = f"p-{uuid4().hex[:12]}"
        profiles.append({"id": identifier, **values})
        _write_profiles(path, profiles, offline=offline)
        return _public_profile(
            profiles[-1],
            _profile_base_url(
                profiles[-1]["provider"],
                file_values,
                default_profile(file_values, offline=offline)["base_url"],
                offline=offline,
            ),
            default=False,
        )


def update_profile(profile_id: str, payload: dict, path: Path = ENV_FILE,
                   *, offline: bool = False) -> dict:
    values = _profile_payload(payload)
    with _LOCK:
        if not isinstance(profile_id, str) or not profile_id:
            raise ProviderSettingsError("unknown_model_profile")
        if profile_id == DEFAULT_PROFILE_ID:
            # Edit the legacy single configuration in place; the endpoint and
            # the server-managed key are deliberately not part of this payload.
            _replace_values(path, {"PROVIDER": values["provider"], "MODEL": values["model"]},
                            offline=offline)
            _, file_values = _parse(path)
            return default_profile(file_values, offline=offline)
        _, file_values = _parse(path)
        profiles = _decode_profiles(file_values.get(PROFILES_KEY))
        for index, profile in enumerate(profiles):
            if profile["id"] == profile_id:
                profiles[index] = {"id": profile_id, **values}
                _write_profiles(path, profiles, offline=offline)
                return _public_profile(
                    profiles[index],
                    _profile_base_url(
                        profiles[index]["provider"],
                        file_values,
                        default_profile(file_values, offline=offline)["base_url"],
                        offline=offline,
                    ),
                    default=False,
                )


def delete_profile(profile_id: str, path: Path = ENV_FILE, *, offline: bool = False) -> dict:
    if profile_id == DEFAULT_PROFILE_ID:
        raise ProviderSettingsError("default_profile_not_removable")
    with _LOCK:
        _, file_values = _parse(path)
        profiles = _decode_profiles(file_values.get(PROFILES_KEY))
        remaining = [profile for profile in profiles if profile["id"] != profile_id]
        if len(remaining) == len(profiles):
            raise ProviderSettingsError("unknown_model_profile")
        _write_profiles(path, remaining, offline=offline)
    return {"id": profile_id, "deleted": True}

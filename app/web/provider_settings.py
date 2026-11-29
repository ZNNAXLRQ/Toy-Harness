"""Safe, local-only management of the project's provider .env file."""

from __future__ import annotations

import os
import re
import threading
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"
MANAGED_KEYS = ("PROVIDER", "MODEL", "BASE_URL", "OPENAI_API_KEY")
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_PROVIDER = "openai-compatible"
MAX_VALUE = 2048
_LOCK = threading.RLock()
class ProviderSettingsError(ValueError):
    pass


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


def effective_config(path: Path = ENV_FILE) -> dict:
    _, file_values = _parse(path)
    base_url, base_overridden = _env_value("BASE_URL", file_values)
    key, key_overridden = _env_value("OPENAI_API_KEY", file_values)
    if base_overridden != key_overridden:
        raise ProviderSettingsError("provider_env_override_conflict")
    model, _ = _env_value("MODEL", file_values)
    provider, _ = _env_value("PROVIDER", file_values)
    if not base_url or not key or key == "replace-with-your-own-key":
        raise ProviderSettingsError("provider_not_configured")
    return {"base_url": _validate_url(base_url), "api_key": key,
            "model": model or DEFAULT_MODEL, "provider": provider or DEFAULT_PROVIDER}


def _settings_from_values(file_values: dict[str, str]) -> dict:
    base_url, base_overridden = _env_value("BASE_URL", file_values)
    model, model_overridden = _env_value("MODEL", file_values)
    provider, provider_overridden = _env_value("PROVIDER", file_values)
    key, key_overridden = _env_value("OPENAI_API_KEY", file_values)
    # Never expose an invalid legacy endpoint verbatim.  Besides making the
    # value unusable for a connection, credentials embedded in an URL must not
    # reach the browser; the API layer maps this stable error to a generic 422.
    public_base_url = _validate_url(base_url) if base_url else ""
    return {
        "provider": provider or DEFAULT_PROVIDER,
        "model": model or DEFAULT_MODEL,
        "base_url": public_base_url,
        "api_key_configured": bool(key),
        "overrides": {"provider": provider_overridden, "model": model_overridden,
                      "base_url": base_overridden, "api_key": key_overridden},
        "env_file": ".env",
        "available_providers": [{"id": "openai-compatible", "label": "OpenAI-compatible"},
                                {"id": "custom-gateway", "label": "自定义兼容网关"}],
        "available_models": [DEFAULT_MODEL],
        "override_conflict": base_overridden != key_overridden,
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
    if provider not in {"openai-compatible", "custom-gateway"}:
        raise ProviderSettingsError("unsupported_provider")
    model = _value("model", payload.get("model"), required=True)
    base_url = _validate_url(_value("base_url", payload.get("base_url"), required=True))
    supplied_key = payload.get("api_key")
    if supplied_key is None:
        supplied_key = ""
    supplied_key = _value("api_key", supplied_key)
    with _LOCK:
        lines, old = _parse(path)
        old_url = old.get("BASE_URL", "").strip().rstrip("/")
        old_key = old.get("OPENAI_API_KEY", "")
        same_connection = old_url == base_url and old.get("PROVIDER", DEFAULT_PROVIDER) == provider
        if not supplied_key:
            if not same_connection or not old_key:
                raise ProviderSettingsError("api_key_required_for_new_connection")
            key = old_key
        else:
            key = supplied_key
        updates = {"PROVIDER": provider, "MODEL": model, "BASE_URL": base_url, "OPENAI_API_KEY": key}
        # Validate the effective configuration before replacing the file. An
        # invalid explicit process override must not mutate the file first.
        prospective = {**old, **updates}
        snapshot = _settings_from_values(prospective)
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
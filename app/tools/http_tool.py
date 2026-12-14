"""Minimal outbound HTTP tool with an explicit allow scope.

Only ``GET`` is supported.  A request is made only when all of these hold:

* the tool was explicitly enabled;
* the URL scheme is in the configured scheme allow-list;
* the host (and, when specified, the effective port) is in the host allow-list;
* every supplied header belongs to the small header allow-list.

Redirects are never followed, environment proxies are ignored, credentials in
URLs are refused, and both the response body and the timeout are bounded.  The
tool is disabled by default; enabling it requires at least one allowed host.

Tool-directory assembly and approval policy belong to the wiring layer.
"""

import asyncio
import codecs
import re
import threading
from urllib.parse import urlsplit

import httpx

from app.common.model.runtime import ToolResult

HTTP_NAME = "http_get"
HTTP_DEFAULT_TIMEOUT = 5.0
HTTP_MAX_TIMEOUT = 30.0
HTTP_DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024
HTTP_MAX_RESPONSE_BYTES_CAP = 1024 * 1024
HTTP_MAX_URL_CHARS = 2048
HTTP_MAX_HEADERS = 8
HTTP_MAX_HEADER_VALUE_CHARS = 1024
ALLOWED_REQUEST_HEADERS = frozenset({"accept", "accept-language", "user-agent"})
DEFAULT_ALLOWED_SCHEMES = ("https",)

HTTP_SCHEMA = {
    "type": "function",
    "function": {
        "name": HTTP_NAME,
        "description": (
            "GET a bounded text response from an explicitly allowed host and "
            "scheme. Redirects are not followed and no credentials are sent."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Absolute http(s) URL whose host is in the explicit allow scope",
                },
                "headers": {
                    "type": ["object", "null"],
                    "additionalProperties": {"type": "string"},
                    "description": "Optional headers from the small allowed set",
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
}


class HttpTool:
    """Restricted, bounded GET implementation."""

    schema = HTTP_SCHEMA

    def __init__(
        self,
        allowed_hosts=(),
        *,
        allowed_schemes=DEFAULT_ALLOWED_SCHEMES,
        timeout=HTTP_DEFAULT_TIMEOUT,
        max_response_bytes=HTTP_DEFAULT_MAX_RESPONSE_BYTES,
        enabled=False,
    ):
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a boolean")
        self.allowed_hosts = _host_patterns(allowed_hosts)
        self.allowed_schemes = _schemes(allowed_schemes)
        self.timeout = _timeout(timeout)
        self.max_response_bytes = _response_limit(max_response_bytes)
        if enabled and not self.allowed_hosts:
            raise ValueError("HTTP requires at least one explicitly allowed host")
        self.enabled = enabled

    def http_get(self, url, headers=None):
        """GET one URL from the explicit allow scope and return bounded text."""

        if not self.enabled:
            return ToolResult("error", "HTTP access is disabled: it was not explicitly enabled.")
        try:
            target = _validate_url(url, self.allowed_hosts, self.allowed_schemes)
            request_headers = _validate_headers(headers)
        except (TypeError, ValueError) as error:
            return ToolResult("error", f"Invalid HTTP request: {error}")

        try:
            return _run_coroutine(
                lambda: self._http_get(target, request_headers, _verify_for(target)),
                join_timeout=self.timeout + 5.0,
            )
        except (httpx.HTTPError, OSError, ValueError) as error:
            return ToolResult("error", f"HTTP request failed: {error}")

    async def _http_get(self, target, request_headers, verify):
        """Run the whole exchange under one cancellable budget.

        The timeout covers connecting, receiving the response head and consuming
        the body.  Cancelling the task interrupts an in-progress body read, so a
        response that keeps trickling bytes cannot outlive ``self.timeout``.
        """

        try:
            async with asyncio.timeout(self.timeout):
                async with httpx.AsyncClient(
                    follow_redirects=False,
                    timeout=self.timeout,
                    trust_env=False,
                    verify=verify,
                ) as client:
                    async with client.stream("GET", target, headers=request_headers) as response:
                        status = response.status_code
                        content_type = response.headers.get("content-type")
                        body = bytearray()
                        truncated = False
                        async for chunk in response.aiter_bytes():
                            if not chunk:
                                continue
                            remaining = self.max_response_bytes - len(body)
                            if remaining <= 0:
                                truncated = True
                                break
                            body.extend(chunk[:remaining])
                            if len(chunk) > remaining:
                                truncated = True
                                break
                        text = bytes(body).decode(_charset(content_type), errors="replace")
                        payload = {
                            "url": target,
                            "status": status,
                            "content_type": content_type,
                            "content": text,
                            "bytes": len(body),
                            "truncated": truncated,
                        }
                        if not 200 <= status < 300:
                            payload["error"] = (
                                "HTTP redirects are not followed."
                                if 300 <= status < 400
                                else f"HTTP request failed with status {status}."
                            )
                            return ToolResult("error", payload)
                        return ToolResult("success", payload)
        except (TimeoutError, httpx.TimeoutException):
            return ToolResult(
                "error", f"HTTP request timed out after {self.timeout:g} seconds."
            )


def _run_coroutine(factory, *, join_timeout=None):
    """Run one coroutine factory to completion from synchronous code.

    ``asyncio.run`` cannot be used when the calling thread already drives an
    event loop (for example a synchronous extension call made from async code),
    so that case runs the coroutine on a private worker loop and hands the
    outcome back to the blocked caller.  The coroutine itself owns the total
    timeout, leaving the join only as a last-resort guard against a stuck
    teardown.
    """

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())

    outcome = {}

    def worker():
        try:
            outcome["result"] = asyncio.run(factory())
        except BaseException as error:  # forwarded to the blocked caller below
            outcome["error"] = error

    thread = threading.Thread(target=worker, name="http-get-sync", daemon=True)
    thread.start()
    thread.join(join_timeout)
    if thread.is_alive():
        raise TimeoutError("HTTP request did not stop within its timeout budget")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


def _timeout(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError("timeout must be a number")
    timeout = float(value)
    if not 0 < timeout <= HTTP_MAX_TIMEOUT:
        raise ValueError(f"timeout must be positive and at most {HTTP_MAX_TIMEOUT:g} seconds")
    return timeout


def _response_limit(value):
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError("max_response_bytes must be an integer")
    if not 1 <= value <= HTTP_MAX_RESPONSE_BYTES_CAP:
        raise ValueError(
            f"max_response_bytes must be between 1 and {HTTP_MAX_RESPONSE_BYTES_CAP}"
        )
    return value


def _schemes(values):
    if isinstance(values, str):
        values = (values,)
    try:
        items = tuple(values)
    except TypeError as error:
        raise TypeError("allowed_schemes must be an iterable of schemes") from error
    schemes = set()
    for item in items:
        if not isinstance(item, str):
            raise TypeError("allowed schemes must be strings")
        scheme = item.strip().lower()
        if scheme not in {"http", "https"}:
            raise ValueError(f"Unsupported HTTP scheme: {item!r}")
        schemes.add(scheme)
    if not schemes:
        raise ValueError("At least one HTTP scheme must be allowed")
    return frozenset(schemes)


def _host_patterns(values):
    if isinstance(values, str):
        values = (values,)
    try:
        items = tuple(values)
    except TypeError as error:
        raise TypeError("allowed_hosts must be an iterable of host patterns") from error
    return tuple(_host_pattern(item) for item in items)


def _host_pattern(value):
    if not isinstance(value, str):
        raise TypeError("Allowed hosts must be strings")
    raw = value.strip().lower()
    if not raw or any(char in raw for char in "/@?#\\ \t\r\n"):
        raise ValueError(f"Invalid allowed host: {value!r}")
    if raw.count(":") > 1:
        raise ValueError("IPv6 literals are not supported in the HTTP allow scope")
    host, separator, port_text = raw.partition(":")
    if host.startswith("*."):
        suffix = host[2:]
        if "*" in suffix or not _hostname_like(suffix):
            raise ValueError(f"Invalid allowed host wildcard: {value!r}")
    elif "*" in host or not _hostname_like(host):
        raise ValueError(f"Invalid allowed host: {value!r}")
    port = None
    if separator:
        if not port_text.isdigit():
            raise ValueError(f"Invalid allowed port: {value!r}")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError(f"Invalid allowed port: {value!r}")
    return host, port


def _hostname_like(host):
    if not host or len(host) > 253 or host.startswith(".") or host.endswith("."):
        return False
    for label in host.split("."):
        if not label or len(label) > 63 or label.startswith("-") or label.endswith("-"):
            return False
        if not all(char.isascii() and (char.isalnum() or char == "-") for char in label):
            return False
    return True


def _validate_url(value, hosts, schemes):
    if not isinstance(value, str):
        raise TypeError("url must be a string")
    text = value.strip()
    if not text or len(text) > HTTP_MAX_URL_CHARS:
        raise ValueError(f"url must be a non-empty string of at most {HTTP_MAX_URL_CHARS} characters")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise ValueError("url must not contain control characters")
    try:
        parsed = urlsplit(text)
    except ValueError as error:
        raise ValueError("url is not a valid absolute URL") from error
    scheme = parsed.scheme.lower()
    if scheme not in schemes:
        raise ValueError(f"scheme {scheme!r} is not in the explicit allow scope")
    if not parsed.netloc:
        raise ValueError("url must be absolute")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("credentials in URLs are not allowed")
    try:
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ValueError("url contains an invalid host or port") from error
    if not host:
        raise ValueError("url must include a host")
    if not host.isascii():
        raise ValueError("internationalized host names are not supported")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("url contains an invalid port")
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if not _host_allowed(host.lower().rstrip("."), effective_port, hosts):
        raise ValueError("host is outside the explicit allow scope")
    return text


def _host_allowed(host, port, hosts):
    for pattern, allowed_port in hosts:
        if allowed_port is not None and port != allowed_port:
            continue
        if pattern.startswith("*."):
            base = pattern[2:]
            if host != base and host.endswith("." + base):
                return True
        elif host == pattern:
            return True
    return False


def _validate_headers(headers):
    if headers is None:
        return {}
    if not isinstance(headers, dict):
        raise TypeError("headers must be an object or null")
    if len(headers) > HTTP_MAX_HEADERS:
        raise ValueError(f"at most {HTTP_MAX_HEADERS} headers are allowed")
    validated = {}
    for key, value in headers.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise TypeError("header names and values must be strings")
        name = key.strip().lower()
        if name not in ALLOWED_REQUEST_HEADERS:
            raise ValueError(f"header {name!r} is not in the explicit allow list")
        if name in validated:
            raise ValueError(f"header {name!r} is specified more than once")
        cleaned = value.strip()
        if len(cleaned) > HTTP_MAX_HEADER_VALUE_CHARS:
            raise ValueError(f"header {name!r} is too long")
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in cleaned):
            raise ValueError(f"header {name!r} contains control characters")
        validated[name] = cleaned
    return validated


def _charset(content_type):
    if not content_type:
        return "utf-8"
    match = re.search(
        r"(?:^|;)\s*charset\s*=\s*\"?([A-Za-z0-9._:-]+)", content_type, flags=re.IGNORECASE
    )
    if not match:
        return "utf-8"
    try:
        codecs.lookup(match.group(1))
    except LookupError:
        return "utf-8"
    return match.group(1)


def _verify_for(target):
    """Return the TLS verification setting for one validated target.

    TLS is never negotiated for plain ``http``, so an empty context avoids the
    expensive (and on Windows, multi-second) CA store load per request.  HTTPS
    requests share one cached, fully verified context; building it happens
    outside the request budget, never inside it.
    """

    if urlsplit(target).scheme.lower() == "https":
        return _shared_tls_context()
    return False


_TLS_CONTEXT = None
_TLS_CONTEXT_LOCK = threading.Lock()


def _shared_tls_context():
    global _TLS_CONTEXT
    context = _TLS_CONTEXT
    if context is None:
        with _TLS_CONTEXT_LOCK:
            context = _TLS_CONTEXT
            if context is None:
                # ``trust_env=False`` keeps environment CA overrides out of the
                # cached context, matching the per-request ``trust_env=False``.
                context = httpx.create_ssl_context(trust_env=False)
                _TLS_CONTEXT = context
    return context


__all__ = ["HTTP_NAME", "HTTP_SCHEMA", "HttpTool"]

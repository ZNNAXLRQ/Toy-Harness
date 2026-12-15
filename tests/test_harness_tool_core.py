"""Targeted checks for new local tools and the extension registration contract.

All network traffic goes to a loopback fake server owned by the test process.
Process checks use only ``sys.executable -c`` snippets with no side effects.
"""

import asyncio
import gc
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from app.common.model.runtime import ToolResult
from app.tools import http_tool as http_tool_module
from app.tools.extensions import (
    ControlledProcess,
    ExtensionError,
    LocalExtensionRegistry,
    extension_from,
)
from app.tools.http_tool import HttpTool
from app.tools.registry import validate_tool_interfaces
from app.tools.search import FileSearch
from app.tools.workspace import Workspace


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    return Workspace(root)


class _FakeTool:
    schema = {
        "type": "function",
        "function": {
            "name": "fake_tool",
            "description": "Test-only local extension.",
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
                "additionalProperties": False,
            },
        },
    }

    def __init__(self):
        self.calls = []

    def fake_tool(self, value):
        self.calls.append(value)
        return ToolResult("success", value.upper())


class _MismatchedTool:
    schema = {
        "type": "function",
        "function": {
            "name": "mismatched_tool",
            "description": "Schema does not match the callable.",
            "parameters": {
                "type": "object",
                "properties": {
                    "value": {"type": "string"},
                    "extra": {"type": "string"},
                },
                "required": ["value"],
                "additionalProperties": False,
            },
        },
    }

    def mismatched_tool(self, value):
        return ToolResult("success", value)


def test_extension_registration_rejects_duplicates_and_defaults_to_disabled():
    tool = _FakeTool()
    registry = LocalExtensionRegistry()
    registry.register(extension_from(tool))

    assert registry.names == ("fake_tool",)
    assert registry.enabled_names == ()
    assert registry.schemas == []
    assert registry.functions == {}
    assert registry.execute("call", "fake_tool", {"value": "x"}).status == "error"
    assert tool.calls == []

    with pytest.raises(ExtensionError):
        registry.register(extension_from(tool))
    assert registry.names == ("fake_tool",)
    with pytest.raises(ExtensionError):
        registry.get("missing")


def test_extension_registration_requires_explicit_allow_scope():
    tool = _FakeTool()
    allowed = LocalExtensionRegistry(allowed={"fake_tool"})
    allowed.register(extension_from(tool))

    assert [schema["function"]["name"] for schema in allowed.schemas] == ["fake_tool"]
    result = allowed.execute("call", "fake_tool", {"value": "ok"})
    assert result.status == "success"
    assert result.data == "OK"
    assert tool.calls == ["ok"]

    direct = LocalExtensionRegistry()
    direct.register(extension_from(_FakeTool()), enabled=True)
    assert direct.is_enabled("fake_tool")

    with pytest.raises(TypeError):
        direct.register(extension_from(_FakeTool()), enabled="yes")
    with pytest.raises(ExtensionError):
        LocalExtensionRegistry().register(extension_from(_MismatchedTool()))


def test_extension_registry_validates_arguments_and_exports_metadata():
    tool = _FakeTool()
    registry = LocalExtensionRegistry(allowed={"fake_tool"})
    registry.register(extension_from(tool, sensitive=True))

    assert registry.sensitive == frozenset({"fake_tool"})
    assert registry.get("fake_tool").name == "fake_tool"
    for arguments in ({"value": 1}, {"value": "x", "extra": True}, {}, ["value"]):
        assert registry.execute("call", "fake_tool", arguments).status == "error"
    assert tool.calls == []

    exported = registry.export()
    assert exported["sensitive"] == frozenset({"fake_tool"})
    assert validate_tool_interfaces(exported["schemas"], exported["functions"]) == []
    assert registry.execute("call", "unknown_tool", {}).status == "error"


def test_search_is_confined_to_the_requested_workspace_directory(workspace, tmp_path):
    root = workspace.root
    docs = root / "docs"
    docs.mkdir()
    (docs / "a.txt").write_text("alpha needle\nBeta NEEDLE\n", encoding="utf-8")
    (root / "outside.txt").write_text("needle outside the subtree\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "b.txt").write_text("needle\n", encoding="utf-8")

    search = FileSearch(workspace, enabled=True)
    result = search.search_files("needle", "docs")

    assert result.status == "success"
    assert result.data["directory"] == "docs"
    assert {match["path"] for match in result.data["matches"]} == {"a.txt"}
    assert [match["line"] for match in result.data["matches"]] == [1, 2]

    case_sensitive = search.search_files("NEEDLE", "docs", case_sensitive=True)
    assert [match["text"] for match in case_sensitive.data["matches"]] == ["Beta NEEDLE"]

    for directory in ("..", str(outside), "missing", "docs/a.txt"):
        assert search.search_files("needle", directory).status == "error"


def test_search_bounds_results_and_skips_binary_and_oversized_files(workspace):
    root = workspace.root
    (root / "many.txt").write_text(
        "\n".join(f"needle {index}" for index in range(20)) + "\n", encoding="utf-8"
    )
    (root / "binary.bin").write_bytes(b"needle\x00hidden")
    (root / "big.txt").write_text("needle " + "x" * 500, encoding="utf-8")

    search = FileSearch(workspace, enabled=True, max_results=3, max_file_bytes=300)
    result = search.search_files("needle")

    assert result.status == "success"
    assert len(result.data["matches"]) == 3
    assert result.data["truncated"] is True
    assert {match["path"] for match in result.data["matches"]} == {"many.txt"}
    assert result.data["scanned_files"] == 3


def test_search_never_follows_links(workspace, tmp_path):
    target = tmp_path / "secret.txt"
    target.write_text("needle secret\n", encoding="utf-8")
    try:
        (workspace.root / "secret.txt").symlink_to(target)
    except OSError as error:
        pytest.skip(f"Symlink creation unavailable: {error}")

    result = FileSearch(workspace, enabled=True).search_files("needle")
    assert result.status == "success"
    assert result.data["matches"] == []
    assert result.data["skipped_files"] >= 1


def test_search_skips_reparse_points_without_link_privilege(workspace):
    (workspace.root / "reparse.txt").write_text("needle\n", encoding="utf-8")
    with patch(
        "app.tools.workspace.linked",
        side_effect=lambda path: path.name == "reparse.txt",
    ):
        result = FileSearch(workspace, enabled=True).search_files("needle")
    assert result.status == "success"
    assert result.data["matches"] == []
    assert result.data["skipped_files"] >= 1


def test_search_is_disabled_by_default_and_validates_argument_types(workspace):
    assert FileSearch(workspace).search_files("needle").status == "error"

    search = FileSearch(workspace, enabled=True)
    invalid = (
        {"query": 1},
        {"query": ""},
        {"query": "x", "directory": 1},
        {"query": "x", "case_sensitive": "yes"},
        {"query": "x", "max_results": 0},
        {"query": "x", "max_results": True},
    )
    for arguments in invalid:
        assert search.search_files(**arguments).status == "error"

    for arguments in (
        {"enabled": "yes"},
        {"max_results": 0},
        {"max_file_bytes": 0},
        {"max_files": 0},
        {"max_output_chars": 0},
    ):
        with pytest.raises((TypeError, ValueError)):
            FileSearch(workspace, **arguments)


def test_search_participates_in_extension_registry(workspace):
    (workspace.root / "note.txt").write_text("needle\n", encoding="utf-8")
    tool = FileSearch(workspace, enabled=True)

    disabled = LocalExtensionRegistry()
    disabled.register(extension_from(tool))
    assert disabled.schemas == []
    assert disabled.execute("call", "search_files", {"query": "needle"}).status == "error"

    allowed = LocalExtensionRegistry(allowed={"search_files"})
    allowed.register(extension_from(tool))
    result = allowed.execute("call", "search_files", {"query": "needle"})
    assert result.status == "success"
    assert result.data["matches"][0]["path"] == "note.txt"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        if self.path == "/slow":
            time.sleep(0.6)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.end_headers()
            return
        if self.path == "/drip":
            self._write_drip()
            return
        status = 500 if self.path == "/fail" else 200
        if self.path == "/large":
            body = b"x" * 4096
        elif self.path == "/fail":
            body = b"boom"
        else:
            body = b"hello world"
        try:
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # The client may close its side first on timeout or output truncation.
            pass

    def _write_drip(self):
        """Send one byte per interval so the whole transfer outlives the timeout."""

        body = b"hello-drip-yes"
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            for byte in body:
                self.wfile.write(bytes((byte,)))
                self.wfile.flush()
                self.server.drip_sent += 1
                time.sleep(0.075)
        except OSError:
            # The client cancels the exchange once its total budget is spent.
            pass
        finally:
            self.server.drip_finished.set()

    def log_message(self, *args):
        pass


@pytest.fixture()
def http_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.requests = []
    server.drip_finished = threading.Event()
    server.drip_sent = 0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _http_tool(server, **overrides):
    options = {
        "allowed_schemes": ("http",),
        "timeout": 1.0,
        "max_response_bytes": 64,
        "enabled": True,
    }
    options.update(overrides)
    return HttpTool(("127.0.0.1",), **options)


class _BlockedResolver:
    """System resolver stand-in that a task cancellation cannot interrupt.

    ``socket.getaddrinfo`` runs on a worker thread, so a time budget has to be
    enforced by the caller instead of by unwinding the lookup.
    """

    def __init__(self, address):
        self.address = address
        self.started = threading.Event()
        self.released = threading.Event()
        self.calls = 0

    def __call__(self, host, port, *args, **kwargs):
        self.calls += 1
        self.started.set()
        if not self.released.wait(5):
            raise AssertionError("the fake resolver was never released")
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (self.address, port),
            )
        ]


def test_http_is_disabled_by_default_and_rejects_out_of_scope_requests(http_server):
    port = http_server.server_address[1]
    assert HttpTool().http_get(f"http://127.0.0.1:{port}/ok").status == "error"

    tool = _http_tool(http_server)
    invalid_urls = (
        f"http://localhost:{port}/ok",
        f"https://127.0.0.1:{port}/ok",
        f"ftp://127.0.0.1:{port}/ok",
        f"http://user:pass@127.0.0.1:{port}/ok",
        "http://127.0.0.1:0/ok",
        "not-a-url",
    )
    for url in invalid_urls:
        assert tool.http_get(url).status == "error"
    assert tool.http_get(123).status == "error"
    assert tool.http_get(f"http://127.0.0.1:{port}/ok", headers=["accept"]).status == "error"
    assert tool.http_get(
        f"http://127.0.0.1:{port}/ok", headers={"authorization": "secret"}
    ).status == "error"
    assert http_server.requests == []

    result = tool.http_get(
        f"http://127.0.0.1:{port}/ok", headers={"User-Agent": "toy-harness"}
    )
    assert result.status == "success"
    assert result.data["status"] == 200
    assert result.data["content"] == "hello world"
    assert result.data["truncated"] is False
    assert http_server.requests == ["/ok"]


def test_http_allow_scope_honors_ports_and_requires_explicit_configuration(http_server):
    port = http_server.server_address[1]
    exact = HttpTool(
        (f"127.0.0.1:{port}",), allowed_schemes=("http",), enabled=True
    )
    assert exact.http_get(f"http://127.0.0.1:{port}/ok").status == "success"

    wrong_port = HttpTool(("127.0.0.1:1",), allowed_schemes=("http",), enabled=True)
    assert wrong_port.http_get(f"http://127.0.0.1:{port}/ok").status == "error"

    with pytest.raises(ValueError):
        HttpTool(enabled=True)
    for hosts in (("http://127.0.0.1",), ("*",), ("127.0.0.1:99999",), (1,)):
        with pytest.raises((TypeError, ValueError)):
            HttpTool(hosts, enabled=True)
    for timeout in (0, -1, float("inf"), float("nan"), "1"):
        with pytest.raises((TypeError, ValueError)):
            HttpTool(("127.0.0.1",), timeout=timeout)
    for size in (0, -1, True, 2 * 1024 * 1024):
        with pytest.raises((TypeError, ValueError)):
            HttpTool(("127.0.0.1",), max_response_bytes=size)


def test_http_participates_in_extension_registry(http_server):
    port = http_server.server_address[1]
    tool = _http_tool(http_server)
    arguments = {"url": f"http://127.0.0.1:{port}/ok"}

    disabled = LocalExtensionRegistry()
    disabled.register(extension_from(tool, sensitive=True))
    assert disabled.schemas == []
    assert disabled.execute("call", "http_get", arguments).status == "error"

    allowed = LocalExtensionRegistry(allowed={"http_get"})
    allowed.register(extension_from(tool, sensitive=True))
    result = allowed.execute("call", "http_get", arguments)
    assert result.status == "success"
    assert result.data["content"] == "hello world"
    assert allowed.sensitive == frozenset({"http_get"})


def test_http_timeout_and_bounded_response(http_server):
    port = http_server.server_address[1]
    tool = _http_tool(http_server, timeout=0.15, max_response_bytes=32)

    timed = tool.http_get(f"http://127.0.0.1:{port}/slow")
    assert timed.status == "error"
    assert "timed out" in timed.data

    streamed_tool = _http_tool(http_server, timeout=0.3)
    http_server.drip_finished.clear()
    http_server.drip_sent = 0
    started = time.monotonic()
    streamed = streamed_tool.http_get(f"http://127.0.0.1:{port}/drip")
    elapsed = time.monotonic() - started
    assert streamed.status == "error"
    assert "timed out" in streamed.data
    # The complete drip lasts over a second; the tool must surrender long before
    # the last byte is written instead of only bounding the response head.
    assert elapsed < 0.9
    assert http_server.drip_sent < 14
    assert http_server.drip_finished.is_set() is False
    http_server.drip_finished.wait(3)

    large = tool.http_get(f"http://127.0.0.1:{port}/large")
    assert large.status == "success"
    assert large.data["status"] == 200
    assert large.data["truncated"] is True
    assert len(large.data["content"].encode("utf-8")) <= 32

    failed = tool.http_get(f"http://127.0.0.1:{port}/fail")
    assert failed.status == "error"
    assert failed.data["status"] == 500
    assert failed.data["content"] == "boom"

    redirect = tool.http_get(f"http://127.0.0.1:{port}/redirect")
    assert redirect.status == "error"
    assert "redirect" in redirect.data["error"].lower()


def test_https_tls_context_ignores_environment_ca_configuration(tmp_path):
    missing_file = tmp_path / "missing-ca.pem"
    missing_dir = tmp_path / "missing-ca-dir"
    with (
        patch.object(http_tool_module, "_TLS_CONTEXT", None),
        patch.dict(
            os.environ,
            {"SSL_CERT_FILE": str(missing_file), "SSL_CERT_DIR": str(missing_dir)},
        ),
    ):
        first = http_tool_module._shared_tls_context()
        second = http_tool_module._shared_tls_context()
        reused = http_tool_module._verify_for("https://example.invalid/")
        other = http_tool_module._verify_for("https://other.invalid/")

    assert first is second is reused is other
    assert isinstance(first, ssl.SSLContext)
    assert first.verify_mode == ssl.CERT_REQUIRED
    assert first.check_hostname is True
    assert not missing_file.exists()


async def test_http_registry_execute_works_inside_a_running_loop(http_server):
    port = http_server.server_address[1]
    tool = _http_tool(http_server)
    registry = LocalExtensionRegistry(allowed={"http_get"})
    registry.register(extension_from(tool))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = registry.execute(
            "review", "http_get", {"url": f"http://127.0.0.1:{port}/ok"}
        )
        gc.collect()
        # The surrounding loop stays usable after the blocking sync call returns.
        await asyncio.sleep(0)

    assert result.status == "success"
    assert result.data["content"] == "hello world"
    assert http_server.requests == ["/ok"]
    unawaited = [
        str(item.message) for item in caught if "never awaited" in str(item.message)
    ]
    assert unawaited == []


def test_http_sync_call_stops_at_the_deadline_while_dns_is_blocked(http_server):
    port = http_server.server_address[1]
    resolver = _BlockedResolver("127.0.0.1")
    tool = HttpTool(
        ("blocked.invalid",), allowed_schemes=("http",), timeout=0.2, enabled=True
    )

    with patch("socket.getaddrinfo", resolver):
        started = time.monotonic()
        result = tool.http_get(f"http://blocked.invalid:{port}/ok")
        elapsed = time.monotonic() - started

        assert result.status == "error"
        assert "timed out" in result.data
        assert resolver.started.wait(1), "the fake resolver never ran"
        # The lookup is still blocked, so the caller must have given up on its
        # own monotonic deadline instead of waiting for resolver teardown.
        assert resolver.released.is_set() is False
        assert elapsed < 0.9

    resolver.released.set()
    # The late resolver answer must not start a request after the deadline.
    time.sleep(0.3)
    assert http_server.requests == []


_DNS_EXIT_SCRIPT = """
import socket
import time

from app.tools.http_tool import HttpTool


def fake_getaddrinfo(host, port, *args, **kwargs):
    time.sleep(2.5)
    raise socket.gaierror("fake resolver failure")


socket.getaddrinfo = fake_getaddrinfo
tool = HttpTool(
    ("review.invalid",), allowed_schemes=("http",), timeout=0.15, enabled=True
)
started = time.monotonic()
result = tool.http_get("http://review.invalid/")
print(f"{result.status} {result.data} {time.monotonic() - started:.3f}", flush=True)
"""


def test_expired_dns_lookup_does_not_block_process_exit():
    process = subprocess.Popen(
        [sys.executable, "-c", _DNS_EXIT_SCRIPT],
        cwd=str(Path(__file__).resolve().parents[1]),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = process.stdout.readline()
        returned = time.monotonic()
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            pytest.fail("the process kept waiting for the expired name lookup")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        stderr = process.stderr.read()
        process.stdout.close()
        process.stderr.close()

    after_return = time.monotonic() - returned
    assert "timed out" in line.lower(), (line, stderr)
    assert process.returncode == 0, (line, stderr)
    # The fake lookup blocks for 2.5 seconds, so exiting well before that proves
    # the expired lookup was not joined during interpreter shutdown.
    assert after_return < 1.0, (line, stderr)


async def test_http_registry_call_in_a_running_loop_stops_at_the_deadline(http_server):
    port = http_server.server_address[1]
    resolver = _BlockedResolver("127.0.0.1")
    tool = HttpTool(
        ("blocked.invalid",), allowed_schemes=("http",), timeout=0.2, enabled=True
    )
    registry = LocalExtensionRegistry(allowed={"http_get"})
    registry.register(extension_from(tool))

    with patch("socket.getaddrinfo", resolver):
        started = time.monotonic()
        result = registry.execute(
            "review", "http_get", {"url": f"http://blocked.invalid:{port}/ok"}
        )
        elapsed = time.monotonic() - started

        assert result.status == "error"
        assert "timed out" in result.data
        assert resolver.started.wait(1), "the fake resolver never ran"
        assert resolver.released.is_set() is False
        assert elapsed < 0.9
        # The surrounding loop keeps running after the blocking sync call.
        await asyncio.sleep(0)
        assert http_server.requests == []

    resolver.released.set()
    await asyncio.sleep(0.3)
    assert http_server.requests == []


def test_controlled_process_is_unavailable_without_an_allow_list(workspace):
    process = ControlledProcess(workspace)
    with patch(
        "app.tools.extensions.subprocess.Popen",
        side_effect=AssertionError("a denied process was started"),
    ):
        denied = process.execute_command([sys.executable, "-c", "print(1)"])
    assert denied.status == "error"
    assert "disabled" in denied.data["stderr"]

    guarded = ControlledProcess(workspace, allowed_commands={sys.executable})
    with patch(
        "app.tools.extensions.subprocess.Popen",
        side_effect=AssertionError("a non-allowed process was started"),
    ):
        blocked = guarded.execute_command(["definitely-not-allowed"])
    assert blocked.status == "error"
    assert "not allowed" in blocked.data["stderr"]

    for arguments in (
        {"allowed_commands": "python"},
        {"allowed_commands": [1]},
        {"allowed_commands": [""]},
        {"max_output_bytes": 0},
        {"max_output_bytes": True},
        {"max_output_bytes": 2 * 1024 * 1024},
    ):
        with pytest.raises((TypeError, ValueError)):
            ControlledProcess(workspace, **arguments)
    with pytest.raises(ValueError):
        ControlledProcess(workspace, timeout=0)


def test_controlled_process_timeout_and_output_limits(workspace):
    process = ControlledProcess(
        workspace,
        allowed_commands={sys.executable},
        timeout=0.5,
        max_output_bytes=256,
    )

    timed = process.execute_command(
        [sys.executable, "-c", "import time; print('partial', flush=True); time.sleep(3)"]
    )
    assert timed.status == "error"
    assert timed.data["returncode"] is None
    assert "partial" in timed.data["stdout"]
    assert "timed out" in timed.data["error"]

    limited = process.execute_command([sys.executable, "-c", "print('x' * 5000)"])
    assert limited.status == "error"
    assert limited.data["truncated"] is True
    assert len(limited.data["stdout"]) <= 256
    assert "exceeded" in limited.data["error"]

    okay = process.execute_command([sys.executable, "-c", "print('ok')"])
    assert okay.status == "success"
    assert okay.data["stdout"] == "ok\n"
    assert okay.data["truncated"] is False


def test_controlled_process_reuses_workspace_python_runner(workspace):
    script = workspace.root / "script.py"
    script.write_text("import sys; print('ran', sys.argv[1])\n", encoding="utf-8")
    process = ControlledProcess(workspace, allowed_commands={sys.executable})

    result = process.run_python("script.py", ["arg"])
    assert result.status == "success"
    assert result.data["stdout"] == "ran arg\n"
    assert process.run_python("../outside.py").status == "error"

    cwd = process.execute_command([sys.executable, "-c", "import os; print(os.getcwd())"])
    assert cwd.status == "success"
    assert Path(cwd.data["stdout"].strip()).resolve() == workspace.root


def test_controlled_process_participates_in_extension_registry(workspace):
    process = ControlledProcess(workspace, allowed_commands={sys.executable})
    arguments = {"command": [sys.executable, "-c", "print('ok')"]}

    disabled = LocalExtensionRegistry()
    disabled.register(extension_from(process, sensitive=True))
    assert disabled.schemas == []
    assert disabled.execute("call", "execute_command", arguments).status == "error"

    allowed = LocalExtensionRegistry(allowed={"execute_command"})
    allowed.register(extension_from(process, sensitive=True))
    result = allowed.execute("call", "execute_command", arguments)
    assert result.status == "success"
    assert result.data["stdout"] == "ok\n"
    assert allowed.sensitive == frozenset({"execute_command"})




"""Managed tool catalog, permission, approval, timeout and audit checks.

HTTP traffic stays on a loopback server owned by the test process; process
checks use only ``sys.executable -c`` snippets with no side effects outside the
temporary workspace.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.common.model.runtime import ModelResponse, ToolCall, ToolResult
from app.core.provider import FakeProvider
from app.tools.extensions import ControlledProcess
from app.tools.file_write import FileWrite
from app.tools.workspace import Workspace
from app.web.api import create_app
from app.web.runtime import ReadOnlyTools
from app.web.subagents import DELEGATE_TOOL

BASE_URL = "http://127.0.0.1:8080"


def tool_call(name, arguments, call_id="call-1"):
    return ToolCall(call_id, name, json.dumps(arguments))


def client_for(workspace, provider_factory, tool_config=None):
    return TestClient(
        create_app(workspace, offline=True, fake_provider_factory=provider_factory,
                   tool_config=tool_config),
        base_url=BASE_URL,
    )


def directory_by_name(client):
    return {item["schema"]["function"]["name"]: item
            for item in client.get("/api/tools").json()["tools"]}


def approvals_and_resume(client, session_id, body, decision, *, actor="reviewer"):
    approval = body["pending_approval"]
    run_id = body["result"]["run_id"]
    decided = client.post(
        f"/api/sessions/{session_id}/approvals/{approval['id']}",
        json={"decision": decision, "actor": actor},
    )
    assert decided.status_code == 200
    resumed = client.post(f"/api/runs/{run_id}/resume", json={"approval_id": approval["id"]})
    return approval, resumed


def shell_config(*, timeout=1.0, extra=None):
    config = {
        "shell": {
            "enabled": True,
            "allowed_commands": [sys.executable],
            "timeout": timeout,
            "max_output_bytes": 4096,
        },
    }
    if extra:
        config.update(extra)
    return config


class _FakeExtensionTool:
    schema = {
        "type": "function",
        "function": {
            "name": "local_echo",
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

    def local_echo(self, value):
        self.calls.append(value)
        return ToolResult("success", value.upper())


def test_disabled_managed_tools_are_not_published_or_dispatched(tmp_path):
    marker = tmp_path / "must-not-exist.txt"
    provider = FakeProvider([ModelResponse(content="provider answer")])
    with client_for(tmp_path, lambda: provider) as client:
        tools = directory_by_name(client)
        for name in ("execute_command", "run_python", "http_get"):
            item = tools[name]
            assert item["selectable"] is False
            assert item["server_enabled"] is False
            assert item["enabled"] is False
            assert item["approval_required"] is True
            assert item["delegatable"] is False
        assert tools["search_files"]["selectable"] is True
        assert tools["search_files"]["server_enabled"] is True
        assert tools["search_files"]["approval_required"] is False
        assert tools["search_files"]["delegatable"] is True
        managed = client.get("/api/runtime").json()["capabilities"]["managed_tools"]
        assert managed["shell"]["configured"] is False
        assert managed["shell"]["available"] is False
        assert managed["http"]["available"] is False
        assert managed["search"]["available"] is True

        for selected in (["execute_command"], ["run_python"], ["http_get"]):
            rejected = client.post("/api/runs", json={"prompt": "run", "tools": selected})
            assert rejected.status_code == 422
            assert rejected.json() == {"error": "invalid_request"}
        published = client.post("/api/runs", json={"prompt": "hello"})
        assert published.status_code == 200
        assert {spec["function"]["name"] for spec in provider.requests[0]["tools"]} == {
            "read_file", "list_files"}
        assert not marker.exists()

    tools_view = ReadOnlyTools(tmp_path)
    with patch("app.tools.extensions.subprocess.Popen",
               side_effect=AssertionError("disabled process was started")):
        denied = tools_view.execute(
            "call-shell", "execute_command",
            {"command": [sys.executable, "-c", "print('bad')"]},
        )
    assert denied.status == "denied"
    denied_http = tools_view.execute(
        "call-http", "http_get", {"url": "http://127.0.0.1:1/ok"})
    assert denied_http.status == "denied"


def test_local_env_configuration_enables_managed_capabilities(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_TOOL_SHELL_ENABLED", "true")
    monkeypatch.setenv("HARNESS_TOOL_SHELL_ALLOWED_COMMANDS", json.dumps([sys.executable]))
    monkeypatch.setenv("HARNESS_TOOL_HTTP_ENABLED", "true")
    monkeypatch.setenv("HARNESS_TOOL_HTTP_ALLOWED_HOSTS", json.dumps(["127.0.0.1:8080"]))
    monkeypatch.setenv("HARNESS_TOOL_HTTP_ALLOWED_SCHEMES", json.dumps(["http"]))
    provider = FakeProvider([ModelResponse(content="ok")])
    with client_for(tmp_path, lambda: provider) as client:
        tools = directory_by_name(client)
        assert tools["execute_command"]["selectable"] is True
        assert tools["execute_command"]["server_enabled"] is True
        assert tools["http_get"]["selectable"] is True
        assert tools["http_get"]["server_enabled"] is True
        managed = client.get("/api/runtime").json()["capabilities"]["managed_tools"]
        assert managed["shell"]["available"] is True
        assert managed["http"]["available"] is True
        assert managed["http"]["allowed_hosts"] == ["127.0.0.1:8080"]


def test_server_http_hosts_keep_ports_when_env_uses_unix_pathsep(tmp_path, monkeypatch):
    from app.tools.http_tool import HttpTool, _host_allowed, _validate_url
    from app.tools.registry import load_tool_config

    monkeypatch.setattr(os, "pathsep", ":")
    monkeypatch.setenv("HARNESS_TOOL_HTTP_ENABLED", "true")
    monkeypatch.setenv("HARNESS_TOOL_HTTP_ALLOWED_SCHEMES", "http")
    monkeypatch.setenv("HARNESS_TOOL_HTTP_ALLOWED_HOSTS", "127.0.0.1:8080,localhost:9090")
    separated = load_tool_config()
    assert separated.http_allowed_hosts == ("127.0.0.1:8080", "localhost:9090")

    monkeypatch.setenv("HARNESS_TOOL_HTTP_ALLOWED_HOSTS", "127.0.0.1:8080")
    config = load_tool_config()
    assert config.http_allowed_hosts == ("127.0.0.1:8080",)
    http = HttpTool(config.http_allowed_hosts, allowed_schemes=config.http_allowed_schemes,
                    enabled=True)
    assert _host_allowed("127.0.0.1", 8080, http.allowed_hosts) is True
    assert _host_allowed("127.0.0.1", 8081, http.allowed_hosts) is False
    assert _validate_url("http://127.0.0.1:8080/ok", http.allowed_hosts,
                         http.allowed_schemes) == "http://127.0.0.1:8080/ok"
    with pytest.raises(ValueError):
        _validate_url("http://127.0.0.1:8081/ok", http.allowed_hosts, http.allowed_schemes)

    provider = FakeProvider([ModelResponse(content="ok")])
    with client_for(tmp_path, lambda: provider) as client:
        tools = directory_by_name(client)
        assert tools["http_get"]["selectable"] is True
        assert tools["http_get"]["server_enabled"] is True
        managed = client.get("/api/runtime").json()["capabilities"]["managed_tools"]
        assert managed["http"]["allowed_hosts"] == ["127.0.0.1:8080"]


@pytest.fixture
def system_program():
    program = shutil.which("where.exe" if os.name == "nt" else "true")
    assert program is not None
    return program


def test_shell_reuses_the_single_verified_path_for_dispatch(tmp_path, system_program):
    approved = tmp_path / ("approved.exe" if os.name == "nt" else "approved")
    shutil.copy2(system_program, approved)
    approved_path = str(approved.resolve())
    other_path = os.path.realpath(system_program)
    process = ControlledProcess(Workspace(tmp_path), allowed_commands=[approved.name])

    expected = ToolResult("success", {})
    with (
        patch("app.tools.extensions._canonical_path", side_effect=[approved_path, other_path]) as resolve,
        patch.object(process, "_run_bounded", return_value=expected) as launch,
    ):
        assert process.execute_command([approved.name, "argument"]) is expected
        resolve.assert_called_once_with(approved.name, process.workspace.root)
        launch.assert_called_once_with([approved_path, "argument"])

    with (
        patch("app.tools.extensions._canonical_path", return_value=other_path) as resolve,
        patch.object(process, "_run_bounded") as launch,
    ):
        result = process.execute_command([approved.name])
        assert result.status == "error"
        assert "not allowed" in result.data["stderr"]
        resolve.assert_called_once_with(approved.name, process.workspace.root)
        launch.assert_not_called()


def test_shell_launches_only_the_canonical_allow_listed_program(tmp_path):
    missing = tmp_path / "cmd.exe"
    config = shell_config(timeout=2.0)
    config["shell"]["allowed_commands"].append(str(missing))
    view = ReadOnlyTools(tmp_path, ["execute_command"], config=config)
    with patch("app.tools.extensions.subprocess.Popen",
               side_effect=AssertionError("unauthorized program was started")) as launch:
        for index, (command, message) in enumerate((
            (["cmd.exe", "/c", "echo", "catalog-review"], "does not exist"),
            (["echo", "catalog-review"], "not allowed"),
        )):
            call_id = f"missing-program-{index}"
            view.approve_call(call_id)
            result = view.execute(call_id, "execute_command", {"command": command})
            assert result.status == "error"
            assert result.data["returncode"] is None
            assert message in result.data["stderr"]
        launch.assert_not_called()
    assert not missing.exists()

    real_popen = subprocess.Popen
    launched = []

    def spy(command, *args, **kwargs):
        launched.append(list(command))
        return real_popen(command, *args, **kwargs)

    allowed = ReadOnlyTools(tmp_path, ["execute_command"], config=shell_config())
    allowed.approve_call("real-program")
    with patch("app.tools.extensions.subprocess.Popen", side_effect=spy):
        result = allowed.execute(
            "real-program", "execute_command",
            {"command": [sys.executable, "-c", "print('ok')"]},
        )
    assert result.status == "success"
    assert result.data["stdout"] == "ok\n"
    assert launched and len(launched[0]) == 3
    assert os.path.normcase(launched[0][0]) == os.path.normcase(
        os.path.realpath(sys.executable))


def test_shell_approval_never_launches_bare_name_for_missing_program(tmp_path):
    missing = tmp_path / "cmd.exe"
    config = shell_config(timeout=2.0)
    config["shell"]["allowed_commands"].append(str(missing))
    provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            "execute_command",
            {"command": ["cmd.exe", "/c", "echo", "catalog-review"]},
            "missing-cmd")], finish_reason="tool_calls"),
        ModelResponse(content="rejected"),
    ])
    with client_for(tmp_path, lambda: provider, config) as client:
        started = client.post("/api/runs", json={
            "prompt": "run command", "tools": ["execute_command"],
            "session_id": "shell-missing"})
        assert started.status_code == 200
        body = started.json()
        assert body["run_status"] == "waiting_approval"
        with patch("app.tools.extensions.subprocess.Popen",
                   side_effect=AssertionError("unauthorized program was started")):
            approval, resumed = approvals_and_resume(
                client, "shell-missing", body, "approved")
        assert resumed.status_code == 200
        assert resumed.json()["result"]["response"] == "rejected"
        tool_message = json.loads(provider.requests[1]["messages"][-1]["content"])
        assert tool_message["status"] == "error"
        assert "does not exist" in tool_message["result"]["stderr"]
        assert not missing.exists()


@pytest.mark.parametrize("program_kind", [
    "missing",
    pytest.param("empty-exe", marks=pytest.mark.skipif(os.name != "nt", reason="Windows image check")),
    pytest.param("invalid-exe", marks=pytest.mark.skipif(os.name != "nt", reason="Windows image check")),
    pytest.param("no-execute", marks=pytest.mark.skipif(os.name != "posix", reason="POSIX execute permission")),
])
def test_shell_is_unavailable_when_no_allowed_program_is_executable(tmp_path, program_kind):
    program = tmp_path / f"{program_kind}.exe"
    if program_kind == "empty-exe":
        program.touch()
    elif program_kind == "invalid-exe":
        program.write_bytes(b"not an executable image")
    elif program_kind == "no-execute":
        program.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
        program.chmod(0o644)
    config = shell_config()
    config["shell"]["allowed_commands"] = [str(program)]
    provider = FakeProvider([ModelResponse(content="ok")])
    with (
        patch("app.tools.extensions.subprocess.Popen") as launch,
        client_for(tmp_path, lambda: provider, config) as client,
    ):
        tools = directory_by_name(client)
        for name in ("execute_command", "run_python"):
            assert tools[name]["server_enabled"] is False
            assert tools[name]["selectable"] is False
            assert tools[name]["enabled"] is False
            rejected = client.post("/api/runs", json={"prompt": "run", "tools": [name]})
            assert rejected.status_code == 422
            assert rejected.json() == {"error": "invalid_request"}
        assert provider.requests == []
        shell = client.get("/api/runtime").json()["capabilities"]["managed_tools"]["shell"]
        assert shell["configured"] is True
        assert shell["available"] is False

        published = client.post("/api/runs", json={"prompt": "hello"})
        assert published.status_code == 200
        assert {spec["function"]["name"] for spec in provider.requests[0]["tools"]} == {
            "read_file", "list_files"}
        launch.assert_not_called()

    if program_kind != "missing":
        process = ControlledProcess(Workspace(tmp_path), allowed_commands=[str(program)])
        with patch.object(process, "_run_bounded") as dispatch:
            result = process.execute_command([str(program)])
            assert result.status == "error"
            assert "not executable" in result.data["stderr"]
            dispatch.assert_not_called()


def test_run_python_is_selectable_only_when_interpreter_is_authorized(tmp_path, system_program):
    config = {"shell": {
        "enabled": True,
        "allowed_commands": [system_program],
        "timeout": 2.0,
        "max_output_bytes": 4096,
    }}
    provider = FakeProvider([ModelResponse(content="ok")])
    with client_for(tmp_path, lambda: provider, config) as client:
        tools = directory_by_name(client)
        assert tools["execute_command"]["selectable"] is True
        assert tools["execute_command"]["server_enabled"] is True
        assert tools["run_python"]["selectable"] is False
        assert tools["run_python"]["server_enabled"] is False
        assert tools["run_python"]["enabled"] is False
        rejected = client.post("/api/runs", json={
            "prompt": "run python", "tools": ["run_python"]})
        assert rejected.status_code == 422
        assert rejected.json() == {"error": "invalid_request"}
        assert provider.requests == []
        allowed_run = client.post("/api/runs", json={
            "prompt": "run command", "tools": ["execute_command"]})
        assert allowed_run.status_code == 200
        names = {spec["function"]["name"] for spec in provider.requests[0]["tools"]}
        assert names == {"execute_command"}
        assert "run_python" not in names

    interpreter = FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            "run_python", {"file_path": "sample.py"}, "python-1")],
            finish_reason="tool_calls"),
        ModelResponse(content="must wait"),
    ])
    with client_for(tmp_path, lambda: interpreter, shell_config()) as client:
        tools = directory_by_name(client)
        assert tools["run_python"]["selectable"] is True
        assert tools["run_python"]["server_enabled"] is True
        assert tools["run_python"]["approval_required"] is True
        started = client.post("/api/runs", json={
            "prompt": "run python", "tools": ["run_python"],
            "session_id": "python-approve"})
        assert started.status_code == 200
        body = started.json()
        assert body["run_status"] == "waiting_approval"
        assert body["pending_approval"]["tool_name"] == "run_python"
        assert {spec["function"]["name"] for spec in interpreter.requests[0]["tools"]} == {
            "run_python"}


def test_shell_is_published_only_when_configured_and_requires_approval(tmp_path):
    marker = tmp_path / "approved.txt"
    provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            "execute_command",
            {"command": [sys.executable, "-c",
                         "from pathlib import Path; print('shell-ok'); "
                         f"Path({str(marker)!r}).write_text('approved')"]},
            "shell-1")], finish_reason="tool_calls"),
        ModelResponse(content="shell finished"),
    ])
    with client_for(tmp_path, lambda: provider, shell_config()) as client:
        tools = directory_by_name(client)
        for name in ("execute_command", "run_python"):
            assert tools[name]["selectable"] is True
            assert tools[name]["server_enabled"] is True
            assert tools[name]["approval_required"] is True
            assert tools[name]["delegatable"] is True
        managed = client.get("/api/runtime").json()["capabilities"]["managed_tools"]
        assert managed["shell"]["available"] is True
        assert managed["shell"]["allowed_commands"] == [sys.executable]

        started = client.post("/api/runs", json={
            "prompt": "run a command", "tools": ["execute_command"],
            "session_id": "shell-approve"})
        assert started.status_code == 200
        body = started.json()
        assert body["run_status"] == "waiting_approval"
        assert body["pending_approval"]["tool_name"] == "execute_command"
        assert not marker.exists()
        assert [event["kind"] for event in body["events"]] == [
            "user_query", "model_response", "approval_required"]
        assert {spec["function"]["name"] for spec in provider.requests[0]["tools"]} == {
            "execute_command"}

        approval, resumed = approvals_and_resume(
            client, "shell-approve", body, "approved")
        assert resumed.status_code == 200
        completed = resumed.json()
        assert completed["result"]["success"] is True
        assert completed["result"]["response"] == "shell finished"
        assert marker.read_text(encoding="utf-8") == "approved"
        assert any(event.get("name") == "execute_command" and event.get("status") == "success"
                   for event in completed["events"])
        assert "shell-ok" in provider.requests[1]["messages"][-1]["content"]
        audits = client.get("/api/audit?session_id=shell-approve").json()["audits"]
        assert len(audits) == 1
        assert audits[0]["action"] == "approval_decided"
        assert audits[0]["actor"] == "reviewer"
        detail = json.loads(audits[0]["detail"])
        assert detail["approval_id"] == approval["id"]
        assert detail["call_id"].endswith(":" + approval["call_id"])
        assert detail["decision"] == "approved"


def test_denied_shell_is_not_dispatched_and_is_audited(tmp_path):
    marker = tmp_path / "denied.txt"
    provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            "execute_command",
            {"command": [sys.executable, "-c",
                         f"from pathlib import Path; Path({str(marker)!r}).write_text('bad')"]},
            "shell-deny")], finish_reason="tool_calls"),
        ModelResponse(content="must not run"),
    ])
    with client_for(tmp_path, lambda: provider, shell_config()) as client:
        started = client.post("/api/runs", json={
            "prompt": "run a command", "tools": ["execute_command"],
            "session_id": "shell-deny"})
        body = started.json()
        approval, resumed = approvals_and_resume(
            client, "shell-deny", body, "denied")
        assert resumed.status_code == 403
        assert resumed.json()["result"]["error"] == "tool_denied"
        assert not marker.exists()
        assert len(provider.requests) == 1
        audits = client.get("/api/audit?session_id=shell-deny").json()["audits"]
        assert len(audits) == 1
        detail = json.loads(audits[0]["detail"])
        assert detail["approval_id"] == approval["id"]
        assert detail["decision"] == "denied"


def test_shell_timeout_is_bounded_and_reported(tmp_path):
    provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            "execute_command",
            {"command": [sys.executable, "-c",
                         "import time; print('partial', flush=True); time.sleep(4)"]},
            "shell-timeout")], finish_reason="tool_calls"),
        ModelResponse(content="handled timeout"),
    ])
    started_at = time.monotonic()
    with client_for(tmp_path, lambda: provider, shell_config(timeout=0.4)) as client:
        started = client.post("/api/runs", json={
            "prompt": "run long", "tools": ["execute_command"],
            "session_id": "shell-timeout"})
        body = started.json()
        approval, resumed = approvals_and_resume(
            client, "shell-timeout", body, "approved")
        assert resumed.status_code == 200
        assert resumed.json()["result"]["response"] == "handled timeout"
        tool_message = json.loads(provider.requests[1]["messages"][-1]["content"])
        assert tool_message["status"] == "error"
        assert "timed out" in tool_message["result"]["error"]
        assert "partial" in tool_message["result"]["stdout"]
        audits = client.get("/api/audit?session_id=shell-timeout").json()["audits"]
        assert [row["action"] for row in audits] == ["approval_decided"]
        assert json.loads(audits[0]["detail"])["decision"] == "approved"
    assert time.monotonic() - started_at < 3.5


def test_file_search_runs_without_approval_and_stays_inside_workspace(tmp_path):
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "a.txt").write_text("alpha needle\nBeta NEEDLE\n", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("needle outside\n", encoding="utf-8")
    provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            "search_files", {"query": "needle", "directory": "notes"}, "search-1")],
            finish_reason="tool_calls"),
        ModelResponse(content="search done"),
    ])
    with client_for(tmp_path, lambda: provider) as client:
        response = client.post("/api/runs", json={
            "prompt": "find needle", "tools": ["search_files"], "session_id": "search-1"})
        assert response.status_code == 200
        body = response.json()
        assert body["result"]["success"] is True
        assert body["result"]["response"] == "search done"
        assert {spec["function"]["name"] for spec in provider.requests[0]["tools"]} == {
            "search_files"}
        result = json.loads(provider.requests[1]["messages"][-1]["content"])
        assert result["status"] == "success"
        assert result["result"]["directory"] == "notes"
        assert [match["path"] for match in result["result"]["matches"]] == ["a.txt", "a.txt"]
        assert client.get("/api/audit?session_id=search-1").json()["audits"] == []

    bad = FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            "search_files", {"query": "needle", "directory": ".."}, "search-bad")],
            finish_reason="tool_calls"),
        ModelResponse(content="search failed"),
    ])
    with client_for(tmp_path, lambda: bad) as client:
        response = client.post("/api/runs", json={
            "prompt": "escape", "tools": ["search_files"], "session_id": "search-bad"})
        assert response.status_code == 200
        result = json.loads(bad.requests[1]["messages"][-1]["content"])
        assert result["status"] == "error"
        assert "outside.txt" not in bad.requests[1]["messages"][-1]["content"]


def test_write_file_receipt_and_compensation_survive_managed_view(tmp_path):
    (tmp_path / "note.txt").write_text("before", encoding="utf-8")
    view = ReadOnlyTools(tmp_path, ["write_file"])
    view.approve_call("write-1")
    result = view.execute("write-1", "write_file", {"file_path": "note.txt", "content": "after"})
    assert result.status == "success"
    assert getattr(result, "receipt", None)
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "after"
    rolled_back = FileWrite(view.scope).rollback(result.receipt)
    assert rolled_back.status == "success"
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "before"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        if self.path == "/slow":
            time.sleep(1.2)
        body = b"hello from http"
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def log_message(self, *args):
        pass


@pytest.fixture()
def http_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def http_config(port, *, timeout=2.0):
    return {"http": {
        "enabled": True,
        "allowed_hosts": [f"127.0.0.1:{port}"],
        "allowed_schemes": ["http"],
        "timeout": timeout,
        "max_response_bytes": 64,
    }}


def test_http_is_approved_bounded_and_audited(tmp_path, http_server):
    port = http_server.server_address[1]
    url = f"http://127.0.0.1:{port}/ok"
    provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call("http_get", {"url": url}, "http-1")],
                      finish_reason="tool_calls"),
        ModelResponse(content="http finished"),
    ])
    with client_for(tmp_path, lambda: provider, http_config(port)) as client:
        tools = directory_by_name(client)
        assert tools["http_get"]["selectable"] is True
        assert tools["http_get"]["server_enabled"] is True
        assert tools["http_get"]["approval_required"] is True
        assert tools["http_get"]["delegatable"] is True
        managed = client.get("/api/runtime").json()["capabilities"]["managed_tools"]
        assert managed["http"]["available"] is True
        assert managed["http"]["allowed_hosts"] == [f"127.0.0.1:{port}"]

        started = client.post("/api/runs", json={
            "prompt": "fetch", "tools": ["http_get"], "session_id": "http-approve"})
        assert started.status_code == 200
        body = started.json()
        assert body["run_status"] == "waiting_approval"
        assert body["pending_approval"]["tool_name"] == "http_get"
        assert http_server.requests == []
        assert {spec["function"]["name"] for spec in provider.requests[0]["tools"]} == {
            "http_get"}

        approval, resumed = approvals_and_resume(
            client, "http-approve", body, "approved")
        assert resumed.status_code == 200
        assert resumed.json()["result"]["response"] == "http finished"
        assert http_server.requests == ["/ok"]
        assert "hello from http" in provider.requests[1]["messages"][-1]["content"]
        audits = client.get("/api/audit?session_id=http-approve").json()["audits"]
        assert len(audits) == 1
        detail = json.loads(audits[0]["detail"])
        assert detail["approval_id"] == approval["id"]
        assert detail["call_id"].endswith(":" + approval["call_id"])
        assert detail["decision"] == "approved"


def test_denied_http_is_not_sent_and_is_audited(tmp_path, http_server):
    port = http_server.server_address[1]
    url = f"http://127.0.0.1:{port}/ok"
    provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call("http_get", {"url": url}, "http-deny")],
                      finish_reason="tool_calls"),
        ModelResponse(content="must not fetch"),
    ])
    with client_for(tmp_path, lambda: provider, http_config(port)) as client:
        started = client.post("/api/runs", json={
            "prompt": "fetch", "tools": ["http_get"], "session_id": "http-deny"})
        body = started.json()
        approval, resumed = approvals_and_resume(
            client, "http-deny", body, "denied")
        assert resumed.status_code == 403
        assert resumed.json()["result"]["error"] == "tool_denied"
        assert http_server.requests == []
        assert len(provider.requests) == 1
        audits = client.get("/api/audit?session_id=http-deny").json()["audits"]
        assert len(audits) == 1
        detail = json.loads(audits[0]["detail"])
        assert detail["approval_id"] == approval["id"]
        assert detail["decision"] == "denied"


def test_http_timeout_is_bounded_and_audited(tmp_path, http_server):
    port = http_server.server_address[1]
    url = f"http://127.0.0.1:{port}/slow"
    provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call("http_get", {"url": url}, "http-timeout")],
                      finish_reason="tool_calls"),
        ModelResponse(content="handled http timeout"),
    ])
    with client_for(tmp_path, lambda: provider, http_config(port, timeout=0.5)) as client:
        started = client.post("/api/runs", json={
            "prompt": "fetch slow", "tools": ["http_get"],
            "session_id": "http-timeout"})
        body = started.json()
        approval, resumed = approvals_and_resume(
            client, "http-timeout", body, "approved")
        assert resumed.status_code == 200
        assert resumed.json()["result"]["response"] == "handled http timeout"
        tool_message = json.loads(provider.requests[1]["messages"][-1]["content"])
        assert tool_message["status"] == "error"
        assert "timed out" in tool_message["result"]
        assert http_server.requests == ["/slow"]
        audits = client.get("/api/audit?session_id=http-timeout").json()["audits"]
        assert len(audits) == 1
        detail = json.loads(audits[0]["detail"])
        assert detail["approval_id"] == approval["id"]
        assert detail["decision"] == "approved"


class _SensitiveExtensionTool:
    sensitive = True
    schema = {
        "type": "function",
        "function": {
            "name": "local_secret",
            "description": "Test-only sensitive local extension.",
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

    def local_secret(self, value):
        self.calls.append(value)
        return ToolResult("success", f"secret:{value}")


def test_local_extensions_are_wired_into_catalog_and_approval(tmp_path):
    tool = _FakeExtensionTool()
    provider = FakeProvider([
        ModelResponse(tool_calls=[tool_call("local_echo", {"value": "hi"}, "ext-1")],
                      finish_reason="tool_calls"),
        ModelResponse(content="extension done"),
    ])
    config = {"extensions": [tool]}
    with client_for(tmp_path, lambda: provider, config) as client:
        tools = directory_by_name(client)
        assert tools["local_echo"]["selectable"] is True
        assert tools["local_echo"]["server_enabled"] is True
        assert tools["local_echo"]["approval_required"] is False
        assert tools["local_echo"]["delegatable"] is True
        assert tools["local_echo"]["kind"] == "extension"
        response = client.post("/api/runs", json={
            "prompt": "echo", "tools": ["local_echo"], "session_id": "ext-1"})
        assert response.status_code == 200
        assert response.json()["result"]["response"] == "extension done"
        assert tool.calls == ["hi"]
        assert "HI" in provider.requests[1]["messages"][-1]["content"]

    disabled = FakeProvider([ModelResponse(content="must not run")])
    with client_for(tmp_path, lambda: disabled, {"extensions": [tool],
                                                 "allowed_extensions": []}) as client:
        assert "local_echo" not in directory_by_name(client)
        rejected = client.post("/api/runs", json={
            "prompt": "echo", "tools": ["local_echo"]})
        assert rejected.status_code == 422
        assert disabled.requests == []

    sensitive = _SensitiveExtensionTool()
    approved = FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            "local_secret", {"value": "x"}, "secret-1")], finish_reason="tool_calls"),
        ModelResponse(content="secret done"),
    ])
    with client_for(tmp_path, lambda: approved, {"extensions": [sensitive]}) as client:
        assert directory_by_name(client)["local_secret"]["approval_required"] is True
        started = client.post("/api/runs", json={
            "prompt": "secret", "tools": ["local_secret"], "session_id": "secret-1"})
        body = started.json()
        assert body["run_status"] == "waiting_approval"
        assert sensitive.calls == []
        approval, resumed = approvals_and_resume(
            client, "secret-1", body, "approved")
        assert resumed.status_code == 200
        assert resumed.json()["result"]["response"] == "secret done"
        assert sensitive.calls == ["x"]
        audits = client.get("/api/audit?session_id=secret-1").json()["audits"]
        assert len(audits) == 1
        assert json.loads(audits[0]["detail"])["approval_id"] == approval["id"]


def test_subagents_cannot_request_process_or_network_tools_omitted_by_parent(tmp_path):
    config = shell_config(extra=http_config(1))
    parent = FakeProvider([
        ModelResponse(tool_calls=[tool_call(
            DELEGATE_TOOL,
            {"prompt": "run privileged work", "tools": ["execute_command", "http_get"]},
            "delegate-1")], finish_reason="tool_calls"),
        ModelResponse(content="must not continue"),
    ])

    def fail_subagent():
        pytest.fail("a subagent was started with process/network tools")

    with TestClient(
        create_app(tmp_path, offline=True, fake_provider_factory=lambda: parent,
                   fake_subagent_factory=fail_subagent, tool_config=config),
        base_url=BASE_URL,
    ) as client:
        tools = directory_by_name(client)
        assert tools["execute_command"]["delegatable"] is True
        assert tools["http_get"]["delegatable"] is True
        assert tools["read_file"]["delegatable"] is True
        response = client.post("/api/runs", json={
            "prompt": "delegate", "tools": ["read_file", DELEGATE_TOOL],
            "session_id": "delegate-deny"})
        assert response.status_code == 403
        assert response.json()["result"]["error"] == "tool_denied"
        assert len(parent.requests) == 1




def delegated_client(root, config, arguments, calls):
    parent = FakeProvider([
        ModelResponse(tool_calls=[tool_call(DELEGATE_TOOL, {"prompt": "check", **arguments})],
                      finish_reason="tool_calls"),
        ModelResponse(content="done"), ModelResponse(content="done"),
    ])
    child = FakeProvider([
        ModelResponse(tool_calls=calls, finish_reason="tool_calls"),
        ModelResponse(content="child done"),
    ])
    app = create_app(root, offline=True, tool_config=config, fake_provider_factory=lambda: parent,
                     fake_subagent_factory=lambda: child)
    return TestClient(app, base_url=BASE_URL), parent, child


@pytest.mark.parametrize("explicit", [False, True])
def test_child_inherits_enabled_tools_and_can_search(tmp_path, explicit):
    (tmp_path / "notes.txt").write_text("needle", encoding="utf-8")
    extension = _FakeExtensionTool()
    args = {"tools": ["search_files"]} if explicit else {}
    calls = [tool_call("search_files", {"query": "needle"})]
    if not explicit:
        calls.append(tool_call("local_echo", {"value": "hi"}, "call-2"))
    client, parent, child = delegated_client(tmp_path, {"extensions": [extension]}, args, calls)
    with client:
        selected = ["search_files", "local_echo", "list_files"]
        body = client.post("/api/runs", json={
            "prompt": "delegate", "tools": [*selected, DELEGATE_TOOL],
        }).json()
        assert body["subagents"][0]["status"] == "success"
        schema = next(t["function"] for t in parent.requests[0]["tools"]
                      if t["function"]["name"] == DELEGATE_TOOL)
        assert schema["parameters"]["properties"]["tools"]["items"]["enum"] == sorted(selected)
        assert {t["function"]["name"] for t in child.requests[0]["tools"]} == set(args.get("tools", selected))
        result = next(m for m in child.requests[1]["messages"] if m["role"] == "tool")
        assert "notes.txt" in result["content"]
        assert extension.calls == ([] if explicit else ["hi"])
        run = body["subagents"][0]
        history = client.get(f"/api/sessions/{run['session_id']}/events/history").json()["events"]
        events = [e for e in history if e.get("subagent_run_id") == run["id"]
                  and e["kind"].startswith("subagent_tool_")]
        assert [e["kind"] for e in events] == ["subagent_tool_started", "subagent_tool_success"] * len(calls)
        assert all(e["turn_id"] == run["parent_run_id"] for e in events)


@pytest.mark.parametrize("name", ["execute_command", "run_python", "http_get"])
@pytest.mark.parametrize("decision", ["approved", "denied"])
def test_child_sensitive_tools_require_individual_approval(tmp_path, http_server, name, decision):
    port = http_server.server_address[1]
    code = "with open('marker.txt', 'a') as f: f.write('ok')"
    (tmp_path / "test.py").write_text(code, encoding="utf-8")
    params = {
        "execute_command": {"command": [sys.executable, "-c", code]},
        "run_python": {"file_path": "test.py"},
        "http_get": {"url": f"http://127.0.0.1:{port}/ok"},
    }
    config = shell_config(timeout=5, extra=http_config(port))
    client, _, child = delegated_client(tmp_path, config, {}, [tool_call(name, params[name])])
    marker = tmp_path / "marker.txt"
    with client:
        body = client.post("/api/runs", json={
            "prompt": "delegate", "tools": [name, DELEGATE_TOOL], "permission": "full_access",
        }).json()
        row = body["subagents"][0]
        assert row["status"] == "waiting_approval"
        assert not marker.exists() and not http_server.requests
        assert [t["function"]["name"] for t in child.requests[0]["tools"]] == [name]
        url = f"/api/approvals/{row['approval_id']}"
        assert client.post(url, json={"decision": decision}).status_code == 200
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            row = client.get(f"/api/subagents/{row['id']}").json()["subagent"]
            if row["status"] in {"success", "failed"}:
                break
            time.sleep(0.05)
        if decision == "denied":
            assert row["status"] == "failed"
            assert not marker.exists() and not http_server.requests
        else:
            assert row["status"] == "success"
            if name == "http_get":
                assert http_server.requests == ["/ok"]
            else:
                assert marker.read_text() == "ok"
